"""Tests: lokale Zeitzone für Termine, Ampel-Darstellung der Preis-Termine, Auto-Planung."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tibber_charge import localtime
from tibber_charge.config import load_config
from tibber_charge.gcal.charging_sync import build_charging_event_title, sync_charge_plans
from tibber_charge.gcal.events import create_event
from tibber_charge.gcal.price_events_sync import build_forecast_event, build_tibber_event
from tibber_charge.main import _plan_charge_targets, _price_window_end
from tibber_charge.planning.types import AUTO_PLAN_TARGET_ID, ChargeBlock, ChargePlan
from tibber_charge.prices.types import UnifiedPrice
from tibber_charge.state import PlansCache, State
from tibber_charge.tibber.grouping import group_price_periods
from tibber_charge.vehicle.base import VehicleStatus

NOW = datetime(2026, 10, 19, 20, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _berlin():
    localtime.set_timezone("Europe/Berlin")
    yield
    localtime.set_timezone(localtime.DEFAULT_TIMEZONE)


# ---- Zeitzone ----

@patch("tibber_charge.gcal.events.build")
def test_create_event_nutzt_lokale_zeitzone(build_mock):
    insert = build_mock.return_value.events.return_value.insert
    insert.return_value.execute.return_value = {"id": "x"}
    create_event(NOW, NOW + timedelta(hours=1), "t", "cal", None, color_id="5")
    body = insert.call_args.kwargs["body"]
    assert body["start"] == {"dateTime": "2026-10-19T22:00:00+02:00", "timeZone": "Europe/Berlin"}
    assert body["end"]["timeZone"] == "Europe/Berlin"
    assert body["colorId"] == "5"


def test_config_timezone_default_und_ungueltig(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"TIBBER_API_KEY": "k", "GOOGLE_CALENDAR_ID": "c"}))
    assert load_config(str(tmp_path)).timezone == "Europe/Berlin"
    (tmp_path / "config.json").write_text(json.dumps(
        {"TIBBER_API_KEY": "k", "GOOGLE_CALENDAR_ID": "c", "TIMEZONE": "Mars/Olympus"}))
    assert load_config(str(tmp_path)).timezone == "Europe/Berlin"


def test_ladetermin_beschreibung_in_lokaler_zeit():
    from tibber_charge.gcal.charging_sync import build_charging_event_description
    block = ChargeBlock(start=NOW, end=NOW + timedelta(hours=1), expected_kwh=10.0,
                        expected_cost_eur=2.0, price_eur_per_kwh=0.2, source="tibber", confidence=1.0)
    desc = build_charging_event_description(block, _plan("t1"))
    assert desc.startswith("19.10.2026 22:00–23:00")


# ---- Ampel ----

def test_normal_erzeugt_keine_periode():
    prices = [
        {"startsAt": (NOW + timedelta(hours=h)).isoformat(), "total": 0.30, "level": lvl}
        for h, lvl in enumerate(["CHEAP", "NORMAL", "NORMAL", "EXPENSIVE"])
    ]
    periods = group_price_periods(prices)
    assert periods["CHEAP"] == [(NOW, NOW + timedelta(hours=1))]
    assert "NORMAL" not in periods
    assert periods["EXPENSIVE"] == [(NOW + timedelta(hours=3), NOW + timedelta(hours=4))]


@pytest.mark.parametrize("level, emoji", [
    ("NEGATIVE", "🟢"), ("VERY_CHEAP", "🟢"), ("CHEAP", "🟢"),
    ("NORMAL", "🟡"), ("EXPENSIVE", "🔴"), ("VERY_EXPENSIVE", "🔴"),
])
def test_tibber_titel_ampel(level, emoji):
    title, _ = build_tibber_event(level, [(NOW, 12.3), (NOW + timedelta(hours=1), 15.4)])
    assert title.startswith(emoji)
    assert title.endswith("12.3-15.4ct #Tibber")


def test_tibber_beschreibung_in_lokaler_zeit():
    _, desc = build_tibber_event("CHEAP", [(NOW, 12.3)])
    assert desc == "22:00: 12.3ct"


def test_forecast_titel_ampel():
    p = UnifiedPrice(startsAt=NOW.isoformat(), total=0.18, level="CHEAP",
                     source="epex_predictor", confidence=0.8, raw_total=0.18)
    title, _ = build_forecast_event("CHEAP", [p], "epex_predictor", None)
    assert title == "🟢 Günstig (Prognose): ~18.0ct #Vorhersage"


# ---- Auto-Planung ----

def _plan(target_id: str) -> ChargePlan:
    return ChargePlan(target_event_id=target_id, target_soc=100, deadline=NOW + timedelta(days=1),
                      current_soc=50, capacity_kwh=60.0, net_kw=10.0, kwh_needed=33.0,
                      blocks=(), feasible=True, plan_hash="h", warnings=())


def _prices(hours: int) -> list[UnifiedPrice]:
    return [
        UnifiedPrice(startsAt=(NOW + timedelta(hours=h)).isoformat(),
                     total=0.10 if h in (5, 6, 7, 8) else 0.30,
                     level="NORMAL", source="tibber", confidence=1.0)
        for h in range(hours)
    ]


def _config(auto: bool = True, minimum: bool = False):
    return SimpleNamespace(
        google_calendar_id="cal", tibber_api_key="key",
        charging=SimpleNamespace(
            target_lookahead_days=30, targets_or=lambda default: (default,), auto_plan_enabled=auto, auto_plan_target_soc=100, auto_plan_min_gap=3, targets_as_minimum=minimum,
            buffer_factor=1.0, slot_minutes=60, max_cycles_warning=3,
        ),
        vehicle=SimpleNamespace(battery_capacity_kwh=60.0),
        wallbox=SimpleNamespace(net_kw=10.0),
    )


def _status(soc: int = 50) -> VehicleStatus:
    return VehicleStatus(soc=soc, is_connected=True, is_charging=False,
                         last_updated_at=NOW.isoformat(), source="manual", vehicle_name="Auto")


def test_price_window_end():
    assert _price_window_end(_prices(10)) == NOW + timedelta(hours=10)
    assert _price_window_end([]) is None


@patch("tibber_charge.main.load_charge_targets", return_value=[])
def test_auto_planung_ohne_ladeziel(_load):
    plans, targets = _plan_charge_targets(_config(), None, State(), _status(70), _prices(24), NOW)
    [plan] = plans
    assert plan.target_event_id == AUTO_PLAN_TARGET_ID
    assert plan.target_soc == 100
    assert plan.deadline == NOW + timedelta(hours=24)
    # 30 % von 60 kWh = 18 kWh → 2 Stunden, die günstigsten
    assert [b.start for b in plan.blocks] == [NOW + timedelta(hours=5)]
    assert plan.blocks[0].end == NOW + timedelta(hours=7)
    assert targets[AUTO_PLAN_TARGET_ID].writable is False


@patch("tibber_charge.main.load_charge_targets", return_value=[])
def test_auto_planung_abschaltbar(_load):
    plans, _ = _plan_charge_targets(_config(auto=False), None, State(), _status(), _prices(24), NOW)
    assert plans == []


@patch("tibber_charge.main.load_charge_targets", return_value=[])
def test_auto_planung_nicht_bei_fast_vollem_akku(_load):
    # Tibber meldet ein volles Auto teils mit 99 % → kein Mini-Ladefenster.
    plans, _ = _plan_charge_targets(_config(), None, State(), _status(99), _prices(24), NOW)
    assert plans == []
    plans, _ = _plan_charge_targets(_config(), None, State(), _status(98), _prices(24), NOW)
    assert plans == []


@patch("tibber_charge.main.load_charge_targets", return_value=[])
def test_auto_planung_ab_mindestabstand(_load):
    plans, _ = _plan_charge_targets(_config(), None, State(), _status(97), _prices(24), NOW)
    assert [p.target_event_id for p in plans] == [AUTO_PLAN_TARGET_ID]
    assert plans[0].blocks


def _auto_state(kwh_needed: float) -> State:
    st = State()
    st.plans.by_target[AUTO_PLAN_TARGET_ID] = {"plan_snapshot": {"kwh_needed": kwh_needed}}
    return st


@patch("tibber_charge.main.load_charge_targets", return_value=[])
def test_laufender_auto_plan_laedt_bis_zum_ziel(_load):
    # Hysterese: Mitten im Laden bei 98 % nicht abbrechen.
    plans, _ = _plan_charge_targets(_config(), None, _auto_state(3.0), _status(98), _prices(24), NOW)
    assert [p.target_event_id for p in plans] == [AUTO_PLAN_TARGET_ID]
    assert plans[0].blocks
    plans, _ = _plan_charge_targets(_config(), None, _auto_state(3.0), _status(100), _prices(24), NOW)
    assert plans == []


@patch("tibber_charge.main.load_charge_targets", return_value=[])
def test_erledigter_auto_plan_startet_nicht_neu(_load):
    plans, _ = _plan_charge_targets(_config(), None, _auto_state(0.0), _status(98), _prices(24), NOW)
    assert plans == []


def test_config_auto_plan_min_gap(tmp_path):
    import json
    from tibber_charge.config import load_config
    base = {"TIBBER_API_KEY": "k", "GOOGLE_CALENDAR_ID": "c"}
    (tmp_path / "config.json").write_text(json.dumps(base))
    assert load_config(str(tmp_path)).charging.auto_plan_min_gap == 3
    (tmp_path / "config.json").write_text(json.dumps({**base, "CHARGING": {"auto_plan_min_gap": 0}}))
    assert load_config(str(tmp_path)).charging.auto_plan_min_gap == 0


def test_ladeziel_im_fenster_verhindert_auto_planung():
    from tibber_charge.gcal.charge_targets import ChargeTarget
    t = ChargeTarget(deadline=NOW + timedelta(hours=10), target_soc=80, car_id=None,
                     source_event_id="e1", source_event_summary="80% #charge", calendar_id="cal")
    with patch("tibber_charge.main.load_charge_targets", return_value=[t]):
        plans, _ = _plan_charge_targets(_config(), None, State(), _status(), _prices(24), NOW)
    assert [p.target_event_id for p in plans] == ["e1"]


def test_erreichtes_ladeziel_im_fenster_erlaubt_auto_planung():
    from tibber_charge.gcal.charge_targets import ChargeTarget
    t = ChargeTarget(deadline=NOW + timedelta(hours=10), target_soc=10, car_id=None,
                     source_event_id="e1", source_event_summary="10% #charge", calendar_id="cal")
    with patch("tibber_charge.main.load_charge_targets", return_value=[t]):
        plans, _ = _plan_charge_targets(_config(), None, State(), _status(20), _prices(24), NOW)
    assert [p.target_event_id for p in plans] == ["e1", AUTO_PLAN_TARGET_ID]
    assert plans[0].blocks == ()
    assert plans[1].blocks


def test_ladeziel_hinter_fenster_wird_von_auto_planung_abgedeckt():
    from tibber_charge.gcal.charge_targets import ChargeTarget
    t = ChargeTarget(deadline=NOW + timedelta(days=5), target_soc=80, car_id=None,
                     source_event_id="e1", source_event_summary="80% #charge", calendar_id="cal")
    with patch("tibber_charge.main.load_charge_targets", return_value=[t]):
        plans, _ = _plan_charge_targets(_config(), None, State(), _status(), _prices(24), NOW)
    assert [p.target_event_id for p in plans] == [AUTO_PLAN_TARGET_ID]


@patch("tibber_charge.gcal.charging_sync.list_events_matching", return_value=[])
@patch("tibber_charge.gcal.charging_sync.update_event_description")
@patch("tibber_charge.gcal.charging_sync.create_event", return_value="child")
def test_auto_plan_patcht_keine_terminbeschreibung(create_mock, update_mock, _list):
    block = ChargeBlock(start=NOW, end=NOW + timedelta(hours=1), expected_kwh=10.0,
                        expected_cost_eur=2.0, price_eur_per_kwh=0.2, source="tibber", confidence=1.0)
    plan = ChargePlan(**{**_plan(AUTO_PLAN_TARGET_ID).__dict__, "blocks": (block,)})
    sync_charge_plans("cal", None, PlansCache(), [plan], "Auto", NOW)
    update_mock.assert_not_called()
    assert "Auto-Planung" in create_mock.call_args.kwargs["summary"]
    assert "Auto-Planung" in build_charging_event_title(plan, "Auto")


# ---- Preise in Ladeterminen ----

def _priced_block(source: str) -> ChargeBlock:
    return ChargeBlock(
        start=NOW, end=NOW + timedelta(hours=2), expected_kwh=20.0, expected_cost_eur=6.0,
        price_eur_per_kwh=0.30, source=source, confidence=0.5,
        slot_prices=((NOW, 0.287, source), (NOW + timedelta(hours=1), 0.315, source)),
    )


def test_ladetermin_titel_zeigt_geschaetzte_preise():
    title = build_charging_event_title(_plan("t1"), "Auto", 47, _priced_block("epex_predictor"))
    assert title == "🔋 Lade Auto (⇒ 47%): ~28.7-31.5ct, ~6.00 € #charging"


def test_ladetermin_titel_bestaetigte_preise_ohne_tilde():
    title = build_charging_event_title(_plan("t1"), "Auto", 47, _priced_block("tibber"))
    assert title == "🔋 Lade Auto (⇒ 47%): 28.7-31.5ct, ~6.00 € #charging"


def test_ladetermin_beschreibung_mit_stundenpreisen():
    from tibber_charge.gcal.charging_sync import build_charging_event_description
    desc = build_charging_event_description(_priced_block("epex_predictor"), _plan("t1"), 47)
    assert desc.endswith("22:00: ~28.7ct\n23:00: ~31.5ct")


def test_planer_liefert_stundenpreise_ab_blockbeginn():
    from tibber_charge.planning.linear import LinearStrategy
    from tibber_charge.gcal.charge_targets import ChargeTarget
    t = ChargeTarget(deadline=NOW + timedelta(hours=24), target_soc=100, car_id=None,
                     source_event_id="e1", source_event_summary="", calendar_id="cal")
    # 12.5 kWh bei 10 kW, 15-min-Slots → 1,25 h in den günstigen Stunden 5-8
    plan = LinearStrategy(buffer_factor=1.0).plan(t, 100 - 21, 60.0, 10.0, _prices(24), NOW)
    [b] = plan.blocks
    assert [round(p, 2) for _, p, _ in b.slot_prices] == [0.10] * len(b.slot_prices)
    assert b.slot_prices[0][0] == b.start


def test_mindestziel_modus_laedt_auf_auto_ziel():
    from tibber_charge.gcal.charge_targets import ChargeTarget
    t = ChargeTarget(deadline=NOW + timedelta(hours=4), target_soc=30, car_id=None,
                     source_event_id="e1", source_event_summary="30% #charge", calendar_id="cal")
    with patch("tibber_charge.main.load_charge_targets", return_value=[t]):
        plans, targets = _plan_charge_targets(_config(minimum=True), None, State(), _status(20), _prices(24), NOW)
    auto, minimum = plans
    assert auto.target_event_id == AUTO_PLAN_TARGET_ID and auto.target_soc == 100
    # mind. 10 % = 6 kWh vor h4, obwohl die günstigen Stunden erst ab h5 kommen.
    # Ein Stunden-Slot = 10 kWh, der Überschuss (2 kWh) wird am teuersten gekürzt.
    assert sum(b.expected_kwh for b in auto.blocks if b.end <= t.deadline) == pytest.approx(8.0)
    assert sum(b.expected_kwh for b in auto.blocks) == pytest.approx(48.0)
    assert minimum.target_event_id == "e1" and minimum.blocks == () and minimum.feasible
    assert "Mindestziel" in minimum.warnings[0]
    assert "e1" in targets


def test_mindestziel_modus_aus_setzt_auto_planung_aus():
    from tibber_charge.gcal.charge_targets import ChargeTarget
    t = ChargeTarget(deadline=NOW + timedelta(hours=4), target_soc=30, car_id=None,
                     source_event_id="e1", source_event_summary="30% #charge", calendar_id="cal")
    with patch("tibber_charge.main.load_charge_targets", return_value=[t]):
        plans, _ = _plan_charge_targets(_config(), None, State(), _status(20), _prices(24), NOW)
    assert [p.target_event_id for p in plans] == ["e1"]


def test_config_targets_as_minimum(tmp_path):
    import json
    from tibber_charge.config import load_config
    base = {"TIBBER_API_KEY": "k", "GOOGLE_CALENDAR_ID": "c"}
    (tmp_path / "config.json").write_text(json.dumps(base))
    assert load_config(str(tmp_path)).charging.targets_as_minimum is False
    (tmp_path / "config.json").write_text(json.dumps({**base, "CHARGING": {"targets_as_minimum": True}}))
    assert load_config(str(tmp_path)).charging.targets_as_minimum is True
