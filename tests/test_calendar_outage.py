"""Tests: Kalender-Ausfall. Lesefehler gelten nicht als "keine Termine",
die Wallbox-Steuerung läuft mit dem gespeicherten Plan weiter."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import httplib2
import pytest
from googleapiclient.errors import HttpError

from tibber_charge import main
from tibber_charge.config import Config, ForecastConfig
from tibber_charge.gcal.charge_targets import load_blocked_periods, load_charge_targets
from tibber_charge.gcal.events import CalendarUnavailable, delete_event_by_id, list_events_matching
from tibber_charge.gcal.price_events_sync import sync_tibber_events
from tibber_charge.planning.types import ChargeBlock, ChargePlan
from tibber_charge.state import CalendarEventsCache, State


NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


def _http_error(status: int) -> HttpError:
    resp = MagicMock()
    resp.status = status
    resp.reason = "Service Unavailable"
    return HttpError(resp=resp, content=b"{}")


def _plan(target_id: str = "evt1") -> ChargePlan:
    block = ChargeBlock(
        start=NOW - timedelta(minutes=30), end=NOW + timedelta(minutes=30),
        expected_kwh=10.0, expected_cost_eur=3.0, price_eur_per_kwh=0.3,
        source="tibber", confidence=1.0,
        hourly_prices=((NOW - timedelta(minutes=30), 0.3, "tibber"),),
    )
    return ChargePlan(
        target_event_id=target_id, target_soc=80, deadline=NOW + timedelta(hours=5),
        current_soc=20, capacity_kwh=60.0, net_kw=10.0, kwh_needed=10.0,
        blocks=(block,), feasible=True, plan_hash="h", warnings=("Hinweis",), target_km=150,
    )


# --- Lesen der Ziel- und Sperrtermine ---

@pytest.mark.parametrize("error", [
    _http_error(503),
    httplib2.ServerNotFoundError("Unable to find the server at www.googleapis.com"),
    TimeoutError("timed out"),
])
@patch("tibber_charge.gcal.charge_targets.build")
def test_lesefehler_ist_keine_leere_liste(build_mock, error):
    build_mock.return_value.events.return_value.list.return_value.execute.side_effect = error
    with pytest.raises(CalendarUnavailable):
        load_charge_targets("cal", None, NOW, NOW + timedelta(days=7))
    with pytest.raises(CalendarUnavailable):
        load_blocked_periods("cal", None, NOW, NOW + timedelta(days=7))


@patch("tibber_charge.gcal.charge_targets.build")
def test_ladeziele_folgen_pagetoken(build_mock):
    execute = build_mock.return_value.events.return_value.list.return_value.execute
    execute.side_effect = [
        {"accessRole": "owner", "nextPageToken": "t2", "items": [
            {"id": "a", "summary": "80% #charge", "start": {"dateTime": "2026-11-26T07:00:00+01:00"}}]},
        {"accessRole": "owner", "items": [
            {"id": "b", "summary": "60% #charge", "start": {"dateTime": "2026-11-27T07:00:00+01:00"}}]},
    ]
    targets = load_charge_targets("cal", None, NOW, NOW + timedelta(days=7))
    assert [t.source_event_id for t in targets] == ["a", "b"]
    assert all(t.writable for t in targets)


# --- Schreibende Aufrufe: Netzfehler ohne Traceback ---

@patch("tibber_charge.gcal.events.build")
def test_netzfehler_beim_listen_und_loeschen_wird_gefangen(build_mock):
    service = build_mock.return_value
    service.events.return_value.list.return_value.execute.side_effect = (
        httplib2.ServerNotFoundError("kein DNS")
    )
    service.events.return_value.delete.return_value.execute.side_effect = ConnectionResetError()
    assert list_events_matching("cal", None, NOW, NOW + timedelta(days=1), "#charging") == []
    assert delete_event_by_id("cal", None, "e1") is False


@patch("tibber_charge.gcal.price_events_sync.delete_events_matching", return_value=0)
@patch("tibber_charge.gcal.price_events_sync.create_event", return_value=None)
def test_unvollstaendiger_preis_sync_speichert_keinen_hash(_create, _delete):
    prices = [
        {"startsAt": (NOW + timedelta(hours=h)).isoformat(), "total": 0.1, "level": "CHEAP"}
        for h in range(3)
    ]
    cache = sync_tibber_events("cal", None, CalendarEventsCache(events_hash="alt"), prices, NOW)
    assert cache.events_hash is None  # nächster Lauf versucht es erneut


# --- Plan aus dem State ---

def test_plan_roundtrip():
    plan = _plan()
    assert ChargePlan.from_dict(plan.to_dict()) == plan


def test_gespeicherte_plaene_ueberspringen_kaputte_eintraege():
    state = State()
    state.plans.by_target = {
        "evt1": {"plan_hash": "h", "plan_snapshot": _plan().to_dict()},
        "kaputt": {"plan_hash": "x", "plan_snapshot": {"target_event_id": "kaputt"}},
        "alt": {"plan_hash": "y"},
    }
    assert main._stored_plans(state) == [_plan()]


# --- Ablauf ---

def _run(state: State, *, prices: list[dict], creds=object()):
    """Führt _run_locked mit gepatchter Außenwelt aus; liefert die Mocks."""
    config = Config(tibber_api_key="k", google_calendar_id="cal", forecast=ForecastConfig(enabled=False))
    mocks = {
        "drive": MagicMock(), "sync_plans": MagicMock(return_value={}),
        "discard": MagicMock(return_value={}),
        "sync_tibber": MagicMock(return_value=CalendarEventsCache()),
        "sync_forecast": MagicMock(return_value=CalendarEventsCache()),
    }
    with patch.object(main, "load_state", return_value=state), \
         patch.object(main, "save_state"), \
         patch.object(main, "now_local", return_value=NOW), \
         patch.object(main, "fetch_with_cache", return_value=prices), \
         patch.object(main, "fetch_forecast_with_cache", return_value=([], False)), \
         patch.object(main, "fetch_status_with_cache", return_value=None), \
         patch.object(main, "authenticate", return_value=creds), \
         patch.object(main, "_drive_charging", mocks["drive"]), \
         patch.object(main, "sync_charge_plans", mocks["sync_plans"]), \
         patch.object(main, "discard_charging_events_for_targets", mocks["discard"]), \
         patch.object(main, "sync_tibber_events", mocks["sync_tibber"]), \
         patch.object(main, "sync_forecast_events", mocks["sync_forecast"]):
        main._run_locked("/nirgends", config)
    return mocks


def _prices() -> list[dict]:
    return [
        {"startsAt": (NOW + timedelta(hours=h)).isoformat(), "total": 0.3, "level": "NORMAL"}
        for h in range(6)
    ]


def _state_with_plan() -> State:
    state = State()
    state.plans.by_target = {"evt1": {
        "plan_hash": "h", "child_event_ids": ["c1"], "plan_snapshot": _plan().to_dict(),
    }}
    return state


@patch("tibber_charge.main.load_charge_targets", side_effect=CalendarUnavailable("503"))
def test_kalender_ausfall_steuert_mit_gespeichertem_plan(_load):
    state = _state_with_plan()
    mocks = _run(state, prices=_prices())

    assert mocks["drive"].call_args.args[2] == [_plan()]
    # Nichts im Kalender anfassen, gespeicherter Plan bleibt.
    for name in ("sync_plans", "discard", "sync_tibber", "sync_forecast"):
        mocks[name].assert_not_called()
    assert "evt1" in state.plans.by_target


def test_ohne_preise_laeuft_die_steuerung_trotzdem():
    mocks = _run(_state_with_plan(), prices=[])
    assert mocks["drive"].call_args.args[2] == [_plan()]
    mocks["discard"].assert_not_called()


def test_ohne_service_account_laeuft_die_steuerung_trotzdem():
    mocks = _run(_state_with_plan(), prices=_prices(), creds=None)
    assert mocks["drive"].call_args.args[2] == [_plan()]
    mocks["sync_tibber"].assert_not_called()


@patch("tibber_charge.main.load_charge_targets", return_value=[])
def test_normaler_lauf_schaltet_vor_dem_kalender_sync(_load):
    order: list[str] = []
    state = _state_with_plan()
    config = Config(tibber_api_key="k", google_calendar_id="cal", forecast=ForecastConfig(enabled=False))
    with patch.object(main, "load_state", return_value=state), \
         patch.object(main, "save_state"), \
         patch.object(main, "now_local", return_value=NOW), \
         patch.object(main, "fetch_with_cache", return_value=_prices()), \
         patch.object(main, "fetch_forecast_with_cache", return_value=([], False)), \
         patch.object(main, "fetch_status_with_cache", return_value=None), \
         patch.object(main, "authenticate", return_value=object()), \
         patch.object(main, "_drive_charging", side_effect=lambda *a: order.append("drive")), \
         patch.object(main, "discard_charging_events_for_targets",
                      side_effect=lambda *a, **kw: order.append("discard") or {}), \
         patch.object(main, "sync_tibber_events",
                      side_effect=lambda **kw: order.append("tibber") or CalendarEventsCache()), \
         patch.object(main, "sync_forecast_events", return_value=CalendarEventsCache()):
        main._run_locked("/nirgends", config)
    # Kein SoC → keine Pläne → gespeicherte #charging-Termine werden verworfen (wie bisher).
    assert order == ["drive", "discard", "tibber"]
