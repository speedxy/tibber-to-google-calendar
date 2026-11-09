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
        charging=SimpleNamespace(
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


def _run(*, targets=(), on=(), off=(), config=None, soc=70):
    with patch("tibber_charge.main.load_charge_targets", return_value=list(targets)), \
         patch("tibber_charge.main.load_auto_periods", return_value=(list(on), list(off))):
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
