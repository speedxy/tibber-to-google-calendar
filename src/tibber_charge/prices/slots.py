"""Viertelstunden-Raster für alle Preise.

Tibber rechnet seit der Umstellung der Day-Ahead-Börse (Oktober 2025) in
Viertelstunden ab und liefert die Preise mit `priceInfo(resolution:
QUARTER_HOURLY)`. Andere Quellen sind gröber: Open-Meteo, Corrently und die
Tibber-Preishistorie liefern Stundenwerte, alte state.json-Caches ebenfalls.
`expand_to_slots` zerlegt solche Einträge in vier Viertelstunden gleichen
Preises, damit Merger, Planer und Messung mit einem einheitlichen Raster
arbeiten.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

from dateutil import parser as date_parser

from tibber_charge.prices.types import UnifiedPrice


SLOT = timedelta(minutes=15)
# Längste Dauer, die ein einzelner Preis abdecken kann (Stundenwerte). Größere
# Abstände sind Lücken, keine längeren Preisperioden.
_MAX_DURATION = timedelta(hours=1)


def slot_floor(ts: datetime) -> datetime:
    """Beginn der Viertelstunde, in der `ts` liegt."""
    return ts.replace(minute=ts.minute - ts.minute % 15, second=0, microsecond=0)


def slot_key(value: datetime | str) -> str | None:
    """Schlüssel der Viertelstunde, unabhängig von der ISO-Schreibweise (".000", Offset)."""
    if isinstance(value, str):
        try:
            value = date_parser.isoparse(value)
        except (ValueError, TypeError):
            return None
    return slot_floor(value.astimezone()).isoformat()


def durations(starts: list[datetime]) -> list[timedelta]:
    """Dauer jedes Eintrags einer aufsteigend sortierten Liste: Abstand zum
    nächsten Eintrag, höchstens eine Stunde. Der letzte Eintrag übernimmt die
    Dauer seines Vorgängers (Raster der Quelle), ohne Vorgänger eine Stunde."""
    result: list[timedelta] = []
    for i, start in enumerate(starts):
        if i + 1 < len(starts):
            gap = starts[i + 1] - start
            result.append(gap if timedelta(0) < gap <= _MAX_DURATION else _MAX_DURATION)
        else:
            result.append(result[-1] if result else _MAX_DURATION)
    return result


def price_durations(parsed: list[tuple[datetime, UnifiedPrice]]) -> list[timedelta]:
    """Dauer je Eintrag einer nach Zeit sortierten Liste, getrennt je Quelle
    bestimmt: Eine stündliche Prognose am Listenende hinter Tibber-Viertelstunden
    übernähme sonst deren 15-min-Raster."""
    by_source: dict[str, list[int]] = {}
    for i, (_, p) in enumerate(parsed):
        by_source.setdefault(p.source, []).append(i)
    result = [_MAX_DURATION] * len(parsed)
    for indices in by_source.values():
        for i, d in zip(indices, durations([parsed[i][0] for i in indices])):
            result[i] = d
    # Nicht über den Beginn des nächsten Eintrags (andere Quelle) hinaus.
    for i in range(len(parsed) - 1):
        gap = parsed[i + 1][0] - parsed[i][0]
        if timedelta(0) < gap < result[i]:
            result[i] = gap
    return result


def expand_to_slots(prices: list[UnifiedPrice]) -> list[UnifiedPrice]:
    """Zerlegt gröbere Einträge (Stundenwerte) in Viertelstunden gleichen Preises.

    Die Dauer eines Eintrags ergibt sich aus dem Raster seiner Quelle (siehe
    `price_durations`). Ergebnis aufsteigend sortiert; Einträge mit unlesbarem
    startsAt fallen weg.
    """
    parsed: list[tuple[datetime, UnifiedPrice]] = []
    for p in prices:
        try:
            parsed.append((date_parser.isoparse(p.startsAt), p))
        except (ValueError, TypeError):
            continue
    parsed.sort(key=lambda tp: tp[0])
    result: list[UnifiedPrice] = []
    for (start, p), duration in zip(parsed, price_durations(parsed)):
        count = max(1, int(duration / SLOT))
        if count == 1:
            result.append(p)
            continue
        for j in range(count):
            result.append(replace(p, startsAt=(start + j * SLOT).isoformat()))
    return result


def tibber_slot_prices(tibber_dicts: list[dict]) -> dict[str, float]:
    """Tibber-Endpreis (€/kWh) je Viertelstunde, Stundenwerte aus alten Caches aufgeteilt."""
    unified = []
    for d in tibber_dicts:
        try:
            unified.append(UnifiedPrice.from_tibber_dict(d))
        except (KeyError, TypeError, ValueError):
            continue
    result: dict[str, float] = {}
    for p in expand_to_slots(unified):
        key = slot_key(p.startsAt)
        if key is not None:
            result[key] = p.total
    return result
