"""Comprehensive F-06 Fuel Log, Quick Pump & Auto-Refuel Drafts tests."""

import io

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def _wire_temp_app(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f06.db"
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
    return ts, fs, hub_app.app.test_client()


def test_f06_invalid_receipt_does_not_create_orphan_refuel(tmp_path, monkeypatch):
    _, fs, client = _wire_temp_app(tmp_path, monkeypatch)

    # Disguised non-image bytes with .jpg extension must fail BEFORE inserting a fill-up row
    resp = client.post(
        "/api/refuels",
        data={
            "odometer_km": "1234",
            "liters_actual": "20",
            "cost_inr": "2000",
            "event_time": "2026-12-26 10:00:00",
            "file": (io.BytesIO(b"MZfake-exe-payload"), "receipt.jpg"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert len(fs.get_fuelio_payload()["refuels"]) == 0


def test_f06_edit_preserves_auto_pct_and_vehicle_id_and_validates_fields(tmp_path, monkeypatch):
    _, fs, client = _wire_temp_app(tmp_path, monkeypatch)

    # Blank fill-up & invalid event_time / fuel % bounds rejected
    assert client.post("/api/refuels", json={"odometer_km": 1000}).status_code == 400
    assert client.post("/api/refuels", json={"odometer_km": 1000, "cost_inr": 1000, "event_time": "not-a-date"}).status_code == 400
    assert client.post("/api/refuels", json={"odometer_km": 1000, "cost_inr": 1000, "full_tank": 9}).status_code == 400
    assert client.post("/api/refuels", json={"odometer_km": 1000, "cost_inr": 1000, "fuel_before_pct": -5}).status_code == 400
    assert client.post("/api/refuels", json={"odometer_km": 1000, "cost_inr": 1000, "fuel_after_pct": 120}).status_code == 400

    # Zero-cost fill-up must not synthesize price_per_l=0.0
    free_fill = fs.save_refuel_full({
        "odometer_km": 1500,
        "event_time": "2026-12-26 10:30:00",
        "liters_actual": 10.0,
        "cost_inr": 0.0,
    })
    assert free_fill["price_per_l"] is None

    # Non-ASCII Unicode target_id rejected cleanly on /api/attachments
    r_att = client.post(
        "/api/attachments",
        data={"target_type": "refuel", "target_id": "٣", "file": (io.BytesIO(b"\xff\xd8\xff\xe0"), "r.jpg")},
        content_type="multipart/form-data",
    )
    assert r_att.status_code == 400

    # Create fill-up with vehicle_id=2 and pre/post fuel %
    created = fs.save_refuel_full({
        "vehicle_id": 2,
        "odometer_km": 2000,
        "event_time": "2026-12-26 11:00:00",
        "fuel_before_pct": 25,
        "fuel_after_pct": 85,
        "liters_actual": 27.0,
        "cost_inr": 2700.0,
    })
    assert created["added_pct"] == 60
    assert created["vehicle_id"] == 2

    # PATCH omitting vehicle_id / fuel_before_pct / fuel_after_pct must preserve all three
    r_patch = client.patch(
        f"/api/refuels/{created['id']}",
        json={
            "odometer_km": 2000,
            "event_time": "2026-12-26 11:00:00",
            "edit_revision": created["edit_revision"], "liters_actual": 27.5,
            "cost_inr": 2750.0,
        },
    )
    assert r_patch.status_code == 200
    updated = r_patch.get_json()["refuel"]
    assert updated["vehicle_id"] == 2
    assert updated["fuel_before_pct"] == 25
    assert updated["fuel_after_pct"] == 85
    assert updated["added_pct"] == 60


def test_f06_partial_patch_preserves_omitted_fields_and_discount_guard(tmp_path, monkeypatch):
    _, fs, client = _wire_temp_app(tmp_path, monkeypatch)

    # Discount without cost_inr must be rejected
    assert client.post("/api/refuels", json={
        "odometer_km": 1000, "liters_actual": 10, "discount": 50,
    }).status_code == 400

    r = client.post("/api/refuels", json={
        "event_time": "2026-12-20 09:00:00",
        "odometer_km": 3200.5,
        "liters_actual": 25.0,
        "cost_inr": 2550.0,
        "discount": 50.0,
        "full_tank": 0,
        "fuel_type": "95 E20",
        "station": "Shell Highway",
        "city": "Pune",
        "lat": 18.52,
        "lon": 73.85,
        "weather_temp_c": 27.5,
        "weather_desc": "Clear sky",
        "notes": "Initial",
    })
    assert r.status_code == 201
    rid = r.get_json()["refuel"]["id"]

    # Partial PATCH updating notes only must keep every other field intact
    rp = client.patch(f"/api/refuels/{rid}", json={"notes": "Updated note", "edit_revision": 0})
    assert rp.status_code == 200
    up = rp.get_json()["refuel"]
    assert up["notes"] == "Updated note"
    assert up["odometer_km"] == 3200.5
    assert up["liters_actual"] == 25.0
    assert up["cost_inr"] == 2550.0
    assert up["discount"] == 50.0
    assert up["full_tank"] == 0
    assert up["fuel_type"] == "95 E20"
    assert up["station"] == "Shell Highway"
    assert up["city"] == "Pune"
    assert up["lat"] == 18.52
    assert up["lon"] == 73.85
    assert up["weather_temp_c"] == 27.5
    assert up["weather_desc"] == "Clear sky"

    # Partial fill without liters must be flagged incomplete, not partial
    rows = fs.compute_cycles([{
        "id": 99, "vehicle_id": 1, "event_time": "2026-12-21 09:00:00",
        "odometer_km": 3400.0, "liters_actual": None, "cost_inr": 1000.0,
        "full_tank": 0, "missed_prev": 0,
    }], {})
    assert rows[0]["status_badge"] == "incomplete"


def test_f06_csv_export_filters_vehicle_and_includes_full_columns(tmp_path, monkeypatch):
    _, fs, client = _wire_temp_app(tmp_path, monkeypatch)
    fs.save_refuel_full({
        "vehicle_id": 1, "event_time": "2026-12-20 08:00:00",
        "odometer_km": 1000, "liters_actual": 20, "cost_inr": 2000, "station": "Car1 Pump",
    })
    fs.save_refuel_full({
        "vehicle_id": 2, "event_time": "2026-12-21 08:00:00",
        "odometer_km": 500, "liters_actual": 15, "cost_inr": 1500, "discount": 30,
        "full_tank": 0, "fuel_type": "Petrol 95", "station": "Car2 Pump", "city": "Mumbai",
        "lat": 19.07, "lon": 72.87, "weather_temp_c": 29.0,
    })
    resp = client.get("/api/export/csv/refuels?vehicle_id=2")
    assert resp.status_code == 200
    txt = resp.data.decode("utf-8")
    header = txt.splitlines()[0]
    for col in ("vehicle_id", "discount", "full_tank", "missed_prev", "fuel_type", "city", "lat", "lon", "weather_temp_c"):
        assert col in header
    assert "Car2 Pump" in txt
    assert "Car1 Pump" not in txt


def test_f06_receipt_parser_word_boundaries_and_int_rate():
    from smart_features import parse_receipt_text

    r1 = parse_receipt_text("Paid Rs 1095 at Bill #191 fuel stop")
    assert r1["parsed"]["fuel_type"] is None

    r2 = parse_receipt_text("Paid Rs 2040, 20 L @ 102/L")
    assert r2["parsed"]["price_per_l"] == 102.0
    assert r2["parsed"]["liters_actual"] == 20.0

    r3 = parse_receipt_text("Paid Rs 2550 XP95 25 L")
    assert r3["parsed"]["fuel_type"] == "95 E20"
