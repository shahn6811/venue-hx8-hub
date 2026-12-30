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
    with fs._connect() as conn:
        conn.execute("INSERT INTO vehicles(id,name) VALUES(2,'Second')")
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


def test_f07_partial_patch_preserves_omitted_fields(tmp_path, monkeypatch):
    _, client = _wire_temp_app(tmp_path, monkeypatch)

    cat_resp = client.post("/api/cost-categories", json={"name": "Parking Permit", "color": "#0ea5e9"})
    assert cat_resp.status_code == 201
    cat_id = cat_resp.get_json()["category"]["id"]

    created = client.post("/api/costs", json={
        "vehicle_id": 2,
        "title": "Annual Policy",
        "amount": 18500.5,
        "event_time": "2026-11-15 09:30:00",
        "odometer_km": 14250.5,
        "category_id": cat_id,
        "is_income": True,
        "notes": "Original note",
        "repeat_odo": 10000,
        "repeat_months": 12,
        "remind_odo": 24000.0,
        "remind_date": "2027-11-10",
    })
    assert created.status_code == 201
    cid = created.get_json()["cost"]["id"]

    patched = client.patch(f"/api/costs/{cid}", json={"notes": "Updated"})
    assert patched.status_code == 200
    cost = patched.get_json()["cost"]
    assert cost["notes"] == "Updated"
    assert cost["vehicle_id"] == 2
    assert cost["title"] == "Annual Policy"
    assert cost["amount"] == 18500.5
    assert cost["event_time"] == "2026-11-15 09:30:00"
    assert cost["odometer_km"] == 14250.5
    assert cost["category_id"] == cat_id
    assert cost["is_income"] == 1
    assert cost["repeat_odo"] == 10000
    assert cost["repeat_months"] == 12
    assert cost["remind_odo"] == 24000.0
    assert cost["remind_date"] == "2027-11-10"


def test_f07_tco_without_full_fuel_cycle_and_csv_vehicle_filter(tmp_path, monkeypatch):
    import csv, io

    fs, client = _wire_temp_app(tmp_path, monkeypatch)

    # Seed two partial refuels spanning 500 km (no full-tank cycle) + non-fuel cost on vehicle 1
    r1 = client.post("/api/refuels", json={
        "vehicle_id": 1, "event_time": "2026-10-01 10:00:00",
        "odometer_km": 1000.0, "liters_actual": 20.0, "price_per_l": 100.0, "cost_inr": 2000.0, "full_tank": 0,
    })
    r2 = client.post("/api/refuels", json={
        "vehicle_id": 1, "event_time": "2026-10-15 10:00:00",
        "odometer_km": 1500.0, "liters_actual": 20.0, "price_per_l": 100.0, "cost_inr": 2000.0, "full_tank": 0,
    })
    assert r1.status_code == 201 and r2.status_code == 201

    c1 = client.post("/api/costs", json={
        "vehicle_id": 1, "title": "Toll V1", "amount": 500,
        "event_time": "2026-10-10 12:00:00", "odometer_km": 1200.0,
    })
    c2 = client.post("/api/costs", json={
        "vehicle_id": 2, "title": "Service V2", "amount": 3200,
        "event_time": "2026-10-12 12:00:00", "repeat_odo": 10000, "repeat_months": 12,
    })
    assert c1.status_code == 201 and c2.status_code == 201

    stats = fs.get_fuelio_payload(vehicle_id=1)["stats"]
    assert stats["odo_span_km"] == 500.0
    assert stats["tco_per_km"] is not None
    # Baseline initial fill (2000) excluded: (2000 fuel + 500 non-fuel) / 500 km = 5.0 INR/km
    assert stats["tco_per_km"] == 5.0

    # Fallback path: 1 partial refuel + latest_odo_km + non-fuel cost (no full cycle, no 2-refuel span)
    v2_r1 = client.post("/api/refuels", json={
        "vehicle_id": 2, "event_time": "2026-10-01 10:00:00",
        "odometer_km": 4000.0, "liters_actual": 20.0, "price_per_l": 100.0, "cost_inr": 2000.0, "full_tank": 0,
    })
    assert v2_r1.status_code == 201
    v2_stats = fs.get_fuelio_payload(vehicle_id=2, latest_odo_km=5000.0)["stats"]
    assert v2_stats["odo_span_km"] == 1000.0
    assert v2_stats["tco_per_km"] == 5.2  # (2000 fuel + 3200 non-fuel) / 1000 km = 5.2 INR/km

    # CSV filtered strictly to vehicle_id=2 includes repeat_odo, repeat_months, and vehicle_id
    resp = client.get("/api/export/csv/costs?vehicle_id=2")
    assert resp.status_code == 200
    rows = list(csv.DictReader(io.StringIO(resp.get_data(as_text=True))))
    assert len(rows) == 1
    assert rows[0]["vehicle_id"] == "2"
    assert rows[0]["title"] == "Service V2"
    assert rows[0]["repeat_odo"] == "10000"
    assert rows[0]["repeat_months"] == "12"
