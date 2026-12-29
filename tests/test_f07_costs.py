"""Comprehensive F-07 Costs, Income & All-In TCO tests."""

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def _wire_temp_app(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f07.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    return fs, hub_app.app.test_client()


def test_f07_cost_validation_vehicle_preservation_and_delete(tmp_path, monkeypatch):
    _, client = _wire_temp_app(tmp_path, monkeypatch)

    # Validation rejects missing title, negative amount, bad event_time, bad remind_date, invalid category_id
    assert client.post("/api/costs", json={"title": "", "amount": 100}).status_code == 400
    assert client.post("/api/costs", json={"title": "Wash", "amount": -50}).status_code == 400
    assert client.post("/api/costs", json={"title": "Wash", "amount": 400, "event_time": "bad-dt"}).status_code == 400
    assert client.post("/api/costs", json={"title": "Wash", "amount": 400, "remind_date": "99-99-9999"}).status_code == 400
    assert client.post("/api/costs", json={"title": "Wash", "amount": 400, "category_id": 9999}).status_code == 400

    # Create on vehicle_id=2 with ISO remind_date -> remind_date normalized to YYYY-MM-DD
    r1 = client.post("/api/costs", json={
        "vehicle_id": 2, "title": "Ceramic Coat", "amount": 12000,
        "event_time": "2026-12-20 10:00:00", "remind_date": "2027-06-01T12:30:00Z",
    })
    assert r1.status_code == 201
    cid = r1.get_json()["cost"]["id"]
    assert r1.get_json()["cost"]["vehicle_id"] == 2
    assert r1.get_json()["cost"]["remind_date"] == "2027-06-01"

    r2 = client.patch(f"/api/costs/{cid}", json={
        "title": "Ceramic Coat Pro", "amount": 12500, "event_time": "2026-12-20 10:00:00",
    })
    assert r2.status_code == 200
    assert r2.get_json()["cost"]["vehicle_id"] == 2
    assert r2.get_json()["cost"]["amount"] == 12500.0

    # Soft delete -> 404 on repeat
    assert client.delete(f"/api/costs/{cid}").status_code == 200
    assert client.delete(f"/api/costs/{cid}").status_code == 404


def test_f07_cost_category_dedupe_and_color_sanitization(tmp_path, monkeypatch):
    _, client = _wire_temp_app(tmp_path, monkeypatch)

    # Unsafe CSS color sanitized to valid hex; duplicate name (case-insensitive) rejected
    r1 = client.post("/api/cost-categories", json={"name": "Detailing", "color": "javascript:alert(1)"})
    assert r1.status_code == 201
    assert r1.get_json()["category"]["color"] == "#8b5cf6"

    assert client.post("/api/cost-categories", json={"name": "detailing"}).status_code == 400
    assert client.post("/api/cost-categories", json={"name": "   "}).status_code == 400
