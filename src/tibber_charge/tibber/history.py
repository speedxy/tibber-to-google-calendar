"""Preishistorie der letzten 30 Tage für die Schwelle „außergewöhnlich günstig“.

Im #noauto-Zeitraum darf die Auto-Planung nur in Stunden laden, die zu den
günstigsten X % der letzten 30 Tage gehören. Eine feste Schwelle taugt nicht:
Im Sommer sind 20 ct günstig, im Winter 30 ct. Tibber liefert die Historie mit
`priceInfo.range(resolution: HOURLY, last: 720)`. Gecacht in `state.price_history`,
erneuert einmal pro Tag, nach Fehlern frühestens nach einer Stunde.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta

import requests
from dateutil import parser

from tibber_charge.tibber.client import TIBBER_API_URL

HISTORY_HOURS = 720
REFRESH_AFTER = timedelta(hours=24)
RETRY_AFTER = timedelta(hours=1)
# Unter so vielen Stunden ist die Historie zu dünn für ein Quantil.
MIN_SAMPLES = 24 * 7

_HISTORY_QUERY = (
    "{ viewer { homes { currentSubscription { priceInfo { "
    f"range(resolution: HOURLY, last: {HISTORY_HOURS}) {{ nodes {{ total startsAt }} }} "
    "} } } } }"
)


def fetch_price_history(api_key: str, timeout: float = 30) -> list[float]:
    """Endpreise (€/kWh) der letzten 30 Tage, stündlich."""
    response = requests.post(
        TIBBER_API_URL,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"query": _HISTORY_QUERY},
        timeout=timeout,
    )
    response.raise_for_status()
    data = response.json()
    if "errors" in data:
        raise RuntimeError(f"Tibber API Fehler: {data['errors']}")
    try:
        nodes = data["data"]["viewer"]["homes"][0]["currentSubscription"]["priceInfo"]["range"]["nodes"]
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(f"Unerwartete Antwort der Preishistorie: {e}") from e
    return [float(n["total"]) for n in nodes if n.get("total") is not None]


def percentile(values: list[float], pct: float) -> float:
    """Unteres Quantil: der Wert, unter oder auf dem `pct` % der Werte liegen."""
    ordered = sorted(values)
    index = max(0, math.ceil(len(ordered) * pct / 100) - 1)
    return ordered[min(index, len(ordered) - 1)]


def cheap_threshold(state, api_key: str, now: datetime, pct: float) -> float | None:
    """Preisschwelle (€/kWh) der günstigsten `pct` % der letzten 30 Tage, sonst None."""
    if pct <= 0:
        return None
    cache = state.price_history
    fetched_at = _parse(cache.get("fetched_at"))
    failed_at = _parse(cache.get("failed_at"))
    stale = fetched_at is None or now - fetched_at >= REFRESH_AFTER
    may_retry = failed_at is None or now - failed_at >= RETRY_AFTER
    if stale and may_retry:
        try:
            totals = fetch_price_history(api_key)
            state.price_history = {"fetched_at": now.isoformat(), "totals": totals}
            logging.info(f"📈 Preishistorie: {len(totals)} Stunden von Tibber geholt.")
        except (requests.RequestException, RuntimeError, ValueError) as e:
            logging.warning(f"⚠️ Preishistorie nicht abrufbar ({e}), nutze Cache.")
            state.price_history = {**cache, "failed_at": now.isoformat()}
    totals = state.price_history.get("totals") or []
    if len(totals) < MIN_SAMPLES:
        return None
    return percentile(totals, pct)


def _parse(value) -> datetime | None:
    try:
        return parser.isoparse(value) if value else None
    except (ValueError, TypeError):
        return None
