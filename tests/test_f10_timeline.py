"""Comprehensive F-10 Car Life Timeline tests."""

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def test_f10_timeline_null_guards_unicode_vehicle_and_fallback_copy(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f10.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    client = hub_app.app.test_client()

    # build_timeline handles missing start_time / event_time / odometer_km safely
    res = vs.build_timeline(
        trips=[{"id": 1, "source": "manual", "start_time": None, "title": "Bad"}],
        refuels=[
            {"id": 2, "event_time": None, "liters_actual": 10},
            {"id": 3, "event_time": "2026-12-26 12:00:00", "liters_actual": 20, "fuel_type": "95 E20", "odometer_km": None},
        ],
        costs=[], events=[], documents=[], tyre_logs=[],
        group_by="bogus", kind_filter="all",
    )
    assert res["total"] == 1
    assert res["groups"][0]["items"][0]["subtitle"] == "Fuel fill-up"
    assert "None" not in res["groups"][0]["items"][0]["subtitle"]

    # Non-ASCII vehicle_id on /api/timeline must not crash with HTTP 500
    r = client.get("/api/timeline?vehicle_id=٣&group_by=day&kind=all")
    assert r.status_code == 200
    assert "groups" in r.get_json()
