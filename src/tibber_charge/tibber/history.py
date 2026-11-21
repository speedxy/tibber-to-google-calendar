"""Preishistorie der letzten 30 Tage für die Schwelle „außergewöhnlich günstig“.

Im #noauto-Zeitraum darf die Auto-Planung nur in Stunden laden, die zu den
günstigsten X % der letzten 30 Tage gehören. Eine feste Schwelle taugt nicht:
Im Sommer sind 20 ct günstig, im Winter 30 ct. Tibber liefert die Historie mit
`priceInfo.range(resolution: HOURLY, last: 720)`. Gecacht in `state.price_history`,
erneuert einmal pro Tag, nach Fehlern frühestens nach einer Stunde.

Derselbe Verlauf (mit Zeitstempeln) dient `prices/estimate.py` als Grundlage für
geschätzte Preise hinter dem Preisfenster.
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


def fetch_price_history(api_key: str, timeout: float = 30) -> list[tuple[str, float]]:
    """(startsAt, Endpreis €/kWh) der letzten 30 Tage, stündlich."""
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
    return [
        (str(n["startsAt"]), float(n["total"]))
        for n in nodes if n.get("total") is not None and n.get("startsAt")
    ]


def percentile(values: list[float], pct: float) -> float:
    """Unteres Quantil: der Wert, unter oder auf dem `pct` % der Werte liegen."""
    ordered = sorted(values)
    index = max(0, math.ceil(len(ordered) * pct / 100) - 1)
    return ordered[min(index, len(ordered) - 1)]


def recent_prices(state, api_key: str, now: datetime) -> list[tuple[datetime, float]]:
    """Stündliche Endpreise der letzten 30 Tage (gecacht, einmal pro Tag erneuert)."""
    cache = state.price_history
    fetched_at = _parse(cache.get("fetched_at"))
    failed_at = _parse(cache.get("failed_at"))
    # Alter Cache ohne Zeitstempel ("totals") gilt als veraltet.
    stale = fetched_at is None or now - fetched_at >= REFRESH_AFTER or "prices" not in cache
    may_retry = failed_at is None or now - failed_at >= RETRY_AFTER
    if stale and may_retry:
        try:
            prices = fetch_price_history(api_key)
            state.price_history = {"fetched_at": now.isoformat(), "prices": [list(p) for p in prices]}
            logging.info(f"📈 Preishistorie: {len(prices)} Stunden von Tibber geholt.")
        except (requests.RequestException, RuntimeError, ValueError) as e:
            logging.warning(f"⚠️ Preishistorie nicht abrufbar ({e}), nutze Cache.")
            state.price_history = {**cache, "failed_at": now.isoformat()}
    result = []
    for entry in state.price_history.get("prices") or []:
        try:
            result.append((parser.isoparse(entry[0]), float(entry[1])))
        except (ValueError, TypeError, IndexError):
            continue
    return result


def cheap_threshold(state, api_key: str, now: datetime, pct: float) -> float | None:
    """Preisschwelle (€/kWh) der günstigsten `pct` % der letzten 30 Tage, sonst None."""
    if pct <= 0:
        return None
    totals = [total for _, total in recent_prices(state, api_key, now)]
    if not totals:
        totals = list(state.price_history.get("totals") or [])  # alter Cache-Stand
    if len(totals) < MIN_SAMPLES:
        return None
    return percentile(totals, pct)


def _parse(value) -> datetime | None:
    try:
        return parser.isoparse(value) if value else None
    except (ValueError, TypeError):
        return None
