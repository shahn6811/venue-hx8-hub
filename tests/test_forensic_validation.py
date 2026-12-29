"""Forensic validation regression tests for fuelio_store and vault_store."""

import pytest

from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def _make_stores(tmp_path):
    db_path = tmp_path / "telemetry.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    return ts, fs, vs


def test_coord_and_price_validation_blocks_bad_inputs(tmp_path):
    _, fs, vs = _make_stores(tmp_path)

    with pytest.raises(ValueError):
        fs.save_refuel_full({"odometer_km": 1000, "liters_actual": 20, "cost_inr": 2000, "lat": 95.0, "lon": 72.0})
    with pytest.raises(ValueError):
        fs.save_refuel_full({"odometer_km": 1000, "liters_actual": 20, "cost_inr": 2000, "lat": float("nan"), "lon": 72.0})
    with pytest.raises(ValueError):
        fs.save_fav_station({"name": "Bad Pump", "lat": 19.0, "lon": 200.0})
    with pytest.raises(ValueError):
        fs.save_fav_station({"name": "Neg Price", "last_price_l": -10})
    with pytest.raises(ValueError):
        fs.save_geofence({"name": "Bad GF", "lat": 120.0, "lon": 72.0})
    with pytest.raises(ValueError):
        vs.save_tyre_log({"event_type": "air_check", "fl_psi": -32})
    with pytest.raises(ValueError):
        vs.save_tyre_log({"event_type": "air_check", "fr_psi": float("inf")})


def test_year_in_review_empty_prices_are_none_not_zero(tmp_path):
    _, fs, _ = _make_stores(tmp_path)
    payload = fs.get_fuelio_payload()
    yir = payload["year_in_review"]
    assert yir["cheapest_price_l"] is None
    assert yir["priciest_price_l"] is None
    assert yir["avg_price_l"] is None


def test_repeat_intervals_clamped_non_negative(tmp_path):
    _, fs, _ = _make_stores(tmp_path)
    c = fs.save_cost({"title": "Service", "amount": 5000, "repeat_odo": -100, "repeat_months": -3})
    assert c["repeat_odo"] == 0
    assert c["repeat_months"] == 0
    r = fs.save_reminder({"title": "PUC", "due_date": "2027-06-01", "repeat_km": -50, "repeat_months": -6})
    assert r["repeat_km"] == 0
    assert r["repeat_months"] == 0
