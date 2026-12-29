"""Comprehensive F-13 Health, OBD-II Ingestion & Unified Reminders tests."""

import json

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def test_f13_obd_bounds_secret_strip_and_reminder_maintenance_validation(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f13.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    client = hub_app.app.test_client()

    # OBD-II rejects negative RPM, out-of-range voltage, bad timestamp
    assert client.post("/api/obd/push", json={"rpm": -50}).status_code == 400
    assert client.post("/api/obd/push", json={"voltage_v": 99}).status_code == 400
    assert client.post("/api/obd/push", json={"recorded_at": "bad-ts", "rpm": 800}).status_code == 400

    # Valid OBD-II push strips sensitive keys case-insensitively from raw_json
    r_obd = client.post("/api/obd/push", json={
        "rpm": 1450, "coolant_c": 88.5, "voltage_v": 14.1,
        "API_KEY": "secret123", "Authorization": "Bearer xyz", "Passcode": "9999",
    })
    assert r_obd.status_code == 201
    sample = client.get("/api/obd").get_json()["latest"]
    raw_txt = sample["raw_json"]
    assert "secret123" not in raw_txt
    assert "Bearer xyz" not in raw_txt
    assert "9999" not in raw_txt
    assert json.loads(raw_txt)["rpm"] == 1450

    # Maintenance rejects negative last_service_km
    assert client.patch("/api/maintenance", json={"item_name": "Engine Oil", "last_service_km": -10}).status_code == 400

    # Reminder rejects bad due_date and missing due trigger; valid create + delete works
    assert client.post("/api/reminders", json={"title": "Service", "due_date": "99-99-9999"}).status_code == 400
    assert client.post("/api/reminders", json={"title": "Triggerless"}).status_code == 400
    r_rem = client.post("/api/reminders", json={"title": "Oil Change", "category": "Service", "due_date": "2027-05-01"})
    assert r_rem.status_code == 201
    rid = r_rem.get_json()["reminder"]["id"]
    assert client.patch("/api/reminders/999999", json={"title": "Missing"}).status_code == 404
    # Explicitly clearing the sole due trigger fails 400
    assert client.patch(f"/api/reminders/{rid}", json={"title": "Oil Change", "due_date": None}).status_code == 400
    # Partial PATCH preserves omitted fields (completion toggle & note edit)
    r_done = client.patch(f"/api/reminders/{rid}", json={"completed": True})
    assert r_done.status_code == 200
    rem_done = r_done.get_json()["reminder"]
    assert rem_done["completed"] == 1
    assert rem_done["title"] == "Oil Change"
    assert rem_done["due_date"] == "2027-05-01"
    assert client.delete(f"/api/reminders/{rid}").status_code == 200
    assert client.delete(f"/api/reminders/{rid}").status_code == 404

    # Vehicle rejects explicit tank_capacity_l <= 0 and absurd year
    assert client.post("/api/vehicles", json={"name": "BadTank", "tank_capacity_l": 0}).status_code == 400
    assert client.post("/api/vehicles", json={"name": "BadYear", "year": 1200}).status_code == 400
    r_veh = client.post("/api/vehicles", json={
        "name": "SecondCar", "make": "Honda", "model": "City",
        "year": 2025, "plate": "MH02AB1234", "tank_capacity_l": 50,
    })
    assert r_veh.status_code == 201
    vid2 = r_veh.get_json()["vehicle"]["id"]

    # Partial PATCH on vehicle preserves omitted name, make, model, year, plate, tank_capacity_l
    r_vpatch = client.patch(f"/api/vehicles/{vid2}", json={"plate": "MH02XY9999"})
    assert r_vpatch.status_code == 200
    v2 = r_vpatch.get_json()["vehicle"]
    assert v2["plate"] == "MH02XY9999"
    assert v2["name"] == "SecondCar"
    assert v2["make"] == "Honda"
    assert v2["model"] == "City"
    assert v2["year"] == 2025
    assert v2["tank_capacity_l"] == 50.0

    # seed-defaults for secondary vehicle must NOT inherit primary Bluelink odometer
    ts.record_snapshot({
        "vehicle_time": "2026-12-26 12:00:00",
        "fetched_at": "2026-12-26 12:00:05",
        "odometer_km": 42000.0,
        "fuel_pct": 60,
        "range_km": 350,
        "source": "cached",
    })
    r_seed = client.post("/api/reminders/seed-defaults", json={"vehicle_id": vid2})
    assert r_seed.status_code == 200
    v2_rems = fs.get_fuelio_payload(vehicle_id=vid2)["reminders"]
    odo_rems = [r for r in v2_rems if r.get("due_odo_km") is not None]
    assert all(r["due_odo_km"] < 40000.0 for r in odo_rems)

    # Date-only reminders sort by remaining_days
    client.post("/api/reminders", json={"vehicle_id": vid2, "title": "Later Date", "due_date": "2028-06-01"})
    client.post("/api/reminders", json={"vehicle_id": vid2, "title": "Earlier Date", "due_date": "2027-06-01"})
    date_titles = [
        r["title"]
        for r in fs.get_fuelio_payload(vehicle_id=vid2)["reminders"]
        if r["title"] in ("Earlier Date", "Later Date")
    ]
    assert date_titles == ["Earlier Date", "Later Date"]
