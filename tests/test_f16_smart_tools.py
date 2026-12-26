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

    # Trip split rejects non-numeric/negative inputs (400, not 500)
    assert client.post("/api/trips/split", json={"distance_km": -10}).status_code == 400
    assert client.post("/api/trips/split", json={"extra_tolls_inr": "abc"}).status_code == 400
    assert client.post("/api/trips/split", json={"distance_km": 200, "people": 4, "extra_tolls_inr": 400}).status_code == 200

    # Service brief HTML returns 200
    assert client.get("/api/reports/service-brief?format=html").status_code == 200
