"""Merger für Tibber (cent-genau) + Forecast (geschätzt) zu einem unified Preisvektor."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from dateutil import parser as date_parser

from tibber_charge.prices.slots import SLOT, expand_to_slots, slot_floor, slot_key
from tibber_charge.prices.types import UnifiedPrice



def unified_prices(
    tibber_prices: list[dict],
    forecast_prices: list[UnifiedPrice],
    now: datetime,
    horizon: timedelta = timedelta(days=7),
) -> list[UnifiedPrice]:
    """Mergt Tibber-Dicts und Forecast-UnifiedPrices zu einer geordneten Liste.

    Garantien:
    - Strikt aufsteigend nach startsAt sortiert, im Viertelstunden-Raster
      (Stundenwerte werden in vier Viertelstunden gleichen Preises zerlegt).
    - Pro Viertelstunde maximal ein Eintrag.
    - Tibber gewinnt bei Overlap (höhere Konfidenz).
    - Lücken werden geloggt, NICHT synthetisiert.
    - Einträge nach now+horizon werden verworfen, vergangene Prognosen auch.
    """
    horizon_end = now + horizon

    # Tibber-Dicts → UnifiedPrice. Past-Einträge NICHT filtern — der bisherige
    # Calendar-Sync zeigt sie ebenfalls, also Verhalten beibehalten.
    tibber_unified: list[UnifiedPrice] = []
    for price_dict in tibber_prices:
        try:
            tibber_unified.append(UnifiedPrice.from_tibber_dict(price_dict))
        except (KeyError, ValueError, TypeError) as e:
            logging.warning(f"⚠️ Überspringe ungültigen Tibber-Eintrag ({e}): {price_dict!r}")
    tibber_by_slot: dict[str, UnifiedPrice] = {}
    for up in expand_to_slots(tibber_unified):
        ts = date_parser.isoparse(up.startsAt)
        if ts > horizon_end:
            continue
        tibber_by_slot[slot_key(ts)] = up

    # Forecast-Einträge nur dort, wo Tibber nichts hat.
    # Vergangene Viertelstunden bei Forecast verwerfen — sie hätten ohnehin keine Bedeutung.
    accepted_forecast: dict[str, UnifiedPrice] = {}
    dropped_in_tibber_range = 0
    past_cutoff = slot_floor(now)
    for up in expand_to_slots(forecast_prices):
        ts = date_parser.isoparse(up.startsAt)
        if ts < past_cutoff:
            continue
        if ts > horizon_end:
            continue
        key = slot_key(ts)
        if key in tibber_by_slot:
            dropped_in_tibber_range += 1
            continue
        accepted_forecast[key] = up

    if dropped_in_tibber_range:
        logging.info(
            f"ℹ️ {dropped_in_tibber_range} Forecast-Viertelstunden im Tibber-Range verworfen "
            f"(Tibber gewinnt)."
        )

    merged = list(tibber_by_slot.values()) + list(accepted_forecast.values())
    merged.sort(key=lambda p: date_parser.isoparse(p.startsAt))

    _warn_on_gaps(merged)
    return merged


def _warn_on_gaps(prices: list[UnifiedPrice]) -> None:
    """Loggt Lücken im Viertelstunden-Raster, ohne sie zu füllen."""
    if len(prices) < 2:
        return
    for prev, curr in zip(prices, prices[1:]):
        prev_ts = date_parser.isoparse(prev.startsAt)
        curr_ts = date_parser.isoparse(curr.startsAt)
        delta = curr_ts - prev_ts
        if delta > SLOT + timedelta(minutes=5):  # 5 min Toleranz
            logging.info(
                f"ℹ️ Lücke im Preisvektor: {prev.startsAt} → {curr.startsAt} "
                f"({delta.total_seconds()/3600:.1f}h)"
            )
