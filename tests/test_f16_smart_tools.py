"""Comprehensive F-16 Smart Tools validation tests."""

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def test_f16_valet_strict_bool_planner_split_and_parking_validation(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f16.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    client = hub_app.app.test_client()

    # Valet rejects string "false" and bad numeric caps
    assert client.post("/api/valet", json={"enabled": "false"}).status_code == 400
    assert client.post("/api/valet", json={"enabled": True, "max_speed_kmh": "fast"}).status_code == 400
    assert client.post("/api/valet", json={"enabled": True, "max_speed_kmh": 50}).status_code == 200
    assert client.post("/api/valet", json={"enabled": False}).status_code == 200

    # Parking rejects invalid ISO timer_ends_at
    assert client.post("/api/parking-note", json={"pillar": "B2", "timer_ends_at": "not-iso"}).status_code == 400
    assert client.post("/api/parking-note", json={"pillar": "B2-14", "timer_min": 120}).status_code == 200

    # Trip planner rejects bad buffer_pct / distance / dest coords (400, not 500)
    assert client.post("/api/trip-planner", json={"distance_km": 100, "buffer_pct": "bad"}).status_code == 400
    assert client.post("/api/trip-planner", json={"distance_km": 100, "dest_lat": 120, "dest_lon": 72}).status_code == 400
    assert client.post("/api/trip-planner", json={"distance_km": 120, "round_trip": True}).status_code == 200

    # Trip split rejects non-numeric/negative inputs and inverted dates (400, not 500)
    assert client.post("/api/trips/split", json={"distance_km": -10}).status_code == 400
    assert client.post("/api/trips/split", json={"extra_tolls_inr": "abc"}).status_code == 400
    assert client.post("/api/trips/split", json={"start_date": "2026-12-20", "end_date": "2026-12-10"}).status_code == 400
    assert client.post("/api/trips/split", json={"distance_km": 200, "people": 4, "extra_tolls_inr": 400}).status_code == 200

    # Secondary vehicle isolation across trip-planner and trips/split
    v2 = client.post("/api/vehicles", json={"name": "SecondCar", "year": 2025, "tank_capacity_l": 60})
    assert v2.status_code == 201
    vid2 = v2.get_json()["vehicle"]["id"]
    assert client.post("/api/refuels", json={
        "vehicle_id": vid2, "event_time": "2026-12-01 10:00:00",
        "odometer_km": 1000.0, "liters_actual": 20.0, "price_per_l": 100.0, "cost_inr": 2000.0, "full_tank": 1,
    }).status_code == 201
    assert client.post("/api/refuels", json={
        "vehicle_id": vid2, "event_time": "2026-12-10 10:00:00",
        "odometer_km": 1400.0, "liters_actual": 20.0, "price_per_l": 100.0, "cost_inr": 2000.0, "full_tank": 1,
    }).status_code == 201
    ts.record_snapshot({
        "vehicle_time": "2026-12-26 12:00:00",
        "fetched_at": "2026-12-26 12:00:05",
        "odometer_km": 42000.0,
        "fuel_pct": 80,
        "range_km": 400,
        "source": "cached",
    })
    r_plan = client.post("/api/trip-planner", json={"vehicle_id": vid2, "distance_km": 100})
    assert r_plan.status_code == 200
    assert r_plan.get_json()["plan"]["avg_kml_used"] == 20.0  # 400 km / 20 L from V2
    assert r_plan.get_json()["plan"]["arrival_fuel_l"] == 25.0  # 50% of V2 60L tank (30L) - 5L (no V1 80% leak)

    # Route planner returns 403 when external_location is disabled
    assert client.post("/api/route-planner", json={"destination": "Pune"}).status_code == 403

    # Service brief HTML returns 200
    assert client.get("/api/reports/service-brief?format=html").status_code == 200
