"""Comprehensive F-12 Tyre Pressure, Tread & Rotation Tracker tests."""

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def test_f12_tyre_validation_vehicle_filter_and_delete(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f12.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    client = hub_app.app.test_client()

    # Bounds and enum guards
    assert client.post("/api/tyres", json={"event_type": "bogus"}).status_code == 400
    assert client.post("/api/tyres", json={"event_type": "air_check", "fl_psi": 33}).status_code == 201
    assert client.post("/api/tyres", json={"event_type": "balancing"}).status_code == 201
    assert client.post("/api/tyres", json={"event_type": "puncture"}).status_code == 201
    assert client.post("/api/tyres", json={"event_type": "inspection", "event_time": "nope"}).status_code == 400
    assert client.post("/api/tyres", json={"event_type": "inspection", "fl_psi": 120}).status_code == 400
    assert client.post("/api/tyres", json={"event_type": "inspection", "fl_tread_mm": 35}).status_code == 400

    # Zero PSI (flat tyre) & spare_psi persisted accurately, filtered by vehicle_id, soft-deleted cleanly
    r1 = client.post("/api/tyres", json={
        "vehicle_id": 2,
        "event_type": "inspection",
        "fl_psi": 0,
        "fr_psi": 33,
        "rl_psi": 32,
        "rr_psi": 32,
        "spare_psi": 35,
        "fl_tread_mm": 6.2,
    })
    assert r1.status_code == 201
    tid = r1.get_json()["tyre_log"]["id"]
    assert r1.get_json()["tyre_log"]["fl_psi"] == 0.0
    assert r1.get_json()["tyre_log"]["spare_psi"] == 35.0
    assert len(client.get("/api/tyres?vehicle_id=2").get_json()["tyre_logs"]) == 1
    assert len(client.get("/api/tyres?vehicle_id=1").get_json()["tyre_logs"]) == 3
    assert client.delete(f"/api/tyres/{tid}").status_code == 200
    assert client.delete(f"/api/tyres/{tid}").status_code == 404


def test_f12_tyre_backdated_event_time_and_vehicle_isolation(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f12b.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    client = hub_app.app.test_client()

    r_back = client.post("/api/tyres", json={
        "vehicle_id": 2,
        "event_type": "rotation",
        "event_time": "2026-11-12 09:45",
        "odometer_km": None,
        "fl_psi": 32.5,
        "fr_tread_mm": 5.4,
        "notes": "Rotated front-to-rear",
    })
    assert r_back.status_code == 201
    row = r_back.get_json()["tyre_log"]
    assert row["vehicle_id"] == 2
    assert row["event_time"] == "2026-11-12 09:45:00"
    assert row["odometer_km"] is None
    assert row["fr_tread_mm"] == 5.4
    assert client.get("/api/tyres?vehicle_id=1").get_json()["tyre_logs"] == []
