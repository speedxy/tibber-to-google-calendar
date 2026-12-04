"""Tests: Schätzpreise aus dem Preisverlauf für Ladeziele hinter dem Preisfenster."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tibber_charge import localtime
from tibber_charge.gcal.charge_targets import BlockedPeriod, ChargeTarget
from tibber_charge.main import _plan_charge_targets
from tibber_charge.planning.types import AUTO_PLAN_TARGET_ID
from tibber_charge.prices.estimate import (
    ESTIMATE_PENALTY, ESTIMATE_SOURCE, REPLAY_DAYS, estimate_prices,
)
from tibber_charge.prices.types import UnifiedPrice
from tibber_charge.state import State
from tibber_charge.vehicle.base import VehicleStatus

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)
H = timedelta(hours=1)
D = timedelta(days=1)


@pytest.fixture(autouse=True)
def _berlin():
    localtime.set_timezone("Europe/Berlin")
    yield
    localtime.set_timezone(localtime.DEFAULT_TIMEZONE)


def _history(cheap_hours=(), price=0.40, cheap=0.30, days=30):
    """Stündlicher Verlauf bis NOW; `cheap_hours` = Stunden vor NOW mit günstigem Preis."""
    return [(NOW - h * H, cheap if h in cheap_hours else price) for h in range(days * 24, 0, -1)]


# ---- estimate_prices ----

def test_schreibt_letzte_14_tage_zyklisch_fort():
    hist = _history(cheap_hours={24})  # gestern 12:00 UTC günstig
    est = estimate_prices(hist, NOW, NOW + 30 * D)
    cheap = [p for p in est if p.raw_total == 0.30]
    # Stunde NOW − 24 h taucht alle 14 Tage wieder auf, als vier Viertelstunden.
    starts = [datetime.fromisoformat(p.startsAt) for p in cheap]
    quarters = [timedelta(minutes=15 * j) for j in range(4)]
    assert starts == (
        [NOW - D + REPLAY_DAYS * D + q for q in quarters]
        + [NOW - D + 2 * REPLAY_DAYS * D + q for q in quarters]
    )
    assert cheap[0].total == pytest.approx(0.30 + ESTIMATE_PENALTY)
    assert cheap[0].source == ESTIMATE_SOURCE


def test_nutzt_nur_die_letzten_14_tage():
    # Günstige Stunde vor 20 Tagen liegt außerhalb des Fortschreib-Zeitraums.
    hist = _history(cheap_hours={20 * 24})
    est = estimate_prices(hist, NOW, NOW + 30 * D)
    assert all(p.raw_total == 0.40 for p in est)
    assert len(est) == 30 * 24 * 4


def test_leer_ohne_verlauf_oder_zeitraum():
    assert estimate_prices([], NOW, NOW + D) == []
    assert estimate_prices(_history(), NOW, NOW) == []


def test_beginnt_zur_naechsten_viertelstunde():
    est = estimate_prices(_history(), NOW + timedelta(minutes=20), NOW + H)
    assert [datetime.fromisoformat(p.startsAt) for p in est] == [
        NOW + timedelta(minutes=30), NOW + timedelta(minutes=45),
    ]


# ---- Planung ----

def _config():
    return SimpleNamespace(
        google_calendar_id="cal",
        tibber_api_key="key",
        charging=SimpleNamespace(
            noauto_cheap_percentile=5.0, target_lookahead_days=30,
            targets_or=lambda default: (default,), auto_plan_enabled=True, auto_plan_target_soc=100,
            auto_plan_min_gap=3, targets_as_minimum=True,
            buffer_factor=1.0, slot_minutes=60, max_cycles_warning=3,
        ),
        vehicle=SimpleNamespace(battery_capacity_kwh=60.0),
        wallbox=SimpleNamespace(net_kw=10.0),
    )


def _real_prices(total=0.37, hours=48):
    return [
        UnifiedPrice(startsAt=(NOW + h * H).isoformat(), total=total,
                     level="NORMAL", source="tibber", confidence=1.0)
        for h in range(hours)
    ]


def _run(history, real_total, soc=80, deadline=NOW + 10 * D):
    target = ChargeTarget(deadline=deadline, target_soc=100, car_id=None,
                          source_event_id="rueckkehr", source_event_summary="100% #charge",
                          calendar_id="cal")
    urlaub = BlockedPeriod(start=NOW - 10 * D, end=deadline - 9 * H, summary="Urlaub #noauto")
    status = VehicleStatus(soc=soc, is_connected=True, is_charging=False,
                           last_updated_at=NOW.isoformat(), source="manual", vehicle_name="Auto")
    with patch("tibber_charge.main.load_charge_targets", return_value=[target]), \
         patch("tibber_charge.main.load_auto_periods", return_value=([], [urlaub])), \
         patch("tibber_charge.main.cheap_threshold", return_value=0.20), \
         patch("tibber_charge.main.recent_prices", return_value=history):
        plans, _ = _plan_charge_targets(_config(), None, State(), status, _real_prices(real_total), NOW)
    return {p.target_event_id: p for p in plans}


def test_wartet_auf_guenstigere_geschaetzte_stunden():
    # 12 kWh nötig = 2 Stunden. Verlauf hatte 2 Stunden à 30 ct, jetzt kostet alles 37 ct:
    # geschätzt 30 + 2 = 32 ct < 37 ct → warten.
    plans = _run(_history(cheap_hours={120, 121}), real_total=0.37)
    blocks = plans[AUTO_PLAN_TARGET_ID].blocks
    assert blocks and all(b.source == ESTIMATE_SOURCE for b in blocks)
    assert all(b.start >= NOW + 48 * H for b in blocks)
    assert plans["rueckkehr"].feasible


def test_laedt_jetzt_wenn_echter_preis_guenstiger_als_schaetzung():
    # Jetzt 31 ct, Verlauf bestenfalls 30 + 2 = 32 ct → jetzt laden.
    plans = _run(_history(cheap_hours={120, 121}), real_total=0.31)
    blocks = plans[AUTO_PLAN_TARGET_ID].blocks
    assert blocks and all(b.source == "tibber" for b in blocks)
    assert sum(b.expected_kwh for b in blocks) == pytest.approx(12.0)


def test_ohne_ziel_hinter_dem_fenster_keine_schaetzung():
    with patch("tibber_charge.main.estimate_prices") as est:
        _run(_history(), real_total=0.37, deadline=NOW + 40 * H)
    est.assert_not_called()


def test_erreichtes_ziel_hinter_dem_fenster_keine_schaetzung():
    with patch("tibber_charge.main.estimate_prices") as est:
        _run(_history(), real_total=0.37, soc=100)
    est.assert_not_called()


def test_config_target_lookahead_days(tmp_path):
    import json
    from tibber_charge.config import load_config
    base = {"TIBBER_API_KEY": "k", "GOOGLE_CALENDAR_ID": "c"}
    (tmp_path / "config.json").write_text(json.dumps(base))
    assert load_config(str(tmp_path)).charging.target_lookahead_days == 30
    (tmp_path / "config.json").write_text(json.dumps({**base, "CHARGING": {"target_lookahead_days": 14}}))
    assert load_config(str(tmp_path)).charging.target_lookahead_days == 14
