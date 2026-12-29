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


def test_f10_timeline_isolation_dwell_guards_null_times_and_zero_psi(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f10b.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    client = hub_app.app.test_client()

    # Active/endless trip must NOT synthesize a fake Parked dwell interval
    # Missing event_time on cost/tyre/event must be skipped cleanly
    # Zero PSI (flat tyre) must render "0.0" instead of "—", and air_check -> "Air Top-Up"
    res = vs.build_timeline(
        trips=[
            {"id": 1, "source": "bluelink", "status": "active", "start_time": "2026-12-26 08:00:00", "end_time": None, "title": "Active Drive"},
            {"id": 2, "source": "bluelink", "status": "completed", "start_time": "2026-12-26 12:00:00", "end_time": "2026-12-26 12:30:00", "title": "Later Drive"},
        ],
        refuels=[
            {"id": 1, "event_time": "2026-12-26 13:00:00", "liters_actual": 25.5, "fuel_type": "Petrol 95", "odometer_km": 4200.0},
        ],
        costs=[{"id": 1, "event_time": None, "title": "No time cost", "amount": 100}],
        events=[{"event_time": None, "event_type": "low_battery", "message": "No time alert"}],
        documents=[],
        tyre_logs=[
            {"event_time": None, "event_type": "inspection"},
            {"event_time": "2026-12-26 14:00:00", "event_type": "air_check", "fl_psi": 0.0, "fr_psi": 33.0, "rl_psi": None, "rr_psi": 32.0},
        ],
        group_by="day",
        kind_filter="all",
    )
    items = res["groups"][0]["items"]
    assert all(it["kind"] != "dwell" for it in items)
    tyre = next(it for it in items if it["kind"] == "tyre")
    assert tyre["title"] == "Tyres: Air Top-Up"
    assert tyre["subtitle"] == "FL 0.0 / FR 33.0 / RL — / RR 32.0 PSI"
    fuel = next(it for it in items if it["kind"] == "fuel")
    assert fuel["liters_actual"] == 25.5
    assert fuel["odometer_km"] == 4200.0

    # Secondary vehicle /api/timeline must NOT include primary Bluelink alerts
    ts.record_snapshot({
        "vehicle_time": "2026-12-26 12:00:00",
        "fetched_at": "2026-12-26 12:00:05",
        "odometer_km": 42000.0,
        "fuel_pct": 60,
        "battery_12v_pct": 50,
        "range_km": 350,
        "source": "cached",
    })
    v2 = client.post("/api/vehicles", json={"name": "SecondCar", "year": 2025, "tank_capacity_l": 40})
    assert v2.status_code == 201
    vid2 = v2.get_json()["vehicle"]["id"]
    r_v2 = client.get(f"/api/timeline?vehicle_id={vid2}&kind=all")
    assert r_v2.status_code == 200
    assert r_v2.get_json()["total"] == 0
