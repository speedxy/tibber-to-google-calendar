"""Tests für das Viertelstunden-Raster (Tibber rechnet in Viertelstunden ab)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from tibber_charge.gcal.charge_targets import ChargeTarget
from tibber_charge.planning.linear import LinearStrategy
from tibber_charge.prices.forecast.calibration import match_observations, record_predictions
from tibber_charge.prices.slots import durations, expand_to_slots, slot_key, tibber_slot_prices
from tibber_charge.prices.types import UnifiedPrice
from tibber_charge.state import State, TibberCache
from tibber_charge.tibber import cache as tibber_cache
from tibber_charge.tibber.client import _PRICE_QUERY
from tibber_charge.tibber.grouping import group_price_periods


CET = timezone(timedelta(hours=1))
NOW = datetime(2026, 12, 4, 14, 0, tzinfo=CET)
Q = timedelta(minutes=15)
H = timedelta(hours=1)


def _up(ts: datetime, total: float, source: str = "tibber") -> UnifiedPrice:
    return UnifiedPrice(startsAt=ts.isoformat(), total=total, level="NORMAL",
                        source=source, confidence=1.0 if source == "tibber" else 0.5, raw_total=total)


def _tibber(ts: datetime, total: float, level: str = "NORMAL") -> dict:
    return {"startsAt": ts.isoformat(timespec="milliseconds"), "total": total, "level": level}


# ---- Abruf ----

def test_tibber_abfrage_fordert_viertelstunden_an():
    assert "priceInfo(resolution: QUARTER_HOURLY)" in _PRICE_QUERY


def test_alter_stunden_cache_wird_sofort_neu_geholt():
    state = State(tibber=TibberCache(
        today_date=NOW.date().isoformat(), tomorrow_date=(NOW.date() + timedelta(days=1)).isoformat(),
    ))
    assert tibber_cache.should_fetch(state, NOW) == (True, "auflösung_veraltet")
    state.tibber.resolution = "QUARTER_HOURLY"
    assert tibber_cache.should_fetch(state, NOW)[0] is False


def test_neuabruf_nach_umstellung_respektiert_backoff():
    state = State(tibber=TibberCache(
        today_date=NOW.date().isoformat(), next_retry_after=(NOW + Q).isoformat(),
    ))
    assert tibber_cache.should_fetch(state, NOW.replace(hour=10))[0] is False


def test_speichern_merkt_aufloesung():
    state = State()
    tibber_cache._store_prices(state.tibber, [_tibber(NOW + i * Q, 0.3) for i in range(4)], NOW)
    assert state.tibber.resolution == "QUARTER_HOURLY"


# ---- Raster-Helfer ----

def test_durations_mit_gemischtem_raster_und_luecke():
    starts = [NOW, NOW + Q, NOW + 2 * Q, NOW + H, NOW + 5 * H]
    assert durations(starts) == [Q, Q, 2 * Q, H, H]


def test_expand_zerlegt_nur_stundenwerte():
    prices = [_up(NOW + i * Q, 0.30 + i / 100) for i in range(4)] + [_up(NOW + H, 0.5, "open_meteo")]
    result = expand_to_slots(prices)
    assert [datetime.fromisoformat(p.startsAt) for p in result] == [NOW + i * Q for i in range(8)]
    assert [p.source for p in result[4:]] == ["open_meteo"] * 4


def test_slot_key_ignoriert_schreibweise_und_sekunden():
    assert slot_key("2026-12-04T14:15:00.000+01:00") == slot_key("2026-12-04T13:15:00+00:00")
    assert slot_key(NOW + timedelta(minutes=29, seconds=59)) == slot_key(NOW + Q)
    assert slot_key("kaputt") is None


def test_tibber_slot_prices_teilt_alten_stundenwert_auf():
    prices = tibber_slot_prices([_tibber(NOW - H, 0.40)] + [_tibber(NOW + i * Q, 0.30) for i in range(4)])
    assert prices[slot_key(NOW - Q)] == 0.40
    assert prices[slot_key(NOW + 3 * Q)] == 0.30
    assert len(prices) == 8


# ---- Kalender-Gruppierung ----

def test_gruppierung_endet_nach_der_letzten_viertelstunde():
    prices = [_tibber(NOW + i * Q, 0.20, "CHEAP") for i in range(3)]
    periods = group_price_periods(prices)
    assert periods["CHEAP"] == [(NOW, NOW + 3 * Q)]


def test_gruppierung_trennt_viertelstunden_mit_anderem_level():
    prices = [
        _tibber(NOW, 0.20, "CHEAP"), _tibber(NOW + Q, 0.20, "CHEAP"),
        _tibber(NOW + 2 * Q, 0.30, "NORMAL"), _tibber(NOW + 3 * Q, 0.10, "VERY_CHEAP"),
    ]
    periods = group_price_periods(prices)
    assert periods["CHEAP"] == [(NOW, NOW + 2 * Q)]
    assert periods["VERY_CHEAP"] == [(NOW + 3 * Q, NOW + H)]


# ---- Planer ----

def _target(deadline: datetime, soc: int = 60) -> ChargeTarget:
    return ChargeTarget(deadline=deadline, target_soc=soc, car_id=None,
                        source_event_id="evt", source_event_summary="60% #charge")


def test_planer_waehlt_guenstigste_viertelstunden():
    """Die günstigste Viertelstunde einer Stunde wird einzeln gewählt."""
    totals = [0.40, 0.20, 0.40, 0.40, 0.40, 0.40, 0.40, 0.40]
    prices = [_up(NOW + i * Q, t) for i, t in enumerate(totals)]
    # 2,5 kWh = genau eine Viertelstunde bei 10 kW
    plan = LinearStrategy(buffer_factor=1.0).plan(
        _target(NOW + 2 * H, soc=55), 50, 50.0, 10.0, prices, NOW,
    )
    assert [(b.start, b.end) for b in plan.blocks] == [(NOW + Q, NOW + 2 * Q)]
    assert plan.blocks[0].slot_prices == ((NOW + Q, 0.20, "tibber"),)


def test_planer_zerlegt_stundenprognose_hinter_tibber_viertelstunden():
    """Gemischte Liste: Früher bestimmten die ersten zwei Preise das Raster für alle,
    dann bekäme jede Prognose-Stunde nur eine Viertelstunde."""
    prices = [_up(NOW + i * Q, 0.40) for i in range(4)] + [_up(NOW + H, 0.10, "epex_predictor")]
    plan = LinearStrategy(buffer_factor=1.0).plan(
        _target(NOW + 2 * H, soc=70), 50, 50.0, 10.0, prices, NOW,  # 10 kWh = 4 Viertelstunden
    )
    assert [(b.start, b.end) for b in plan.blocks] == [(NOW + H, NOW + 2 * H)]
    assert len(plan.blocks[0].slot_prices) == 4


def test_block_roundtrip_liest_alte_stundenpreise():
    from tibber_charge.planning.types import ChargeBlock
    data = {
        "start": NOW.isoformat(), "end": (NOW + H).isoformat(), "expected_kwh": 10.0,
        "expected_cost_eur": 3.0, "price_eur_per_kwh": 0.3, "source": "tibber", "confidence": 1.0,
        "hourly_prices": [{"start": NOW.isoformat(), "total": 0.3, "source": "tibber"}],
    }
    block = ChargeBlock.from_dict(data)
    assert block.slot_prices == ((NOW, 0.3, "tibber"),)
    assert ChargeBlock.from_dict(block.to_dict()) == block


# ---- Kalibrierung (bleibt stündlich) ----

def test_kalibrierung_mittelt_viertelstunden_je_stunde():
    state = State()
    forecasts = [_up(NOW + 2 * H + i * Q, 0.10 + i / 100, "epex_predictor") for i in range(8)]
    # Prognose beginnt mitten in der Stunde: diese Stunde fällt weg.
    forecasts = [_up(NOW + H + 2 * Q, 0.5, "epex_predictor")] + forecasts
    assert record_predictions(state, forecasts, NOW) == 2
    samples = state.forecast.calibration_samples
    assert abs(samples[0]["forecast_total"] - 0.115) < 1e-9

    state.tibber.today_prices = [
        _tibber(NOW + 2 * H + i * Q, t, level)
        for i, (t, level) in enumerate([(0.30, "CHEAP"), (0.32, "CHEAP"), (0.34, "NORMAL"), (0.36, "CHEAP")])
    ]
    assert match_observations(state, NOW) == 1
    assert abs(samples[0]["actual_total"] - 0.33) < 1e-9
    assert samples[0]["actual_tibber_level"] == "CHEAP"
