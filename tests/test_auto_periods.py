"""Tests: #noauto/#auto-Termine sperren bzw. erlauben die Auto-Planung zeitweise."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tibber_charge import localtime
from tibber_charge.gcal.charge_targets import BlockedPeriod, ChargeTarget
from tibber_charge.main import _gaps, _plan_charge_targets
from tibber_charge.planning.types import AUTO_PLAN_TARGET_ID
from tibber_charge.prices.types import UnifiedPrice
from tibber_charge.state import State
from tibber_charge.vehicle.base import VehicleStatus

NOW = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
H = timedelta(hours=1)


@pytest.fixture(autouse=True)
def _berlin():
    localtime.set_timezone("Europe/Berlin")
    yield
    localtime.set_timezone(localtime.DEFAULT_TIMEZONE)


def _prices(hours: int = 24) -> list[UnifiedPrice]:
    # günstig in den Stunden 5–8
    return [
        UnifiedPrice(startsAt=(NOW + h * H).isoformat(),
                     total=0.10 if h in (5, 6, 7, 8) else 0.30,
                     level="NORMAL", source="tibber", confidence=1.0)
        for h in range(hours)
    ]


def _config(auto: bool = True, minimum: bool = False):
    return SimpleNamespace(
        google_calendar_id="cal",
        tibber_api_key="key",
        charging=SimpleNamespace(noauto_cheap_percentile=5.0, target_lookahead_days=30,
            targets_or=lambda default: (default,), auto_plan_enabled=auto, auto_plan_target_soc=100,
            auto_plan_min_gap=3, targets_as_minimum=minimum,
            buffer_factor=1.0, slot_minutes=60, max_cycles_warning=3,
        ),
        vehicle=SimpleNamespace(battery_capacity_kwh=60.0),
        wallbox=SimpleNamespace(net_kw=10.0),
    )


def _status(soc: int) -> VehicleStatus:
    return VehicleStatus(soc=soc, is_connected=True, is_charging=False,
                         last_updated_at=NOW.isoformat(), source="manual", vehicle_name="Auto")


def _period(start_h, end_h, summary="Urlaub #noauto"):
    return BlockedPeriod(start=NOW + start_h * H, end=NOW + end_h * H, summary=summary)


def _target(deadline_h, soc):
    return ChargeTarget(deadline=NOW + deadline_h * H, target_soc=soc, car_id=None,
                        source_event_id="ziel", source_event_summary=f"{soc}% #charge",
                        calendar_id="cal")


def _run(*, targets=(), on=(), off=(), config=None, soc=70, threshold=None):
    with patch("tibber_charge.main.load_charge_targets", return_value=list(targets)), \
         patch("tibber_charge.main.load_auto_periods", return_value=(list(on), list(off))), \
         patch("tibber_charge.main.cheap_threshold", return_value=threshold):
        plans, _ = _plan_charge_targets(config or _config(), None, State(), _status(soc), _prices(), NOW)
    return {p.target_event_id: p for p in plans}


def test_noauto_ueber_das_ganze_fenster_laedt_nicht():
    plans = _run(off=[_period(-24, 24 * 21)])
    assert plans[AUTO_PLAN_TARGET_ID].blocks == ()


def test_noauto_teilweise_laedt_danach():
    # Urlaub endet nach Stunde 7 → nur 7 und 8 sind günstig und frei.
    plans = _run(off=[_period(-24, 7)])
    blocks = plans[AUTO_PLAN_TARGET_ID].blocks
    assert blocks and all(b.start >= NOW + 7 * H for b in blocks)
    assert blocks[0].start == NOW + 7 * H


def test_noauto_mindestziel_laedt_trotzdem():
    # targets_as_minimum: Rückkehr-Ziel 60 % in Stunde 10 wird mitten im Urlaub geladen,
    # aber nicht mehr als dafür nötig.
    plans = _run(targets=[_target(10, 60)], off=[_period(-24, 24 * 21)],
                 config=_config(minimum=True), soc=50)
    blocks = plans[AUTO_PLAN_TARGET_ID].blocks
    assert [(b.start, b.end) for b in blocks] == [(NOW + 5 * H, NOW + 6 * H)]


def test_noauto_normales_ziel_wird_geplant():
    plans = _run(targets=[_target(10, 80)], off=[_period(-24, 24 * 21)], soc=50)
    assert AUTO_PLAN_TARGET_ID not in plans
    assert sum(b.expected_kwh for b in plans["ziel"].blocks) == pytest.approx(18.0)


def test_auto_termin_erlaubt_auto_planung_trotz_config_aus():
    plans = _run(on=[_period(6, 8, "Laden #auto")], config=_config(auto=False))
    blocks = plans[AUTO_PLAN_TARGET_ID].blocks
    assert [(b.start, b.end) for b in blocks] == [(NOW + 6 * H, NOW + 8 * H)]


def test_auto_termin_ausserhalb_fenster_bleibt_aus():
    plans = _run(on=[_period(48, 50, "Laden #auto")], config=_config(auto=False))
    assert plans == {}


def test_noauto_schlaegt_auto():
    plans = _run(on=[_period(0, 24, "#auto")], off=[_period(5, 9)], config=_config(auto=False))
    blocks = plans[AUTO_PLAN_TARGET_ID].blocks
    assert blocks and all(b.end <= NOW + 5 * H or b.start >= NOW + 9 * H for b in blocks)


def test_gaps():
    s, e = NOW, NOW + 10 * H
    assert _gaps([], s, e) == [(s, e)]
    assert _gaps([(NOW + 2 * H, NOW + 4 * H), (NOW + 3 * H, NOW + 5 * H)], s, e) == [
        (s, NOW + 2 * H), (NOW + 5 * H, e)]
    assert _gaps([(NOW - H, NOW + 11 * H)], s, e) == []


def test_noauto_laedt_in_aussergewoehnlich_guenstigen_stunden():
    # Schwelle 0,10 €: die Stunden 5–8 sind „günstigste 5 %“ → dort darf geladen werden.
    plans = _run(off=[_period(-24, 24 * 21)], threshold=0.10, soc=70)
    blocks = plans[AUTO_PLAN_TARGET_ID].blocks
    assert [(b.start, b.end) for b in blocks] == [(NOW + 5 * H, NOW + 7 * H)]


def test_noauto_schwelle_zu_niedrig_laedt_nicht():
    plans = _run(off=[_period(-24, 24 * 21)], threshold=0.05)
    assert plans[AUTO_PLAN_TARGET_ID].blocks == ()


def test_expensive_parts():
    from tibber_charge.main import _expensive_parts
    parts = _expensive_parts([(NOW + 4 * H, NOW + 10 * H)], _prices(), 0.10)
    assert parts == [(NOW + 4 * H, NOW + 5 * H), (NOW + 9 * H, NOW + 10 * H)]


# ---- Preishistorie ----

def test_percentile():
    from tibber_charge.tibber.history import percentile
    values = [i / 100 for i in range(1, 101)]
    assert percentile(values, 5) == 0.05
    assert percentile(values, 0.1) == 0.01
    assert percentile(values, 100) == 1.0


def test_cheap_threshold_holt_einmal_pro_tag():
    from tibber_charge.tibber import history
    st = State()
    totals = [((NOW - (720 - i) * H).isoformat(), i / 1000) for i in range(720)]
    with patch.object(history, "fetch_price_history", return_value=totals) as fetch:
        assert history.cheap_threshold(st, "k", NOW, 5) == pytest.approx(0.035)
        assert history.cheap_threshold(st, "k", NOW + 23 * H, 5) == pytest.approx(0.035)
        assert fetch.call_count == 1
        history.cheap_threshold(st, "k", NOW + 25 * H, 5)
        assert fetch.call_count == 2
    assert history.cheap_threshold(st, "k", NOW, 0) is None


def test_cheap_threshold_fehler_nutzt_cache_und_wartet():
    import requests
    from tibber_charge.tibber import history
    st = State()
    st.price_history = {"fetched_at": (NOW - 48 * H).isoformat(), "totals": [0.2] * 720}
    with patch.object(history, "fetch_price_history", side_effect=requests.ConnectionError("x")) as fetch:
        assert history.cheap_threshold(st, "k", NOW, 5) == 0.2
        history.cheap_threshold(st, "k", NOW + timedelta(minutes=15), 5)
        assert fetch.call_count == 1


def test_cheap_threshold_zu_wenig_historie():
    from tibber_charge.tibber import history
    st = State()
    with patch.object(history, "fetch_price_history", return_value=[(NOW.isoformat(), 0.2)] * 24):
        assert history.cheap_threshold(st, "k", NOW, 5) is None


def test_config_noauto_cheap_percentile(tmp_path):
    import json
    from tibber_charge.config import load_config
    base = {"TIBBER_API_KEY": "k", "GOOGLE_CALENDAR_ID": "c"}
    (tmp_path / "config.json").write_text(json.dumps(base))
    assert load_config(str(tmp_path)).charging.noauto_cheap_percentile == 5.0
    (tmp_path / "config.json").write_text(json.dumps({**base, "CHARGING": {"noauto_cheap_percentile": 0}}))
    assert load_config(str(tmp_path)).charging.noauto_cheap_percentile == 0.0


def test_alter_cache_ohne_zeitstempel_wird_neu_geholt():
    from tibber_charge.tibber import history
    st = State()
    st.price_history = {"fetched_at": NOW.isoformat(), "totals": [0.2] * 720}
    with patch.object(history, "fetch_price_history",
                      return_value=[(NOW.isoformat(), 0.3)]) as fetch:
        assert history.recent_prices(st, "k", NOW) == [(NOW, 0.3)]
        assert fetch.call_count == 1
