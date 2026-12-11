"""Dauerhaftes Preisarchiv (`price_archive.csv`) für die Statistik im Dashboard.

state.json ist wegwerfbar und hält nur gestern/heute/morgen plus 30 Tage
Stundenwerte. Das Archiv hängt jeden Lauf die Tibber-Preise an, die neuer
sind als der letzte Eintrag. Beim ersten Lauf (Datei fehlt) und nach Pausen
füllt der Tibber-Verlauf (stündlich, höchstens 31 Tage zurück, mehr liefert
Tibber nicht; geprüft 2026-12-11) die Lücke.

Spalten: start (ISO mit Offset), total (€/kWh), minutes (15 oder 60).
"""
from __future__ import annotations

import csv
import logging
import os
from datetime import datetime, timedelta

from dateutil import parser as date_parser

from tibber_charge.prices.slots import durations

ARCHIVE_FILE = "price_archive.csv"
HEADER = ("start", "total", "minutes")
# Längere Zeilen gibt es nicht; so viel vom Dateiende reicht für den letzten Eintrag.
_TAIL_BYTES = 512


def _path(base_dir: str) -> str:
    return os.path.join(base_dir, ARCHIVE_FILE)


def last_start(base_dir: str) -> datetime | None:
    """Beginn des letzten Eintrags, ohne die ganze Datei zu lesen."""
    try:
        with open(_path(base_dir), "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - _TAIL_BYTES))
            lines = f.read().decode("utf-8", "replace").strip().splitlines()
    except FileNotFoundError:
        return None
    for line in reversed(lines):
        try:
            return date_parser.isoparse(line.split(",", 1)[0])
        except (ValueError, TypeError):
            continue
    return None


def update_archive(
    base_dir: str,
    tibber_prices: list[dict],
    history: list[tuple[datetime, float]],
) -> int:
    """Neue Preise anhängen, liefert die Anzahl neuer Zeilen.

    `tibber_prices`: Tibber-Dicts (gestern/heute/morgen, meist Viertelstunden).
    `history`: Stundenwerte aus dem Tibber-Verlauf; nur für die Zeit vor dem
    ersten Tibber-Preis genutzt (Erstbefüllung, Lücken nach Pausen).
    """
    parsed = []
    for p in tibber_prices:
        try:
            parsed.append((date_parser.isoparse(p["startsAt"]), float(p["total"])))
        except (KeyError, ValueError, TypeError):
            continue
    parsed.sort(key=lambda x: x[0])
    rows: list[tuple[datetime, float, int]] = []
    first_tibber = parsed[0][0] if parsed else None
    for start, total in sorted(history):
        if first_tibber is None or start + timedelta(hours=1) <= first_tibber:
            rows.append((start, total, 60))
    for (start, total), d in zip(parsed, durations([s for s, _ in parsed])):
        rows.append((start, total, int(d.total_seconds() // 60)))

    last = last_start(base_dir)
    new = [r for r in rows if last is None or r[0] > last]
    if not new:
        return 0
    path = _path(base_dir)
    exists = os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not exists:
            writer.writerow(HEADER)
        for start, total, minutes in new:
            writer.writerow((start.isoformat(), f"{total:.4f}", minutes))
    logging.info(f"🗄️ Preisarchiv: {len(new)} neue Preise.")
    return len(new)


def needs_history(base_dir: str, tibber_prices: list[dict]) -> bool:
    """Fehlt das Archiv oder klafft eine Lücke vor dem ersten Tibber-Preis?"""
    last = last_start(base_dir)
    if last is None:
        return True
    starts = []
    for p in tibber_prices:
        try:
            starts.append(date_parser.isoparse(p["startsAt"]))
        except (KeyError, ValueError, TypeError):
            continue
    return bool(starts) and min(starts) - last > timedelta(hours=1)


def load_archive(base_dir: str) -> list[tuple[datetime, float, int]]:
    """Alle Einträge (Beginn, €/kWh, Minuten), aufsteigend."""
    result = []
    try:
        with open(_path(base_dir), newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    result.append((date_parser.isoparse(row["start"]), float(row["total"]), int(row["minutes"])))
                except (KeyError, ValueError, TypeError):
                    continue
    except FileNotFoundError:
        return []
    result.sort(key=lambda r: r[0])
    return result
