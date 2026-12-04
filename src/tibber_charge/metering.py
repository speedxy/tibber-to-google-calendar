"""Geladene Energie und Kosten aus dem Energiezähler der Wallbox.

Jeder Lauf liest den fortlaufenden Zähler (`HOMEASSISTANT.energy_entity_id`,
bei der KEBA P30 `sensor.keba_p30_total_energy`, Auflösung 0,01 kWh). Die
Differenz zum vorigen Lauf wird zeitanteilig auf die Viertelstunden des
Messintervalls verteilt und mit Tibbers Viertelstundenpreis bewertet; so
rechnet auch Tibber ab. Bei 15-min-Cron liegt ein Intervall bis auf wenige
Sekunden in einer Viertelstunde. Fällt ein Lauf aus, wird die Energie
gleichmäßig über die Lücke verteilt (Annahme: konstante Leistung).

Gemessen wird auf der Wechselstromseite der Wallbox, Ladeverluste im Auto
sind also enthalten: Das ist die Energiemenge, die auch der Hauszähler sieht.
Nicht enthalten in den Kosten: Grundgebühr und Tibber-Monatsbeitrag.

Ausgabe:
- `charging_log.csv` neben state.json: eine Zeile je Messintervall und
  Viertelstunde (dauerhaftes Protokoll, state.json bleibt löschbar).
- `state.energy.slots`: Summen je Viertelstunde der letzten Tage, aus denen
  `gcal/charging_sync.finalize_charging_events` die Ist-Kosten eines
  #charging-Termins bildet.
- `state.energy.events`: #charging-Termine mit geplanter Energie und Kosten
  (Schätzung vorab), gepflegt beim Anlegen, Verlängern und Kürzen der Termine.
"""
from __future__ import annotations

import csv
import logging
import os
from datetime import datetime, timedelta

from tibber_charge.localtime import to_local
from tibber_charge.prices.slots import SLOT, slot_floor, slot_key
from tibber_charge.state import EnergyState


LOG_FILENAME = "charging_log.csv"
LOG_HEADER = (
    "slot_start", "kwh", "eur_per_kwh", "cost_eur", "measured_from", "measured_to",
)
# So lange bleiben Viertelstunden-Summen und Termine im State.
KEEP_SLOTS = timedelta(days=3)
KEEP_EVENTS = timedelta(days=2)
# Ab dieser Messlücke wird die gleichmäßige Verteilung im Log erwähnt.
_GAP_NOTICE = timedelta(minutes=30)
# Rundungsrest unterhalb der Zähler-Auflösung (0,01 kWh) nicht protokollieren.
_MIN_KWH = 0.0005


def parse_meter(value: str | None) -> float | None:
    """Zählerstand aus dem HA-Zustand; None bei unavailable/unknown/Unsinn."""
    try:
        kwh = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return kwh if kwh is not None and kwh >= 0 else None


def record_reading(
    energy: EnergyState,
    kwh: float,
    at: datetime,
    prices_by_slot: dict[str, float],
    base_dir: str | None = None,
) -> float:
    """Verbucht die Zählerdifferenz seit der letzten Messung. Liefert die kWh.

    `prices_by_slot`: Tibber-Endpreis je Viertelstunde (slot_key → €/kWh).
    Viertelstunden ohne Preis werden als `unpriced_kwh` geführt.
    """
    last_kwh = energy.last_reading_kwh
    last_at = _parse(energy.last_reading_at)
    energy.last_reading_kwh = kwh
    energy.last_reading_at = at.isoformat()
    _prune_slots(energy, at)

    if last_kwh is None or last_at is None or at <= last_at:
        return 0.0
    if kwh < last_kwh - 1e-6:
        logging.warning(
            f"⚠️ Energiezähler gesunken ({last_kwh:.2f} → {kwh:.2f} kWh), Wallbox getauscht "
            "oder Zähler zurückgesetzt? Messung startet neu."
        )
        return 0.0
    delta = kwh - last_kwh
    if delta < _MIN_KWH:
        return 0.0
    if at - last_at > _GAP_NOTICE:
        logging.info(
            f"⚡ Messlücke {to_local(last_at).strftime('%d.%m. %H:%M')}–"
            f"{to_local(at).strftime('%H:%M')}: {delta:.2f} kWh gleichmäßig verteilt."
        )

    rows = []
    for slot_start, share in _split(last_at, at):
        part = delta * share
        key = slot_key(slot_start)
        price = prices_by_slot.get(key)
        entry = energy.slots.setdefault(key, {"kwh": 0.0, "cost": 0.0, "unpriced_kwh": 0.0})
        entry["kwh"] += part
        if price is None:
            entry["unpriced_kwh"] += part
        else:
            entry["cost"] += part * price
        rows.append((
            to_local(slot_start).isoformat(),
            f"{part:.4f}",
            "" if price is None else f"{price:.4f}",
            "" if price is None else f"{part * price:.4f}",
            to_local(last_at).isoformat(timespec="seconds"),
            to_local(at).isoformat(timespec="seconds"),
        ))
    if base_dir is not None:
        _append_log(base_dir, rows)
    logging.info(f"⚡ Wallbox-Zähler: {delta:.2f} kWh seit {to_local(last_at).strftime('%H:%M:%S')}.")
    return delta


def _split(start: datetime, end: datetime) -> list[tuple[datetime, float]]:
    """Anteile des Intervalls [start, end) je Viertelstunde (Summe 1)."""
    total = (end - start).total_seconds()
    parts = []
    t = start
    while t < end:
        slot_start = slot_floor(t)
        slot_end = min(slot_start + SLOT, end)
        parts.append((slot_start, (slot_end - t).total_seconds() / total))
        t = slot_end
    return parts


def _append_log(base_dir: str, rows: list[tuple]) -> None:
    path = os.path.join(base_dir, LOG_FILENAME)
    new = not os.path.exists(path)
    try:
        with open(path, "a", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            if new:
                writer.writerow(LOG_HEADER)
            writer.writerows(rows)
    except OSError as e:
        logging.warning(f"⚠️ Ladeprotokoll {path} nicht schreibbar: {e}")


def _prune_slots(energy: EnergyState, now: datetime) -> None:
    cutoff = now - KEEP_SLOTS
    energy.slots = {
        k: v for k, v in energy.slots.items()
        if (ts := _parse(k)) is not None and ts >= cutoff
    }


def measured(energy: EnergyState, start: datetime, end: datetime) -> list[tuple[datetime, dict]]:
    """Gemessene Viertelstunden in [start, end), chronologisch, nur mit Energie."""
    result = []
    t = slot_floor(start)
    while t < end:
        entry = energy.slots.get(slot_key(t))
        if entry and entry.get("kwh", 0) >= _MIN_KWH:
            result.append((t, entry))
        t += SLOT
    return result


def covered_until(energy: EnergyState) -> datetime | None:
    """Bis wann der Zähler ausgewertet ist (Zeitpunkt der letzten Messung)."""
    return _parse(energy.last_reading_at)


# -------- #charging-Termine: geplante Werte (Schätzung vorab) --------

def note_event(
    ledger: dict, event_id: str, calendar_id: str,
    start: datetime, end: datetime, planned_kwh: float | None, planned_cost: float | None,
) -> None:
    """Neuer #charging-Termin: Zeiten und geplante Energie/Kosten merken."""
    ledger[event_id] = {
        "calendar_id": calendar_id,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "planned_kwh": planned_kwh,
        "planned_cost": planned_cost,
        "finalized_end": None,
    }


def extend_event(
    ledger: dict, event_id: str, calendar_id: str, start: datetime, new_end: datetime,
    remaining_kwh: float, remaining_cost: float, now: datetime,
) -> None:
    """Laufender Termin lädt mit neuem Plan weiter: Geplant = bisher geplanter
    Anteil bis jetzt + neuer Plan für den Rest."""
    entry = ledger.get(event_id)
    if entry is None:
        # Termin von vor der Messung: die ursprüngliche Planung ist unbekannt.
        note_event(ledger, event_id, calendar_id, start, new_end, None, None)
        return
    elapsed = _prorated(entry, now)
    entry["end"] = new_end.isoformat()
    entry["finalized_end"] = None
    if elapsed is not None:
        entry["planned_kwh"] = elapsed[0] + remaining_kwh
        entry["planned_cost"] = elapsed[1] + remaining_cost


def cut_event(ledger: dict, event_id: str, cut: datetime | None) -> None:
    """Termin gekürzt (`cut` = neues Ende) oder gelöscht (`cut` None)."""
    entry = ledger.get(event_id)
    if entry is None:
        return
    if cut is None:
        del ledger[event_id]
        return
    prorated = _prorated(entry, cut)
    entry["end"] = cut.isoformat()
    entry["finalized_end"] = None
    if prorated is not None:
        entry["planned_kwh"], entry["planned_cost"] = prorated


def forget_event(ledger: dict, event_id: str) -> None:
    ledger.pop(event_id, None)


def prune_events(ledger: dict, now: datetime) -> None:
    """Termine, die seit KEEP_EVENTS vorbei sind, vergessen (auch unabgeschlossene)."""
    for event_id in [
        eid for eid, e in ledger.items()
        if (end := _parse(e.get("end"))) is None or end < now - KEEP_EVENTS
    ]:
        del ledger[event_id]


def _prorated(entry: dict, until: datetime) -> tuple[float, float] | None:
    """Geplante Energie/Kosten anteilig bis `until` (gleichmäßige Leistung)."""
    start, end = _parse(entry.get("start")), _parse(entry.get("end"))
    if start is None or end is None or entry.get("planned_kwh") is None or end <= start:
        return None
    share = min(1.0, max(0.0, (until - start) / (end - start)))
    return entry["planned_kwh"] * share, (entry.get("planned_cost") or 0.0) * share


def _parse(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None
