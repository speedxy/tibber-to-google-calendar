"""Tests für km-Ladeziele ("150km #charge"): Parser, Reichweite, Umrechnung."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tibber_charge.gcal.charge_targets import ChargeTarget, load_charge_targets, parse_km, parse_title
from tibber_charge.gcal.charging_sync import build_target_description
from tibber_charge.main import _resolve_km_targets
from tibber_charge.planning.types import ChargePlan
from tibber_charge.vehicle.base import VehicleStatus
from tibber_charge.vehicle.tibber import parse_device

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)


def test_parse_km():
    assert parse_km("150km #charge") == 150
    assert parse_km("Hamburg 150 KM #charge") == 150
    assert parse_km("#charge 80%") is None
    assert parse_km("0km #charge") is None


def test_prozent_und_km_nimmt_prozent():
    soc, _, warnings = parse_title("80% 150km #charge")
    assert soc == 80
    assert any("soc_und_km" in w for w in warnings)


@patch("tibber_charge.gcal.charge_targets.build")
def test_km_ziel_wird_geladen(build_mock):
    service = MagicMock()
    build_mock.return_value = service
    service.events.return_value.list.return_value.execute.return_value = {
        "accessRole": "owner",
        "items": [{"id": "e1", "summary": "Hamburg 150km #charge",
                   "start": {"dateTime": "2026-10-31T07:00:00+01:00"}}],
    }
    [t] = load_charge_targets("cal", None, NOW, NOW + timedelta(days=7))
    assert t.target_km == 150
    assert t.parse_warnings == ()


def test_tibber_liefert_reichweite_in_km():
    device = {"capabilities": [
        {"id": "storage.stateOfCharge", "value": 50},
        {"id": "range.remaining", "value": 210000},
    ]}
    assert parse_device(device, "Auto", "tibber").range_km == 210.0
    device["capabilities"].pop()
    assert parse_device(device, "Auto", "tibber").range_km is None


def _target(km: int) -> ChargeTarget:
    return ChargeTarget(deadline=NOW + timedelta(days=2), target_soc=0, car_id=None,
                        source_event_id="e1", source_event_summary=f"{km}km #charge", target_km=km)


def _config(range_at_100=None, reserve=20):
    return SimpleNamespace(
        vehicle=SimpleNamespace(range_km_at_100=range_at_100),
        charging=SimpleNamespace(km_reserve_soc=reserve),
    )


def _status(soc=50, range_km=210.0) -> VehicleStatus:
    return VehicleStatus(soc=soc, is_connected=True, is_charging=False, last_updated_at=None,
                         vehicle_name="Auto", source="tibber", range_km=range_km)


def test_km_ziel_live_aus_reichweite():
    # 210 km bei 50 % → 4,2 km/%; 150 km → 36 % (aufgerundet) + 20 Reserve
    [t] = _resolve_km_targets([_target(150)], _status(), _config())
    assert t.target_soc == 56
    assert t.target_km == 150


def test_km_ziel_rueckfall_auf_config():
    [t] = _resolve_km_targets([_target(150)], _status(range_km=None), _config(range_at_100=500))
    assert t.target_soc == 50  # 150 / 5 + 20
    # Bei sehr niedrigem SoC ist range/SoC zu ungenau → Config
    [t] = _resolve_km_targets([_target(150)], _status(soc=5, range_km=21.0), _config(range_at_100=500))
    assert t.target_soc == 50


def test_km_ziel_ohne_grundlage_entfaellt():
    assert _resolve_km_targets([_target(150)], _status(range_km=None), _config()) == []
    assert _resolve_km_targets([_target(150)], None, _config()) == []


def test_km_ziel_maximal_100():
    [t] = _resolve_km_targets([_target(500)], _status(), _config())
    assert t.target_soc == 100
    assert any("km_ziel_über_100" in w for w in t.parse_warnings)


def test_prozent_ziele_bleiben_unveraendert():
    t = ChargeTarget(deadline=NOW, target_soc=80, car_id=None, source_event_id="e2",
                     source_event_summary="80% #charge")
    assert _resolve_km_targets([t], None, SimpleNamespace()) == [t]


def test_beschreibung_nennt_km():
    plan = ChargePlan(target_event_id="e1", target_soc=56, deadline=NOW, current_soc=30,
                      capacity_kwh=60.0, net_kw=10.0, kwh_needed=17.0, blocks=(), feasible=False,
                      plan_hash="h", target_km=150)
    assert "→ 56% (für 150 km)" in build_target_description(plan, "Auto")
