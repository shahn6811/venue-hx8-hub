"""Comprehensive F-04 Home Dashboard & Bento Telemetry tests."""

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def _wire_temp_app(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f04.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    return ts, hub_app.app.test_client()


def test_f04_dashboard_empty_db_and_invalid_query_args(tmp_path, monkeypatch):
    _, client = _wire_temp_app(tmp_path, monkeypatch)

    # Empty DB returns safe nulls and zero alerts
    r = client.get("/api/dashboard")
    assert r.status_code == 200
    j = r.get_json()
    assert j["latest"] is None
    assert j["analytics"]["alerts"] == []
    assert j["analytics"]["fuel_remaining_l_est"] is None
    assert j["fuelio"]["period_trip_summary"]["count"] == 0

    # Non-ASCII Unicode digits must not crash int() with HTTP 500
    r_uni = client.get("/api/dashboard?limit=٢٣&vehicle_id=٣&period=not_real")
    assert r_uni.status_code == 200
    assert r_uni.get_json()["fuelio"]["active_period"] == "not_real"


def test_f04_alerts_null_doors_and_low_fuel_without_dte(tmp_path, monkeypatch):
    ts, client = _wire_temp_app(tmp_path, monkeypatch)
    # Unknown doors_ok=None must NOT fire a false Door Open danger alert;
    # low_fuel_warning with None pct/range must NOT emit "None%" or "None km".
    ts.record_snapshot({
        "vehicle_time": "2026-12-26 20:00:00",
        "fetched_at": "2026-12-26 20:00:00",
        "source": "cached",
        "odometer_km": 1000.0,
        "fuel_pct": None,
        "range_km": None,
        "low_fuel_warning": True,
        "battery_12v_pct": 85,
        "sleep_mode": 1,
        "doors_ok": None,
        "all_locked": True,
    })
    alerts = client.get("/api/dashboard").get_json()["analytics"]["alerts"]
    titles = [a["title"] for a in alerts]
    assert "Door Open" not in titles
    lf = next(a for a in alerts if a["title"] == "Low Fuel")
    assert "None" not in lf["detail"]
    assert "Low fuel warning triggered" in lf["detail"]

    # Explicit doors_ok=False MUST fire Door Open danger alert
    ts.record_snapshot({
        "vehicle_time": "2026-12-26 20:10:00",
        "fetched_at": "2026-12-26 20:10:00",
        "source": "cached",
        "odometer_km": 1001.0,
        "fuel_pct": 12,
        "range_km": 95,
        "battery_12v_pct": 85,
        "sleep_mode": 1,
        "doors_ok": False,
        "all_locked": False,
    })
    alerts2 = client.get("/api/dashboard").get_json()["analytics"]["alerts"]
    titles2 = [a["title"] for a in alerts2]
    assert "Door Open" in titles2
    assert "Parked Unlocked" in titles2


def test_f04_low_fuel_uses_smoothed_pct_and_ignores_single_slosh_dip(tmp_path, monkeypatch):
    ts, client = _wire_temp_app(tmp_path, monkeypatch)
    for t, pct in [
        ("2026-12-26 10:00:00", 18),
        ("2026-12-26 10:05:00", 18),
        ("2026-12-26 10:10:00", 14),  # raw dip to 14%, smoothed median stays 18%
    ]:
        ts.record_snapshot({
            "vehicle_time": t,
            "fetched_at": t,
            "source": "cached",
            "odometer_km": 1000.0,
            "fuel_pct": pct,
            "range_km": 120,
            "battery_12v_pct": 85,
            "sleep_mode": 0,
            "doors_ok": True,
            "all_locked": True,
        })
    j = client.get("/api/dashboard").get_json()
    assert j["latest"]["fuel_pct"] == 14
    assert j["latest"]["fuel_pct_smoothed"] == 18
    assert "Low Fuel" not in [a["title"] for a in j["analytics"]["alerts"]]


def test_f04_non_primary_vehicle_does_not_mix_bluelink_dte(tmp_path, monkeypatch):
    ts, client = _wire_temp_app(tmp_path, monkeypatch)
    ts.record_snapshot({
        "vehicle_time": "2026-12-26 12:00:00",
        "fetched_at": "2026-12-26 12:00:00",
        "source": "cached",
        "odometer_km": 5000.0,
        "fuel_pct": 60,
        "range_km": 350,
        "battery_12v_pct": 88,
        "sleep_mode": 1,
        "doors_ok": True,
        "all_locked": True,
    })
    v2 = client.post("/api/vehicles", json={"name": "Second Car", "model": "Hatch", "tank_capacity_l": 35.0})
    assert v2.status_code == 201
    v2_id = v2.get_json()["vehicle"]["id"]
    client.post("/api/refuels", json={
        "vehicle_id": v2_id, "event_time": "2026-12-01 09:00:00",
        "odometer_km": 100.0, "liters_actual": 20.0, "price_per_l": 100.0, "is_full_tank": True,
    })
    client.post("/api/refuels", json={
        "vehicle_id": v2_id, "event_time": "2026-12-10 09:00:00",
        "odometer_km": 300.0, "liters_actual": 10.0, "price_per_l": 100.0, "is_full_tank": True,
    })
    sm = client.get(f"/api/dashboard?vehicle_id={v2_id}").get_json()["smart"]
    assert sm["is_bluelink_vehicle"] is False
    assert sm["range_comparison"]["real_world_dte_km"] is None
    assert sm["range_comparison"]["remaining_liters_est"] is None
    assert sm["tracked_coverage_pct"] is None


def test_f04_recent_points_appends_newer_snapshot_fix(tmp_path, monkeypatch):
    ts, client = _wire_temp_app(tmp_path, monkeypatch)
    with ts._connect() as conn:
        conn.execute(
            "INSERT INTO location_points (location_time, lat, lon, point_source)"
            " VALUES ('2026-12-26 10:00:00', 19.07, 72.87, 'vehicle')"
        )
        conn.execute(
            "INSERT INTO telemetry_snapshots (vehicle_time, fetched_at, source, odometer_km, lat, lon, location_time)"
            " VALUES ('2026-12-26 11:00:00', '2026-12-26 11:00:00', 'cached', 1000.0, 19.12, 72.92, '2026-12-26 11:00:00')"
        )
    j = client.get("/api/dashboard").get_json()
    assert j["latest"]["location_time"] == "2026-12-26 11:00:00"
    assert j["recent_points"][-1]["location_time"] == "2026-12-26 11:00:00"
    assert j["recent_points"][-1]["lat"] == 19.12
