"""Entfernung zu einem Termin-Ort für #charge-Ziele ohne % oder km.

Freier OSM-Stack ohne API-Key: Nominatim (Adresse → Koordinaten) und OSRM
(Straßenentfernung). Beide öffentlichen Instanzen sind "fair use": Nominatim
erlaubt höchstens 1 Anfrage pro Sekunde und verlangt einen eigenen
User-Agent, deshalb wird jedes Ergebnis in `state.routing` gecacht.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

import requests
from dateutil import parser as date_parser

USER_AGENT = "tibber-to-google-calendar (private Ladeplanung)"
# Erfolgreiche Strecken ändern sich praktisch nie, Fehler (Ort unbekannt,
# Dienst down) werden nach ein paar Stunden erneut versucht.
SUCCESS_TTL = timedelta(days=30)
FAILURE_TTL = timedelta(hours=6)
_NOMINATIM_MIN_INTERVAL = 1.0

_last_nominatim_call = 0.0


def geocode(address: str, base_url: str, timeout: float) -> tuple[float, float]:
    """Adresse → (lat, lon). RuntimeError, wenn Nominatim nichts findet."""
    global _last_nominatim_call
    wait = _NOMINATIM_MIN_INTERVAL - (time.monotonic() - _last_nominatim_call)
    if wait > 0:
        time.sleep(wait)
    _last_nominatim_call = time.monotonic()
    response = requests.get(
        f"{base_url.rstrip('/')}/search",
        params={"q": address, "format": "jsonv2", "limit": 1},
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
    )
    response.raise_for_status()
    results = response.json()
    if not results:
        raise RuntimeError(f"Ort {address!r} nicht gefunden.")
    return float(results[0]["lat"]), float(results[0]["lon"])


def route_km(start: tuple[float, float], dest: tuple[float, float], base_url: str, timeout: float) -> float:
    """Straßenentfernung in km (eine Richtung) per OSRM."""
    coords = f"{start[1]},{start[0]};{dest[1]},{dest[0]}"
    response = requests.get(
        f"{base_url.rstrip('/')}/route/v1/driving/{coords}",
        params={"overview": "false"},
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
    )
    response.raise_for_status()
    data = response.json()
    if data.get("code") != "Ok" or not data.get("routes"):
        raise RuntimeError(f"Keine Route gefunden ({data.get('code')}).")
    return float(data["routes"][0]["distance"]) / 1000


def _cached(cache: dict, key: str, now: datetime):
    """Gültiger Cache-Eintrag oder None."""
    entry = cache.get(key)
    if not entry:
        return None
    try:
        at = date_parser.isoparse(entry["at"])
    except (KeyError, TypeError, ValueError):
        return None
    ttl = SUCCESS_TTL if entry.get("error") is None else FAILURE_TTL
    return entry if now - at < ttl else None


def _home(routing_config, forecast_config, cache: dict, now: datetime) -> tuple[float, float]:
    if routing_config.home_latitude is not None and routing_config.home_longitude is not None:
        return routing_config.home_latitude, routing_config.home_longitude
    if routing_config.home_address:
        key = f"home:{routing_config.home_address}"
        entry = _cached(cache, key, now)
        if entry is None:
            try:
                lat, lon = geocode(
                    routing_config.home_address, routing_config.nominatim_url,
                    routing_config.timeout_seconds,
                )
                entry = {"lat": lat, "lon": lon, "at": now.isoformat(), "error": None}
            except (requests.RequestException, RuntimeError, ValueError, KeyError) as e:
                entry = {"at": now.isoformat(), "error": str(e)}
            cache[key] = entry
        if entry.get("error") is None:
            return entry["lat"], entry["lon"]
        raise RuntimeError(f"Heimadresse nicht auflösbar: {entry['error']}")
    # Rückfall: Standort der Wetter-Prognose (Default Lübeck), auf ein paar km genau.
    return forecast_config.latitude, forecast_config.longitude


def distance_km(location: str, config, cache: dict, now: datetime) -> float | None:
    """Einfache Strecke Zuhause → `location` in km, gecacht. None bei Fehler (geloggt)."""
    routing = config.routing
    try:
        home = _home(routing, config.forecast, cache, now)
    except RuntimeError as e:
        logging.warning(f"⚠️ {e}")
        return None
    key = f"{home[0]:.5f},{home[1]:.5f}|{location}"
    entry = _cached(cache, key, now)
    if entry is None:
        try:
            dest = geocode(location, routing.nominatim_url, routing.timeout_seconds)
            km = route_km(home, dest, routing.osrm_url, routing.timeout_seconds)
            entry = {"km": km, "at": now.isoformat(), "error": None}
            logging.info(f"🗺️ Route zu {location!r}: {km:.0f} km (neu berechnet)")
        except (requests.RequestException, RuntimeError, ValueError, KeyError) as e:
            entry = {"at": now.isoformat(), "error": str(e)}
        cache[key] = entry
    if entry.get("error") is not None:
        logging.warning(f"⚠️ Keine Entfernung zu {location!r}: {entry['error']}")
        return None
    return entry["km"]


def prune_cache(cache: dict, now: datetime) -> None:
    """Abgelaufene Einträge entfernen, damit state.json nicht mit alten Orten wächst."""
    for key in [k for k in cache if _cached(cache, k, now) is None]:
        del cache[key]
