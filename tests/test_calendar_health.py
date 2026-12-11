"""Kalender-Ausfall: merken, nach 2 h einmal melden, bei Erholung Entwarnung."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from tibber_charge.config import Config, HomeAssistantConfig
from tibber_charge.main import _track_calendar_health
from tibber_charge.state import State, load_state, save_state

NOW = datetime(2026, 12, 11, 20, 0, tzinfo=timezone.utc)


def _config(notify: str | None = "notify.mobile_app_test") -> Config:
    return Config(
        tibber_api_key="x", google_calendar_id="y",
        homeassistant=HomeAssistantConfig(enabled=True, api_token="tok", notify_service=notify),
    )


def test_erster_fehler_wird_gemerkt_ohne_push():
    state = State()
    with patch("tibber_charge.main.HomeAssistantClient") as ha:
        _track_calendar_health(_config(), state, "timed out", NOW)
    assert state.health.calendar_failing_since == NOW.isoformat()
    assert state.health.calendar_last_error == "timed out"
    ha.return_value.notify.assert_not_called()


def test_nach_zwei_stunden_genau_ein_push():
    state = State()
    with patch("tibber_charge.main.HomeAssistantClient") as ha:
        ha.return_value.notify.return_value = True
        _track_calendar_health(_config(), state, "timed out", NOW)
        _track_calendar_health(_config(), state, "timed out", NOW + timedelta(hours=1, minutes=59))
        assert ha.return_value.notify.call_count == 0
        _track_calendar_health(_config(), state, "timed out", NOW + timedelta(hours=2))
        _track_calendar_health(_config(), state, "timed out", NOW + timedelta(hours=3))
    assert ha.return_value.notify.call_count == 1
    assert "Kalender nicht lesbar" in ha.return_value.notify.call_args.args[1]
    assert state.health.calendar_failing_since == NOW.isoformat()


def test_fehlgeschlagener_push_wird_wiederholt():
    state = State()
    with patch("tibber_charge.main.HomeAssistantClient") as ha:
        ha.return_value.notify.return_value = False
        _track_calendar_health(_config(), state, "x", NOW)
        _track_calendar_health(_config(), state, "x", NOW + timedelta(hours=2))
        _track_calendar_health(_config(), state, "x", NOW + timedelta(hours=2, minutes=15))
    assert ha.return_value.notify.call_count == 2
    assert state.health.calendar_alert_sent_at is None


def test_erholung_nach_meldung_schickt_entwarnung_und_setzt_zurueck():
    state = State()
    with patch("tibber_charge.main.HomeAssistantClient") as ha:
        ha.return_value.notify.return_value = True
        _track_calendar_health(_config(), state, "x", NOW)
        _track_calendar_health(_config(), state, "x", NOW + timedelta(hours=2))
        _track_calendar_health(_config(), state, None, NOW + timedelta(hours=3))
    assert ha.return_value.notify.call_count == 2
    assert "wieder lesbar" in ha.return_value.notify.call_args.args[1]
    assert state.health.calendar_failing_since is None
    assert state.health.calendar_alert_sent_at is None


def test_kurzer_ausfall_ohne_meldung_bleibt_still():
    state = State()
    with patch("tibber_charge.main.HomeAssistantClient") as ha:
        _track_calendar_health(_config(), state, "x", NOW)
        _track_calendar_health(_config(), state, None, NOW + timedelta(minutes=15))
    ha.return_value.notify.assert_not_called()
    assert state.health.calendar_failing_since is None


def test_ohne_notify_service_kein_ha_aufruf():
    state = State()
    with patch("tibber_charge.main.HomeAssistantClient") as ha:
        _track_calendar_health(_config(notify=None), state, "x", NOW)
        _track_calendar_health(_config(notify=None), state, "x", NOW + timedelta(hours=3))
    ha.assert_not_called()
    assert state.health.calendar_alert_sent_at is None


def test_health_ueberlebt_speichern_und_laden(tmp_path):
    state = State()
    state.health.calendar_failing_since = NOW.isoformat()
    save_state(str(tmp_path), state)
    assert load_state(str(tmp_path)).health.calendar_failing_since == NOW.isoformat()
