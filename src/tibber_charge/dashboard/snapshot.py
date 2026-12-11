"""Momentaufnahme für das Dashboard (`dashboard.json`).

Jeder Lauf schreibt Preise (Tibber, Prognose, Schätzung), Ladepläne,
Sperrzonen und Fahrzeugstatus in eine eigene Datei. Der Webserver liest nur
diese Datei und rechnet nichts nach: Das Dashboard zeigt genau, womit der
Planer gerechnet hat. Wie state.json ist sie wegwerfbar, der nächste Lauf
schreibt sie neu.
"""
from __future__ import annotations

import json
import os
from datetime import datetime

from dateutil import parser as date_parser

from tibber_charge.localtime import timezone_name
from tibber_charge.planning.types import ChargePlan
from tibber_charge.prices.slots import SLOT
from tibber_charge.prices.types import UnifiedPrice

SNAPSHOT_FILE = "dashboard.json"
SNAPSHOT_VERSION = 1

# Günstige Phasen: Viertelstunden im günstigsten Viertel der kommenden Preise.
CHEAP_QUANTILE = 0.25
# Und mindestens so weit unter dem Median, sonst wäre bei fast flachen Preisen alles „günstig“.
MIN_BELOW_MEDIAN = 0.005
# Teurere Lücken bis zu dieser Länge unterbrechen eine Phase nicht.
MAX_GAP_SLOTS = 2
# Kürzere Phasen lohnen keinen Blick.
MIN_PHASE_SLOTS = 2
# So viele Phasen werden als „beste“ markiert.
BEST_PHASES = 3

# Je unsicherer die Quelle, desto höher der Rang; eine Phase trägt die unsicherste.
_SOURCE_RANK = {"tibber": 0, "price_history": 2}


def _source_rank(source: str) -> int:
    return _SOURCE_RANK.get(source, 1)   # alle Prognose-Provider


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def cheap_phases(prices: list[UnifiedPrice], now: datetime) -> list[dict]:
    """Zusammenhängende günstige Zeiträume ab jetzt, chronologisch.

    Günstig = Preis im unteren Viertel aller kommenden Viertelstunden und
    mindestens `MIN_BELOW_MEDIAN` unter dem Median. Das
    Maß ist relativ: Auch in einer teuren Woche zeigt die Liste die
    günstigsten Zeiten. Teurere Lücken bis `MAX_GAP_SLOTS` werden überbrückt
    und gehen in den Durchschnitt ein.
    """
    slots = []
    for p in prices:
        try:
            start = date_parser.isoparse(p.startsAt)
        except (ValueError, TypeError):
            continue
        if start + SLOT > now:
            slots.append((start, p))
    slots.sort(key=lambda x: x[0])
    if len(slots) < MIN_PHASE_SLOTS:
        return []

    median = _quantile([p.total for _, p in slots], 0.5)
    threshold = min(
        _quantile([p.total for _, p in slots], CHEAP_QUANTILE),
        median - MIN_BELOW_MEDIAN,
    )

    runs: list[list[int]] = []
    current: list[int] = []
    gap = 0
    for i, (start, p) in enumerate(slots):
        contiguous = not current or start - slots[i - 1][0] <= SLOT
        if not contiguous:
            if current:
                runs.append(current)
            current, gap = [], 0
        if p.total <= threshold:
            current.append(i)
            gap = 0
        elif current:
            gap += 1
            if gap > MAX_GAP_SLOTS:
                runs.append(current)
                current, gap = [], 0
    if current:
        runs.append(current)

    phases = []
    for run in runs:
        indices = list(range(run[0], run[-1] + 1))   # Lücken gehören dazu
        if len(indices) < MIN_PHASE_SLOTS:
            continue
        chosen = [slots[i][1] for i in indices]
        totals = [p.total for p in chosen]
        worst = max(chosen, key=lambda p: _source_rank(p.source))
        phases.append({
            "start": slots[indices[0]][0].isoformat(),
            "end": (slots[indices[-1]][0] + SLOT).isoformat(),
            "avg": sum(totals) / len(totals),
            "min": min(totals),
            "max": max(totals),
            "source": worst.source,
            "confidence": min(p.confidence for p in chosen),
            "below_median": median - sum(totals) / len(totals),
            "best": False,
        })
    for phase in sorted(phases, key=lambda ph: ph["avg"])[:BEST_PHASES]:
        phase["best"] = True
    return phases


def _periods(periods) -> list[list[str]]:
    return [[s.isoformat(), e.isoformat()] for s, e in periods]


def build_snapshot(
    *,
    now: datetime,
    prices: list[UnifiedPrice],
    plans: list[ChargePlan],
    targets_by_id: dict,
    vehicle_status,
    state,
    replanned: bool,
    context: dict | None = None,
) -> dict:
    """Alles, was das Dashboard anzeigt, als JSON-taugliches Dict."""
    context = context or {}
    plan_entries = []
    for plan in plans:
        target = targets_by_id.get(plan.target_event_id)
        entry = plan.to_dict()
        entry["summary"] = getattr(target, "source_event_summary", None)
        entry["total_cost_eur"] = plan.total_cost_eur
        plan_entries.append(entry)

    window_end = context.get("window_end")
    threshold = context.get("noauto_threshold")
    return {
        "version": SNAPSHOT_VERSION,
        "generated_at": now.isoformat(),
        "timezone": timezone_name(),
        "replanned": replanned,
        "prices": [
            {
                "start": p.startsAt,
                "total": p.total,
                "raw_total": p.raw_total,
                "source": p.source,
                "confidence": p.confidence,
                "level": p.level,
            }
            for p in prices
        ],
        "window_end": window_end.isoformat() if window_end else None,
        "cheap_phases": cheap_phases(prices, now),
        "plans": plan_entries,
        "periods": {
            "nocharge": _periods(context.get("blocked", [])),
            "noauto": _periods(context.get("noauto", [])),
            "auto": _periods(context.get("auto", [])),
        },
        "noauto_threshold": threshold,
        "vehicle": vehicle_status.to_dict() if vehicle_status is not None else None,
        "connection_from_wallbox": bool(getattr(vehicle_status, "connection_from_wallbox", False)),
        "hardware": {
            "charging_state": state.hardware.last_charging_state,
            "charging_set_at": state.hardware.last_charging_set_at,
            "heartbeat_at": state.hardware.last_heartbeat_at,
        },
        "health": {
            "calendar_failing_since": state.health.calendar_failing_since,
            "calendar_last_error": state.health.calendar_last_error,
        },
        "tibber": {
            "last_success_at": state.tibber.last_success_at,
            "last_error": state.tibber.last_error,
        },
        "forecast": {
            "provider": state.forecast.provider,
            "last_success_at": state.forecast.last_success_at,
            "last_error": state.forecast.last_error,
        },
    }


def write_snapshot(base_dir: str, snapshot: dict) -> None:
    """Atomar schreiben (tmp + os.replace), damit der Webserver nie eine halbe Datei liest."""
    path = os.path.join(base_dir, SNAPSHOT_FILE)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

