"""Statistik fürs Dashboard aus `charging_log.csv` und `price_archive.csv`.

Wird pro Anfrage berechnet (die Dateien sind klein) und nach Änderungszeit
der Dateien zwischengespeichert.

Vergleichspreis „Ø Strompreis“: zeitgewichteter Mittelwert aller Tibber-Preise
im selben Zeitraum, also das, was eine Ladung zu zufälliger Zeit im Schnitt
gekostet hätte. „Ersparnis“ = (Ø Strompreis − Ø Ladepreis) × geladene kWh.
Grundgebühr und Tibber-Monatsbeitrag sind in keinem der Werte enthalten.
"""
from __future__ import annotations

import csv
import os
from collections import defaultdict
from datetime import date, datetime, timedelta

from dateutil import parser as date_parser

from tibber_charge.localtime import to_local
from tibber_charge.metering import LOG_FILENAME
from tibber_charge.prices.archive import ARCHIVE_FILE, load_archive

# Ab dieser Pause zwischen zwei geladenen Viertelstunden beginnt ein neuer Ladevorgang.
SESSION_GAP = timedelta(minutes=30)
# Ladevorgänge unter dieser Menge sind Messrauschen.
MIN_SESSION_KWH = 0.1
PROFILE_DAYS = 30
DAILY_DAYS = 60
SLOT = timedelta(minutes=15)


def load_charging_slots(base_dir: str) -> list[dict]:
    """Geladene Energie je Viertelstunde: {start, kwh, cost, unpriced_kwh}, aufsteigend."""
    slots: dict[str, dict] = {}
    try:
        with open(os.path.join(base_dir, LOG_FILENAME), newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    start = date_parser.isoparse(row["slot_start"])
                    kwh = float(row["kwh"])
                except (KeyError, ValueError, TypeError):
                    continue
                entry = slots.setdefault(row["slot_start"], {
                    "start": start, "kwh": 0.0, "cost": 0.0, "unpriced_kwh": 0.0,
                })
                entry["kwh"] += kwh
                if row.get("cost_eur"):
                    entry["cost"] += float(row["cost_eur"])
                else:
                    entry["unpriced_kwh"] += kwh
    except FileNotFoundError:
        return []
    return sorted(slots.values(), key=lambda s: s["start"])


def sessions(slots: list[dict]) -> list[dict]:
    """Zusammenhängende Ladevorgänge, neueste zuerst."""
    groups: list[list[dict]] = []
    for s in slots:
        if groups and s["start"] - groups[-1][-1]["start"] <= SESSION_GAP:
            groups[-1].append(s)
        else:
            groups.append([s])
    result = []
    for g in groups:
        kwh = sum(s["kwh"] for s in g)
        if kwh < MIN_SESSION_KWH:
            continue
        priced = kwh - sum(s["unpriced_kwh"] for s in g)
        cost = sum(s["cost"] for s in g)
        result.append({
            "start": g[0]["start"].isoformat(),
            "end": (g[-1]["start"] + SLOT).isoformat(),
            "kwh": kwh,
            "cost": cost,
            "avg": cost / priced if priced > 0 else None,
            "unpriced_kwh": kwh - priced,
        })
    result.reverse()
    return result


class _Mean:
    """Zeitgewichteter Mittelwert, dazu Minimum und Maximum."""

    def __init__(self):
        self.weighted = 0.0
        self.minutes = 0
        self.low = None
        self.high = None

    def add(self, total: float, minutes: int) -> None:
        self.weighted += total * minutes
        self.minutes += minutes
        self.low = total if self.low is None else min(self.low, total)
        self.high = total if self.high is None else max(self.high, total)

    @property
    def mean(self) -> float | None:
        return self.weighted / self.minutes if self.minutes else None


def _local_date(dt: datetime) -> date:
    return to_local(dt).date()


def build_stats(base_dir: str, now: datetime) -> dict:
    slots = load_charging_slots(base_dir)
    archive = load_archive(base_dir)

    # Marktpreise je Monat und Tag (zeitgewichtet), Tagesprofil der letzten 30 Tage.
    by_month: dict[str, _Mean] = defaultdict(_Mean)
    by_day: dict[date, _Mean] = defaultdict(_Mean)
    profile: dict[int, _Mean] = defaultdict(_Mean)
    profile_from = now - timedelta(days=PROFILE_DAYS)
    for start, total, minutes in archive:
        if start > now:
            continue
        local = to_local(start)
        by_month[local.strftime("%Y-%m")].add(total, minutes)
        by_day[local.date()].add(total, minutes)
        if start >= profile_from:
            profile[local.hour].add(total, minutes)

    # Geladen je Monat
    charged: dict[str, dict] = defaultdict(lambda: {"kwh": 0.0, "cost": 0.0, "priced_kwh": 0.0})
    for s in slots:
        month = to_local(s["start"]).strftime("%Y-%m")
        charged[month]["kwh"] += s["kwh"]
        charged[month]["cost"] += s["cost"]
        charged[month]["priced_kwh"] += s["kwh"] - s["unpriced_kwh"]

    # Vergleichspreis für die Ersparnis nur über Tage mit Ladeprotokoll, sonst
    # zählten teure oder günstige Tage davor mit.
    first_day = _local_date(slots[0]["start"]) if slots else None
    logged_month: dict[str, _Mean] = defaultdict(_Mean)
    for day, m in by_day.items():
        if first_day is not None and day >= first_day and m.minutes:
            logged_month[day.strftime("%Y-%m")].add(m.mean, m.minutes)

    months = []
    for month in sorted(set(by_month) | set(charged), reverse=True):
        c = charged.get(month, {"kwh": 0.0, "cost": 0.0, "priced_kwh": 0.0})
        market = logged_month[month].mean if month in logged_month else None
        avg = c["cost"] / c["priced_kwh"] if c["priced_kwh"] > 0 else None
        months.append({
            "month": month,
            "kwh": c["kwh"],
            "cost": c["cost"],
            "avg": avg,
            "market_avg": by_month[month].mean if month in by_month else None,
            "compare_avg": market,
            "market_min": by_month[month].low if month in by_month else None,
            "market_max": by_month[month].high if month in by_month else None,
            "savings": (market - avg) * c["priced_kwh"] if market is not None and avg is not None else None,
        })

    # Gesamt seit Beginn des Ladeprotokolls; Vergleichspreis über dieselben Tage.
    total = None
    if slots:
        kwh = sum(s["kwh"] for s in slots)
        cost = sum(s["cost"] for s in slots)
        priced = kwh - sum(s["unpriced_kwh"] for s in slots)
        market = _Mean()
        for day, m in by_day.items():
            if day >= first_day and m.minutes:
                market.add(m.mean, m.minutes)
        avg = cost / priced if priced > 0 else None
        total = {
            "since": slots[0]["start"].isoformat(),
            "kwh": kwh,
            "cost": cost,
            "avg": avg,
            "unpriced_kwh": kwh - priced,
            "market_avg": market.mean,
            "savings": (market.mean - avg) * priced if market.mean is not None and avg is not None else None,
        }

    daily_from = _local_date(now) - timedelta(days=DAILY_DAYS)
    return {
        "generated_at": now.isoformat(),
        "total": total,
        "sessions": sessions(slots),
        "months": months,
        "profile": [
            {"hour": h, "avg": profile[h].mean, "min": profile[h].low, "max": profile[h].high}
            for h in range(24) if h in profile
        ],
        "profile_days": PROFILE_DAYS,
        "daily": [
            {"date": d.isoformat(), "avg": m.mean, "min": m.low, "max": m.high}
            for d, m in sorted(by_day.items()) if d >= daily_from and d <= _local_date(now)
        ],
        "archive_since": archive[0][0].isoformat() if archive else None,
    }


_cache: dict = {}


def cached_stats(base_dir: str, now: datetime) -> dict:
    """build_stats, neu berechnet nur bei geänderten Dateien oder nach 15 min."""
    stamp = []
    for name in (LOG_FILENAME, ARCHIVE_FILE):
        try:
            stamp.append(os.stat(os.path.join(base_dir, name)).st_mtime_ns)
        except FileNotFoundError:
            stamp.append(None)
    key = (base_dir, tuple(stamp))
    if _cache.get("key") == key and now - _cache["at"] < timedelta(minutes=15):
        return _cache["value"]
    value = build_stats(base_dir, now)
    _cache.update(key=key, at=now, value=value)
    return value
