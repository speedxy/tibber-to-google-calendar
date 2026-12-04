"""Tests für die Messung am Wallbox-Zähler und die Ist-Kosten im #charging-Termin."""
from __future__ import annotations

import csv
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from tibber_charge import metering
from tibber_charge.gcal.charging_sync import (
    _retire_child,
    build_charged_event_title,
    finalize_charging_events,
    sync_charge_plans,
)
from tibber_charge.main import _measure_energy
from tibber_charge.planning.types import ChargeBlock, ChargePlan
from tibber_charge.prices.slots import slot_key
from tibber_charge.state import EnergyState, PlansCache, State


CET = timezone(timedelta(hours=1))
T0 = datetime(2026, 12, 4, 2, 0, tzinfo=CET)
Q = timedelta(minutes=15)


def _prices(*totals: float) -> dict[str, float]:
    return {slot_key(T0 + i * Q): t for i, t in enumerate(totals)}


def _read(energy: EnergyState, kwh: float, at: datetime, prices: dict, base_dir=None) -> float:
    return metering.record_reading(energy, kwh, at, prices, base_dir)


# ---- Zählerdifferenz ----

def test_erste_messung_merkt_nur_den_stand():
    energy = EnergyState()
    assert _read(energy, 6038.01, T0, {}) == 0.0
    assert energy.last_reading_kwh == 6038.01
    assert energy.slots == {}


def test_differenz_wird_zeitanteilig_auf_viertelstunden_verteilt(tmp_path):
    energy = EnergyState()
    prices = _prices(0.30, 0.40)
    _read(energy, 100.0, T0 + timedelta(seconds=5), prices)
    # Cron-Lauf 15 min später, wieder 5 s nach Slotbeginn: 5 s gehören zur zweiten Viertelstunde.
    assert abs(_read(energy, 102.7, T0 + Q + timedelta(seconds=5), prices, str(tmp_path)) - 2.7) < 1e-9
    first = energy.slots[slot_key(T0)]
    second = energy.slots[slot_key(T0 + Q)]
    assert abs(first["kwh"] - 2.7 * 895 / 900) < 1e-9
    assert abs(second["kwh"] - 2.7 * 5 / 900) < 1e-9
    assert abs(first["cost"] - first["kwh"] * 0.30) < 1e-9
    assert abs(second["cost"] - second["kwh"] * 0.40) < 1e-9

    with open(tmp_path / metering.LOG_FILENAME, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert [r["slot_start"] for r in rows] == [T0.isoformat(), (T0 + Q).isoformat()]
    assert rows[0]["eur_per_kwh"] == "0.3000"
    assert abs(sum(float(r["kwh"]) for r in rows) - 2.7) < 1e-3


def test_ohne_preis_wird_energie_als_unbepreist_gefuehrt():
    energy = EnergyState()
    _read(energy, 10.0, T0, {})
    _read(energy, 11.0, T0 + Q, {})
    slot = energy.slots[slot_key(T0)]
    assert slot["kwh"] == slot["unpriced_kwh"] == 1.0
    assert slot["cost"] == 0.0


def test_gesunkener_zaehler_startet_neu():
    energy = EnergyState()
    _read(energy, 500.0, T0, {})
    assert _read(energy, 3.0, T0 + Q, {}) == 0.0
    assert energy.last_reading_kwh == 3.0
    assert energy.slots == {}


def test_messluecke_wird_gleichmaessig_verteilt():
    energy = EnergyState()
    _read(energy, 0.0, T0, {})
    _read(energy, 4.0, T0 + 4 * Q, {})
    assert [round(energy.slots[slot_key(T0 + i * Q)]["kwh"], 6) for i in range(4)] == [1.0] * 4


def test_alte_viertelstunden_werden_verworfen():
    energy = EnergyState()
    _read(energy, 0.0, T0, {})
    _read(energy, 1.0, T0 + Q, {})
    _read(energy, 1.0, T0 + metering.KEEP_SLOTS + Q, {})
    assert energy.slots == {}


def test_zaehlerstand_parsen():
    assert metering.parse_meter("6038.01") == 6038.01
    assert metering.parse_meter("unavailable") is None
    assert metering.parse_meter(None) is None
    assert metering.parse_meter("-1") is None


# ---- geplante Werte je Termin ----

def test_verlaengerung_rechnet_bisher_geplanten_anteil_plus_rest():
    ledger: dict = {}
    metering.note_event(ledger, "e", "cal", T0, T0 + 4 * Q, 10.0, 3.0)
    metering.extend_event(ledger, "e", "cal", T0, T0 + 6 * Q, 6.0, 1.2, now=T0 + 2 * Q)
    entry = ledger["e"]
    assert entry["end"] == (T0 + 6 * Q).isoformat()
    assert entry["planned_kwh"] == 5.0 + 6.0
    assert abs(entry["planned_cost"] - (1.5 + 1.2)) < 1e-9


def test_kuerzen_und_loeschen():
    ledger: dict = {}
    metering.note_event(ledger, "e", "cal", T0, T0 + 4 * Q, 10.0, 3.0)
    metering.cut_event(ledger, "e", T0 + Q)
    assert ledger["e"]["end"] == (T0 + Q).isoformat()
    assert ledger["e"]["planned_kwh"] == 2.5
    metering.cut_event(ledger, "e", None)
    assert ledger == {}


def _block(start: datetime, end: datetime, kwh: float = 10.0, price: float = 0.3) -> ChargeBlock:
    return ChargeBlock(start=start, end=end, expected_kwh=kwh, expected_cost_eur=kwh * price,
                       price_eur_per_kwh=price, source="tibber", confidence=1.0)


def _plan(*blocks: ChargeBlock, hash_: str = "h1") -> ChargePlan:
    return ChargePlan(
        target_event_id="tgt", target_soc=80, deadline=T0 + timedelta(hours=6), current_soc=50,
        capacity_kwh=60.0, net_kw=10.0, kwh_needed=sum(b.expected_kwh for b in blocks),
        blocks=blocks, feasible=True, plan_hash=hash_,
    )


def test_sync_merkt_angelegte_termine_mit_schaetzung():
    ledger: dict = {}
    plan = _plan(_block(T0, T0 + 4 * Q))
    with patch("tibber_charge.gcal.charging_sync.list_events_matching", return_value=[]), \
         patch("tibber_charge.gcal.charging_sync.create_event", return_value="ev1"), \
         patch("tibber_charge.gcal.charging_sync.update_event_description"):
        sync_charge_plans("cal", None, PlansCache(), [plan], "Auto", T0 - Q, ledger=ledger)
    assert ledger["ev1"]["planned_kwh"] == 10.0
    assert abs(ledger["ev1"]["planned_cost"] - 3.0) < 1e-9
    assert ledger["ev1"]["calendar_id"] == "cal"


def test_retire_kuerzt_laufenden_und_vergisst_geloeschten_termin():
    ledger: dict = {}
    metering.note_event(ledger, "run", "cal", T0, T0 + 4 * Q, 10.0, 3.0)
    metering.note_event(ledger, "fut", "cal", T0 + 8 * Q, T0 + 12 * Q, 10.0, 3.0)
    now = T0 + Q + timedelta(seconds=10)
    with patch("tibber_charge.gcal.charging_sync.update_event", return_value=True), \
         patch("tibber_charge.gcal.charging_sync.delete_event_by_id", return_value=True):
        _retire_child("cal", None, {"id": "run", "start": T0.isoformat(), "end": (T0 + 4 * Q).isoformat()}, now, 15, ledger)
        _retire_child("cal", None, {"id": "fut", "start": (T0 + 8 * Q).isoformat(), "end": (T0 + 12 * Q).isoformat()}, now, 15, ledger)
    assert ledger["run"]["end"] == (T0 + Q).isoformat()
    assert "fut" not in ledger


# ---- Abschluss: Ist-Kosten in den Termin ----

def _energy_with_charge() -> EnergyState:
    energy = EnergyState()
    prices = _prices(0.30, 0.20)
    _read(energy, 100.0, T0, prices)
    _read(energy, 102.5, T0 + Q, prices)
    _read(energy, 105.0, T0 + 2 * Q, prices)
    return energy


def test_abschluss_schreibt_ist_kosten_in_titel_und_beschreibung():
    energy = _energy_with_charge()
    metering.note_event(energy.events, "ev1", "cal", T0, T0 + 2 * Q, 5.5, 1.40)
    with patch("tibber_charge.gcal.charging_sync.update_event", return_value=True) as ue:
        assert finalize_charging_events(None, energy, "Tesla", T0 + 2 * Q) == 1
        # Zweiter Lauf: schon abgeschlossen, kein weiterer Patch
        assert finalize_charging_events(None, energy, "Tesla", T0 + 3 * Q) == 0
    kwargs = ue.call_args.kwargs
    assert ue.call_args.args[:3] == ("cal", None, "ev1")
    assert kwargs["end_time"] is None
    assert kwargs["summary"] == "🔋 Tesla geladen: 5.0 kWh, 1.25 € (Ø 25.0ct) #charging"
    desc = kwargs["description"]
    assert "Tatsächlich: 5.00 kWh für 1.25 € (Ø 25.0 ct/kWh)" in desc
    assert "Geschätzt vorab: 5.5 kWh für ~1.40 €" in desc
    assert "02:00: 2.50 kWh × 30.0ct = 0.75 €" in desc
    assert "02:15: 2.50 kWh × 20.0ct = 0.50 €" in desc


def test_abschluss_wartet_bis_zaehler_das_terminende_abdeckt():
    energy = _energy_with_charge()
    metering.note_event(energy.events, "ev1", "cal", T0, T0 + 3 * Q, 7.5, 2.0)
    with patch("tibber_charge.gcal.charging_sync.update_event", return_value=True) as ue:
        assert finalize_charging_events(None, energy, "Tesla", T0 + 3 * Q) == 0
    ue.assert_not_called()


def test_verlaengerter_termin_wird_erneut_abgeschlossen():
    energy = _energy_with_charge()
    metering.note_event(energy.events, "ev1", "cal", T0, T0 + Q, 2.5, 0.75)
    with patch("tibber_charge.gcal.charging_sync.update_event", return_value=True) as ue:
        finalize_charging_events(None, energy, "Tesla", T0 + 2 * Q)
        metering.extend_event(energy.events, "ev1", "cal", T0, T0 + 2 * Q, 2.5, 0.5, T0 + Q)
        assert finalize_charging_events(None, energy, "Tesla", T0 + 2 * Q) == 1
    assert "5.0 kWh" in ue.call_args.kwargs["summary"]


def test_abschluss_ohne_ladung():
    assert build_charged_event_title("Tesla", 0.0, 0.0) == "🔋 Tesla: nicht geladen #charging"


def test_fehlgeschlagener_patch_wird_wiederholt():
    energy = _energy_with_charge()
    metering.note_event(energy.events, "ev1", "cal", T0, T0 + 2 * Q, 5.5, 1.40)
    with patch("tibber_charge.gcal.charging_sync.update_event", return_value=False):
        finalize_charging_events(None, energy, "Tesla", T0 + 2 * Q)
    assert energy.events["ev1"]["finalized_end"] is None


def test_alte_termine_fallen_aus_dem_state():
    energy = _energy_with_charge()
    metering.note_event(energy.events, "ev1", "cal", T0, T0 + 2 * Q, 5.5, 1.40)
    with patch("tibber_charge.gcal.charging_sync.update_event", return_value=False):
        finalize_charging_events(None, energy, "Tesla", T0 + metering.KEEP_EVENTS + 3 * Q)
    assert energy.events == {}


# ---- Einbindung in main ----

def _config(energy_entity_id="sensor.keba_p30_total_energy"):
    return SimpleNamespace(homeassistant=SimpleNamespace(
        enabled=True, api_token="tok", base_url="http://ha", timeout_seconds=5.0,
        energy_entity_id=energy_entity_id,
    ))


def test_measure_energy_liest_zaehler_und_bewertet_mit_tibber(tmp_path):
    state = State()
    tibber = [{"startsAt": (T0 + i * Q).isoformat(), "total": 0.3, "level": "NORMAL"} for i in range(4)]
    with patch("tibber_charge.main.HomeAssistantClient.get_state", side_effect=["100.0", "101.0"]), \
         patch("tibber_charge.main.now_local", side_effect=[T0 + timedelta(seconds=3), T0 + Q + timedelta(seconds=3)]):
        assert _measure_energy(_config(), state, tibber, str(tmp_path)) is True
        assert _measure_energy(_config(), state, tibber, str(tmp_path)) is True
    slot = state.energy.slots[slot_key(T0)]
    assert abs(slot["cost"] - slot["kwh"] * 0.3) < 1e-9
    assert os.path.exists(tmp_path / metering.LOG_FILENAME)


def test_measure_energy_ohne_konfiguration_aus():
    assert _measure_energy(_config(None), State(), [], "/nicht/da") is False


def test_measure_energy_lesefehler_behaelt_letzten_stand():
    state = State()
    state.energy.last_reading_kwh = 100.0
    with patch("tibber_charge.main.HomeAssistantClient.get_state", return_value="unavailable"):
        assert _measure_energy(_config(), state, [], "/nicht/da") is True
    assert state.energy.last_reading_kwh == 100.0
