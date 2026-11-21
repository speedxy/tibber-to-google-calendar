"""Tests: #nocharge-Sperrzonen, Auto nicht eingesteckt, Abgleich des Schaltzustands mit HA."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import responses

from tibber_charge.gcal.charge_targets import BlockedPeriod, load_blocked_periods, parse_title
from tibber_charge.gcal.charging_sync import _retire_child
from tibber_charge.localtime import set_timezone
from tibber_charge.main import _apply_plug_sensor, _drive_charging, _plan_charge_targets
from tibber_charge.planning.linear import LinearStrategy
from tibber_charge.planning.types import ChargeBlock, ChargePlan
from tibber_charge.prices.types import UnifiedPrice
from tibber_charge.state import State
from tibber_charge.vehicle.base import VehicleStatus

from tests.test_drive_charging import _config as _ha_config
from tests.test_plug_sensor import BASE, PLUG, _config as _plug_config
from tests.test_linear_strategy import _now, _price, _target


NOW = datetime(2026, 10, 24, 22, 0, tzinfo=timezone.utc)


# --- Planer ---

def test_sperrzone_wird_nicht_verplant():
    """Günstigste Stunden 14–16 Uhr liegen in einer Sperrzone → Planer weicht aus."""
    prices = [_price(h, 0.10 if h in (0, 1) else 0.20 + h / 100) for h in range(24)]
    blocked = [(_now(), _now() + timedelta(hours=2))]
    plan = LinearStrategy(buffer_factor=1.0).plan(
        target=_target(soc=60), current_soc=50, capacity_kwh=60.0, net_kw=10.0,
        prices=prices, now=_now(), blocked=blocked,
    )
    assert all(b.start >= _now() + timedelta(hours=2) for b in plan.blocks)
    assert plan.blocks[0].start == _now() + timedelta(hours=2)


def test_sperrzone_mitten_im_slot_sperrt_den_ganzen_slot():
    prices = [_price(h, 0.20) for h in range(24)]
    blocked = [(_now() + timedelta(minutes=50), _now() + timedelta(minutes=70))]
    plan = LinearStrategy(buffer_factor=1.0).plan(
        target=_target(soc=100), current_soc=0, capacity_kwh=60.0, net_kw=10.0,
        prices=prices, now=_now(), blocked=blocked,
    )
    starts = {b.start for b in plan.blocks} | {b.end for b in plan.blocks}
    # 14:45–15:15 fehlt: ein Block endet um 14:45, der nächste beginnt um 15:15
    assert _now() + timedelta(minutes=45) in starts
    assert _now() + timedelta(minutes=75) in starts


def test_nicht_eingesteckt_ueberspringt_laufenden_slot():
    prices = [_price(0, 0.10)] + [_price(h, 0.30) for h in range(1, 24)]
    now = _now() + timedelta(minutes=2)
    plan = LinearStrategy(buffer_factor=1.0).plan(
        target=_target(soc=55), current_soc=50, capacity_kwh=60.0, net_kw=10.0,
        prices=prices, now=now, skip_current_slot=True,
    )
    assert plan.blocks[0].start == _now() + timedelta(minutes=15)


# --- #nocharge lesen ---

def test_nocharge_ist_kein_ladeziel():
    assert parse_title("Urlaub #nocharge 80%")[0] is None


@patch("tibber_charge.gcal.charge_targets.build")
def test_load_blocked_periods_mit_ganztaegigem_termin(build_mock):
    set_timezone("Europe/Berlin")
    service = MagicMock()
    build_mock.return_value = service
    service.events.return_value.list.return_value.execute.return_value = {"items": [
        {"summary": "Hamburg #nocharge",
         "start": {"dateTime": "2026-10-26T07:00:00+01:00"},
         "end": {"dateTime": "2026-10-26T18:00:00+01:00"}},
        {"summary": "Urlaub #NoCharge",
         "start": {"date": "2026-10-28"}, "end": {"date": "2026-10-30"}},
        {"summary": "#nochargefoo fuzzy-Treffer", "start": {"date": "2026-10-28"}, "end": {"date": "2026-10-29"}},
    ]}
    periods = load_blocked_periods("cal", None, NOW, NOW + timedelta(days=7))
    assert [p.summary for p in periods] == ["Hamburg #nocharge", "Urlaub #NoCharge"]
    assert periods[0].end.isoformat() == "2026-10-26T18:00:00+01:00"
    assert periods[1].start.isoformat() == "2026-10-28T00:00:00+01:00"
    assert periods[1].end.isoformat() == "2026-10-30T00:00:00+01:00"


def _prices(hours: int) -> list[UnifiedPrice]:
    return [
        UnifiedPrice(startsAt=(NOW + timedelta(hours=h)).isoformat(),
                     total=0.10 if h in (0, 1) else 0.30,
                     level="NORMAL", source="tibber", confidence=1.0)
        for h in range(hours)
    ]


def _plan_config():
    return SimpleNamespace(
        google_calendar_id="cal", tibber_api_key="key",
        charging=SimpleNamespace(
            target_lookahead_days=30, targets_or=lambda default: (default,), auto_plan_enabled=True, auto_plan_target_soc=100, auto_plan_min_gap=3, targets_as_minimum=False,
            buffer_factor=1.0, slot_minutes=15, max_cycles_warning=3,
        ),
        vehicle=SimpleNamespace(battery_capacity_kwh=60.0),
        wallbox=SimpleNamespace(net_kw=10.0),
    )


def _status(connected: bool, from_wallbox: bool) -> VehicleStatus:
    return VehicleStatus(soc=90, is_connected=connected, is_charging=False, last_updated_at=None,
                         vehicle_name="Auto", source="tibber", connection_from_wallbox=from_wallbox)


@patch("tibber_charge.main.load_charge_targets", return_value=[])
def test_planung_beachtet_sperrzonen_aus_dem_kalender(_load):
    blocked = [BlockedPeriod(NOW, NOW + timedelta(hours=1), "Weg #nocharge")]
    with patch("tibber_charge.main.load_blocked_periods", return_value=blocked):
        [plan], _ = _plan_charge_targets(_plan_config(), None, State(), _status(True, True), _prices(24), NOW)
    # 10 % von 60 kWh = 6 kWh; 22–23 Uhr gesperrt → 23 Uhr (auch 10 ct)
    assert plan.blocks[0].start == NOW + timedelta(hours=1)


@patch("tibber_charge.main.load_charge_targets", return_value=[])
def test_nicht_eingesteckt_laut_wallbox_verschiebt_plan(_load):
    [plan], _ = _plan_charge_targets(_plan_config(), None, State(), _status(False, True), _prices(24), NOW)
    assert plan.blocks[0].start == NOW + timedelta(minutes=15)


@patch("tibber_charge.main.load_charge_targets", return_value=[])
def test_nicht_eingesteckt_nur_laut_tibber_verschiebt_nicht(_load):
    """Tibber meldet den Stecker verzögert, darauf wird nicht verschoben."""
    [plan], _ = _plan_charge_targets(_plan_config(), None, State(), _status(False, False), _prices(24), NOW)
    assert plan.blocks[0].start == NOW


@responses.activate
def test_plug_sensor_markiert_quelle():
    responses.get(f"{BASE}/api/states/{PLUG}", json={"state": "off"})
    status = VehicleStatus(soc=19, is_connected=True, is_charging=False, last_updated_at=None,
                           vehicle_name="Auto", source="tibber")
    result = _apply_plug_sensor(_plug_config(), status)
    assert result.is_connected is False
    assert result.connection_from_wallbox is True


# --- Kalender-Verlauf ---

def _child(start_min: int, end_min: int) -> dict:
    return {"id": "c", "start": (NOW + timedelta(minutes=start_min)).isoformat(),
            "end": (NOW + timedelta(minutes=end_min)).isoformat()}


@patch("tibber_charge.gcal.charging_sync.update_event", return_value=True)
@patch("tibber_charge.gcal.charging_sync.delete_event_by_id", return_value=True)
def test_termin_ab_laufendem_slot_wird_geloescht(delete_mock, update_mock):
    """Planer verwirft den laufenden Slot (Auto nicht da) → Termin hat nie geladen."""
    _retire_child("cal", None, _child(0, 120), NOW + timedelta(seconds=5))
    delete_mock.assert_called_once()
    update_mock.assert_not_called()


@patch("tibber_charge.gcal.charging_sync.update_event", return_value=True)
@patch("tibber_charge.gcal.charging_sync.delete_event_by_id", return_value=True)
def test_laufender_termin_endet_am_slotbeginn(delete_mock, update_mock):
    _retire_child("cal", None, _child(-60, 120), NOW + timedelta(seconds=5))
    delete_mock.assert_not_called()
    assert update_mock.call_args.kwargs["end_time"] == NOW


# --- Abgleich Schaltzustand ---

def _active_plan() -> ChargePlan:
    block = ChargeBlock(start=datetime(2026, 5, 21, 21, 0, tzinfo=timezone.utc),
                        end=datetime(2026, 5, 21, 23, 0, tzinfo=timezone.utc),
                        expected_kwh=10.0, expected_cost_eur=2.0, price_eur_per_kwh=0.2,
                        source="tibber", confidence=1.0)
    return ChargePlan(target_event_id="e", target_soc=80, deadline=block.end, current_soc=10,
                      capacity_kwh=60.0, net_kw=10.0, kwh_needed=10.0, blocks=(block,),
                      feasible=True, plan_hash="h", warnings=())


@patch("tibber_charge.main.HomeAssistantClient")
def test_von_aussen_ausgeschaltet_wird_wieder_eingeschaltet(client_cls):
    """Notaus hat den Schalter umgelegt, das Skript glaubt noch an "on"."""
    client = client_cls.return_value
    client.get_state.return_value = "off"
    client.set_input_boolean.return_value = True
    state = State()
    state.hardware.last_charging_state = "on"

    _drive_charging(_ha_config(), state, [_active_plan()], datetime(2026, 5, 21, 22, 0, tzinfo=timezone.utc))

    client.set_input_boolean.assert_called_once_with("input_boolean.wb", True)
    assert state.hardware.last_charging_state == "on"


@patch("tibber_charge.main.HomeAssistantClient")
def test_ha_nicht_lesbar_bleibt_bei_idempotenz(client_cls):
    client = client_cls.return_value
    client.get_state.return_value = None
    state = State()
    state.hardware.last_charging_state = "on"

    _drive_charging(_ha_config(), state, [_active_plan()], datetime(2026, 5, 21, 22, 0, tzinfo=timezone.utc))

    client.set_input_boolean.assert_not_called()


@patch("tibber_charge.main.HomeAssistantClient")
def test_abweichung_wird_uebernommen(client_cls):
    """HA steht schon auf dem gewünschten Wert → kein Schalt-Call, State zieht nach."""
    client = client_cls.return_value
    client.get_state.return_value = "off"
    state = State()
    state.hardware.last_charging_state = "on"

    _drive_charging(_ha_config(), state, [], datetime(2026, 5, 21, 22, 0, tzinfo=timezone.utc))

    client.set_input_boolean.assert_not_called()
    assert state.hardware.last_charging_state == "off"


# --- Erinnerung "Kabel vergessen" ---

from tibber_charge.config import Config, HomeAssistantConfig, load_config  # noqa: E402
from tibber_charge.main import _remind_unplugged  # noqa: E402

# 21:30 Berlin (Winterzeit) = 20:30 UTC
EVENING = datetime(2026, 10, 25, 20, 30, tzinfo=timezone.utc)


def _notify_config(service: str | None = "notify.mobile_app_test") -> Config:
    return Config(
        tibber_api_key="x", google_calendar_id="y",
        homeassistant=HomeAssistantConfig(
            enabled=True, api_token="tok", plug_entity_id=PLUG, notify_service=service,
        ),
    )


def _night_plan(start_h: float = 6.5) -> ChargePlan:
    """Block ab EVENING + start_h Stunden, 2 h lang."""
    start = EVENING + timedelta(hours=start_h)
    block = ChargeBlock(start=start, end=start + timedelta(hours=2), expected_kwh=20.0,
                        expected_cost_eur=4.0, price_eur_per_kwh=0.2, source="tibber", confidence=1.0)
    return ChargePlan(target_event_id="auto-plan", target_soc=100, deadline=block.end, current_soc=60,
                      capacity_kwh=60.0, net_kw=10.0, kwh_needed=20.0, blocks=(block,),
                      feasible=True, plan_hash="h", warnings=())


@patch("tibber_charge.main.HomeAssistantClient")
def test_erinnerung_abends_wenn_nachts_geladen_wird(client_cls):
    set_timezone("Europe/Berlin")
    client = client_cls.return_value
    client.notify.return_value = True
    state = State()

    _remind_unplugged(_notify_config(), state, [_night_plan()], _status(False, True), EVENING)

    service, title, message = client.notify.call_args.args
    assert service == "notify.mobile_app_test"
    assert "ab 04:00 Uhr (20 kWh)" in message  # 20:30 UTC + 6,5 h = 03:00 UTC = 04:00 Berlin
    assert state.hardware.last_unplugged_reminder == "2026-10-25"

    # Zweiter Lauf am selben Abend: keine weitere Nachricht
    client.notify.reset_mock()
    _remind_unplugged(_notify_config(), state, [_night_plan()], _status(False, True), EVENING + timedelta(minutes=15))
    client.notify.assert_not_called()


@patch("tibber_charge.main.HomeAssistantClient")
def test_keine_erinnerung_vor_erinnerungszeit_eingesteckt_oder_ohne_nachtblock(client_cls):
    set_timezone("Europe/Berlin")
    client = client_cls.return_value
    afternoon = EVENING - timedelta(hours=5)
    _remind_unplugged(_notify_config(), State(), [_night_plan(6.5)], _status(False, True), afternoon)
    _remind_unplugged(_notify_config(), State(), [_night_plan()], _status(True, True), EVENING)
    # Tibber-Steckerstatus allein reicht nicht
    _remind_unplugged(_notify_config(), State(), [_night_plan()], _status(False, False), EVENING)
    # Block erst morgen Nachmittag (nach 21:00 + 12 h)
    _remind_unplugged(_notify_config(), State(), [_night_plan(15)], _status(False, True), EVENING)
    _remind_unplugged(_notify_config(service=None), State(), [_night_plan()], _status(False, True), EVENING)
    client.notify.assert_not_called()


@responses.activate
def test_notify_ruft_ha_dienst():
    from tibber_charge.hardware.homeassistant import HomeAssistantClient
    responses.post(f"{BASE}/api/services/notify/mobile_app_test", json=[])
    assert HomeAssistantClient(BASE, "tok").notify("notify.mobile_app_test", "T", "M") is True
    assert responses.calls[0].request.body == b'{"title": "T", "message": "M"}'


def test_config_erinnerungszeit(tmp_path):
    import json
    (tmp_path / "config.json").write_text(json.dumps({
        "TIBBER_API_KEY": "k", "GOOGLE_CALENDAR_ID": "c",
        "HOMEASSISTANT": {"enabled": True, "notify_service": "notify.x", "unplugged_reminder_time": "7:5"},
    }))
    cfg = load_config(str(tmp_path))
    assert cfg.homeassistant.notify_service == "notify.x"
    assert cfg.homeassistant.unplugged_reminder_time == "07:05"
    (tmp_path / "config.json").write_text(json.dumps({
        "TIBBER_API_KEY": "k", "GOOGLE_CALENDAR_ID": "c",
        "HOMEASSISTANT": {"enabled": True, "unplugged_reminder_time": "abends"},
    }))
    cfg = load_config(str(tmp_path))
    assert cfg.homeassistant.enabled is True
    assert cfg.homeassistant.unplugged_reminder_time == "21:00"
