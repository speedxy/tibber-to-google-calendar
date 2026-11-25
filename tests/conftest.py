"""Pytest-Bootstrap: src/ in sys.path damit `tibber_charge.*` importierbar ist
ohne `pip install -e .`. Hält die Cron-Pfad-Stabilität intakt.
"""
from __future__ import annotations

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)


import pytest


@pytest.fixture(autouse=True)
def _keine_sperrzonen(monkeypatch):
    """main._plan_charge_targets liest #nocharge-Termine aus dem Kalender. Tests,
    die nur load_charge_targets patchen, sollen keinen echten API-Call auslösen."""
    monkeypatch.setattr("tibber_charge.main.load_blocked_periods", lambda *a, **kw: [])
    monkeypatch.setattr("tibber_charge.main.load_auto_periods", lambda *a, **kw: ([], []))
    # Preisverlauf für Schätzpreise hinter dem Preisfenster: kein Tibber-Call.
    monkeypatch.setattr("tibber_charge.main.recent_prices", lambda *a, **kw: [])


@pytest.fixture(autouse=True)
def _frischer_kalender_client():
    """gcal.events hält den Calendar-Client pro Prozess; Tests patchen `build`
    jeweils mit einem eigenen Mock."""
    from tibber_charge.gcal.events import reset_service_cache
    reset_service_cache()
    yield
    reset_service_cache()
