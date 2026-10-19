"""Lokale Zeitzone für Kalendertermine und Anzeige.

Der Cron läuft oft in UTC (Linux ohne `TZ`, Docker). Damit Termine nicht in
GMT im Kalender landen, rechnet das Skript alle Zeiten in die konfigurierte
Zeitzone (`TIMEZONE`, Standard Europe/Berlin) um. `main.run` setzt sie
einmal pro Lauf.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

DEFAULT_TIMEZONE = "Europe/Berlin"

_tz_name = DEFAULT_TIMEZONE


def set_timezone(name: str) -> None:
    global _tz_name
    ZoneInfo(name)  # wirft bei unbekanntem Namen
    _tz_name = name


def timezone_name() -> str:
    return _tz_name


def local_tz() -> ZoneInfo:
    return ZoneInfo(_tz_name)


def to_local(dt: datetime) -> datetime:
    """Aware datetime in die lokale Zeitzone; naive Werte gelten als lokal."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=local_tz())
    return dt.astimezone(local_tz())


def now_local() -> datetime:
    return datetime.now(local_tz())
