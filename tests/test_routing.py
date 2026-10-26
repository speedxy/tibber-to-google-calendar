"""Tests für #charge-Ziele mit Ort statt % oder km (Nominatim + OSRM, gecacht)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import responses

from tibber_charge import routing
from tibber_charge.config import RoutingConfig
from tibber_charge.gcal.charge_targets import ChargeTarget, load_charge_targets
from tibber_charge.main import _resolve_location_targets
from tibber_charge.state import State

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
NOMINATIM = f"{RoutingConfig.nominatim_url}/search"
OSRM = f"{RoutingConfig.osrm_url}/route/v1/driving/10.69,53.87;10.0,53.55"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(routing.time, "sleep", lambda s: None)


def _config(**routing_overrides):
    return SimpleNamespace(
        routing=RoutingConfig(**routing_overrides),
        forecast=SimpleNamespace(latitude=53.87, longitude=10.69),
    )


def _mock_ok(km: float = 68.0):
    responses.get(NOMINATIM, json=[{"lat": "53.55", "lon": "10.0"}])
    responses.get(OSRM, json={"code": "Ok", "routes": [{"distance": km * 1000}]})


@responses.activate
def test_entfernung_wird_gecacht():
    _mock_ok()
    cache: dict = {}
    assert routing.distance_km("Hamburg", _config(), cache, NOW) == pytest.approx(68.0)
    assert routing.distance_km("Hamburg", _config(), cache, NOW + timedelta(days=1)) == pytest.approx(68.0)
    assert len(responses.calls) == 2  # ein Geocoding + eine Route, zweiter Lauf aus dem Cache


@responses.activate
def test_unbekannter_ort_wird_nicht_dauernd_abgefragt():
    responses.get(NOMINATIM, json=[])
    cache: dict = {}
    assert routing.distance_km("Nirgendwo", _config(), cache, NOW) is None
    assert routing.distance_km("Nirgendwo", _config(), cache, NOW + timedelta(hours=1)) is None
    assert len(responses.calls) == 1
    # nach FAILURE_TTL neuer Versuch
    assert routing.distance_km("Nirgendwo", _config(), cache, NOW + timedelta(hours=7)) is None
    assert len(responses.calls) == 2


@responses.activate
def test_heimadresse_wird_geocodiert():
    responses.get(NOMINATIM, json=[{"lat": "53.87", "lon": "10.69"}])
    _mock_ok()
    cache: dict = {}
    km = routing.distance_km("Hamburg", _config(home_address="Zuhause 1, Lübeck"), cache, NOW)
    assert km == pytest.approx(68.0)
    assert "home:Zuhause 1, Lübeck" in cache


def test_prune_entfernt_alte_eintraege():
    cache = {
        "alt": {"km": 1.0, "at": (NOW - timedelta(days=31)).isoformat(), "error": None},
        "neu": {"km": 1.0, "at": NOW.isoformat(), "error": None},
    }
    routing.prune_cache(cache, NOW)
    assert list(cache) == ["neu"]


@patch("tibber_charge.gcal.charge_targets.build")
def test_termin_ohne_ziel_mit_ort(build_mock):
    service = MagicMock()
    build_mock.return_value = service
    service.events.return_value.list.return_value.execute.return_value = {
        "accessRole": "owner",
        "items": [
            {"id": "e1", "summary": "Oma #charge", "location": "Hamburg",
             "start": {"dateTime": "2026-10-31T07:00:00+01:00"}},
            {"id": "e2", "summary": "Kiel 80% #charge", "location": "Kiel",
             "start": {"dateTime": "2026-10-31T09:00:00+01:00"}},
            {"id": "e3", "summary": "Ohne alles #charge",
             "start": {"dateTime": "2026-10-31T10:00:00+01:00"}},
        ],
    }
    t1, t2 = load_charge_targets("cal", None, NOW, NOW + timedelta(days=7))
    assert (t1.location, t1.target_km) == ("Hamburg", None)
    assert (t2.location, t2.target_soc) == (None, 80)  # % gewinnt, Ort egal


def _target() -> ChargeTarget:
    return ChargeTarget(deadline=NOW + timedelta(days=2), target_soc=0, car_id=None,
                        source_event_id="e1", source_event_summary="Oma #charge", location="Hamburg")


@responses.activate
def test_ort_wird_hin_und_zurueck_km_ziel():
    _mock_ok(67.4)
    [t] = _resolve_location_targets([_target()], _config(), State(), NOW)
    assert t.target_km == 135  # ceil(2 × 67,4)


@responses.activate
def test_ort_nur_hinweg():
    _mock_ok(67.4)
    [t] = _resolve_location_targets([_target()], _config(round_trip=False), State(), NOW)
    assert t.target_km == 68


@responses.activate
def test_ort_ohne_entfernung_entfaellt():
    responses.get(NOMINATIM, status=503)
    assert _resolve_location_targets([_target()], _config(), State(), NOW) == []
    assert _resolve_location_targets([_target()], _config(enabled=False), State(), NOW) == []
