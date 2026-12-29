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
            "liters_actual": 27.5,
            "cost_inr": 2750.0,
        },
    )
    assert r_patch.status_code == 200
    updated = r_patch.get_json()["refuel"]
    assert updated["vehicle_id"] == 2
    assert updated["fuel_before_pct"] == 25
    assert updated["fuel_after_pct"] == 85
    assert updated["added_pct"] == 60
