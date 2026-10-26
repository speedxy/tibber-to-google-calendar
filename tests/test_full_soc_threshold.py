"""Tests für full_soc_threshold: gemeldete 99 % gelten als voll."""
from __future__ import annotations

from tibber_charge.config import ChargingConfig, Config
from tibber_charge.main import _apply_full_soc_threshold
from tibber_charge.vehicle.base import VehicleStatus


def _config(threshold: int = 99) -> Config:
    return Config(
        tibber_api_key="x", google_calendar_id="y",
        charging=ChargingConfig(full_soc_threshold=threshold),
    )


def _status(soc: int | None) -> VehicleStatus:
    return VehicleStatus(
        soc=soc, is_connected=True, is_charging=False,
        last_updated_at=None, vehicle_name="Model 3", source="tibber",
    )


def test_99_gilt_als_voll():
    assert _apply_full_soc_threshold(_config(), _status(99)).soc == 100


def test_unter_schwelle_unveraendert():
    status = _status(98)
    assert _apply_full_soc_threshold(_config(), status) is status


def test_schwelle_100_schaltet_ab():
    status = _status(99)
    assert _apply_full_soc_threshold(_config(100), status) is status


def test_ohne_soc_unveraendert():
    assert _apply_full_soc_threshold(_config(), None) is None
    status = _status(None)
    assert _apply_full_soc_threshold(_config(), status) is status
