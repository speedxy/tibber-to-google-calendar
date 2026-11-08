"""Tests: #auto/#noauto im #charge-Titel überschreiben die Auto-Planung."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tibber_charge import localtime
from tibber_charge.gcal.charge_targets import ChargeTarget, parse_auto_mode, parse_title
from tibber_charge.main import AUTO_TAG_LOOKAHEAD, _plan_charge_targets
from tibber_charge.planning.types import AUTO_PLAN_TARGET_ID
from tibber_charge.prices.types import UnifiedPrice
from tibber_charge.state import State
from tibber_charge.vehicle.base import VehicleStatus

NOW = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _berlin():
    localtime.set_timezone("Europe/Berlin")
    yield
    localtime.set_timezone(localtime.DEFAULT_TIMEZONE)


def _prices(hours: int = 24) -> list[UnifiedPrice]:
    return [
        UnifiedPrice(startsAt=(NOW + timedelta(hours=h)).isoformat(),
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


def _status(soc: int = 50) -> VehicleStatus:
    return VehicleStatus(soc=soc, is_connected=True, is_charging=False,
                         last_updated_at=NOW.isoformat(), source="manual", vehicle_name="Auto")


def _target(deadline, soc=80, mode=None, eid="e1"):
    return ChargeTarget(deadline=deadline, target_soc=soc, car_id=None, source_event_id=eid,
                        source_event_summary=f"{soc}% #charge", calendar_id="cal", auto_mode=mode)


def _run(targets, config=None, soc=50):
    with patch("tibber_charge.main.load_charge_targets", return_value=targets) as load:
        plans, _ = _plan_charge_targets(config or _config(), None, State(), _status(soc), _prices(), NOW)
    return plans, load


# ---- Parsing ----

@pytest.mark.parametrize("title, mode", [
    ("80% #charge", None),
    ("80% #charge #noauto", "off"),
    ("80% #charge #NoAuto", "off"),
    ("80% #charge #auto", "on"),
    ("80% #charge #auto #noauto", "off"),
    ("80% #charge #autobahn", None),
])
def test_parse_auto_mode(title, mode):
    assert parse_auto_mode(title) == mode


def test_auto_tags_sind_keine_car_id():
    soc, car, warnings = parse_title("80% #charge #noauto #model3")
    assert (soc, car, warnings) == (80, "model3", [])
    assert parse_title("80% #charge #auto")[1] is None


# ---- Planung ----

def test_noauto_weit_voraus_setzt_auto_planung_aus():
    # Urlaub: Rückkehr in 3 Wochen, bis dahin keine Auto-Planung.
    plans, load = _run([_target(NOW + timedelta(days=21), mode="off")])
    assert plans == []
    assert load.call_args.kwargs["time_max"] == NOW + AUTO_TAG_LOOKAHEAD


def test_normales_ziel_weit_voraus_wird_ignoriert():
    plans, _ = _run([_target(NOW + timedelta(days=21))])
    assert [p.target_event_id for p in plans] == [AUTO_PLAN_TARGET_ID]


def test_noauto_im_fenster_plant_nur_das_ziel():
    t = _target(NOW + timedelta(hours=20), soc=60, mode="off")
    plans, _ = _run([t], config=_config(minimum=True))
    assert [p.target_event_id for p in plans] == ["e1"]
    assert sum(b.expected_kwh for b in plans[0].blocks) == pytest.approx(6.0)


def test_noauto_erreicht_bleibt_auto_planung_aus():
    plans, _ = _run([_target(NOW + timedelta(hours=20), soc=40, mode="off")])
    assert [p.target_event_id for p in plans] == ["e1"]
    assert plans[0].blocks == ()


def test_noauto_im_fenster_mit_weiterem_ziel():
    near = _target(NOW + timedelta(hours=10), soc=60, eid="near")
    far = _target(NOW + timedelta(days=21), mode="off", eid="far")
    plans, _ = _run([near, far])
    assert [p.target_event_id for p in plans] == ["near"]


def test_auto_erzwingt_auto_planung_als_mindestziel():
    t = _target(NOW + timedelta(hours=4), soc=60, mode="on")
    plans, _ = _run([t], config=_config(auto=False, minimum=False))
    ids = [p.target_event_id for p in plans]
    assert ids == [AUTO_PLAN_TARGET_ID, "e1"]
    auto = plans[0]
    assert auto.target_soc == 100
    assert sum(b.expected_kwh for b in auto.blocks if b.end <= t.deadline) >= 6.0
    assert plans[1].blocks == ()


def test_auto_weit_voraus_schaltet_auto_planung_ein():
    plans, _ = _run([_target(NOW + timedelta(days=21), mode="on")], config=_config(auto=False))
    assert [p.target_event_id for p in plans] == [AUTO_PLAN_TARGET_ID]


def test_noauto_schlaegt_auto():
    a = _target(NOW + timedelta(days=10), mode="on", eid="a")
    b = _target(NOW + timedelta(days=21), mode="off", eid="b")
    plans, _ = _run([a, b])
    assert plans == []
