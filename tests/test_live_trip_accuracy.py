"""Comprehensive Live Trip accuracy tests covering Tiers 1, 2, and 3."""

from datetime import datetime

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from smart_analytics import compute_driving_score, compute_smart_insights
from telemetry_store import TelemetryStore
from time_utils import IST
from vault_store import CarSuperAppStore


def _wire_temp_app(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "live_trip_acc.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    return ts, fs, hub_app.app.test_client()


def _epoch_ms(ts_ist: str) -> int:
    return int(datetime.strptime(ts_ist, "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST).timestamp() * 1000)


def _insert_snaps(store: TelemetryStore, rows):
    with store._connect() as conn:
        conn.executemany(
            "INSERT INTO telemetry_snapshots ("
            "  vehicle_time, fetched_at, source, odometer_km, fuel_pct, avg_drive_kml,"
            "  ignition1, wheel_speed_kmh, gps_speed_kmh, parking_position, sleep_mode, all_locked, lat, lon"
            ") VALUES (?, ?, 'cached', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def test_tier1_phantom_idle_excluded_and_sparse_jump_flagged(tmp_path, monkeypatch):
    ts, fs, _ = _wire_temp_app(tmp_path, monkeypatch)
    _insert_snaps(ts, [
        # Phantom 0.0 km idle-only session (should be excluded!)
        ("2026-12-20 07:00:00", "2026-12-20 07:00:00", 100.0, 60, None, 1, 0.0, 0.0, 1, 0, 0, None, None),
        ("2026-12-20 07:05:00", "2026-12-20 07:05:00", 100.0, 60, None, 1, 0.0, 0.0, 1, 0, 0, None, None),
        ("2026-12-20 07:10:00", "2026-12-20 07:10:00", 100.0, 60, None, 0, 0.0, 0.0, 1, 0, 1, None, None),
        # Sparse 90-min cloud poll jump (100.0 -> 114.5 km) — must preserve distance, null duration/avg_speed
        ("2026-12-20 08:40:00", "2026-12-20 08:40:00", 114.5, 58, None, 0, 0.0, 0.0, 1, 0, 1, None, None),
    ])
    ts.rebuild_journeys()
    payload = fs.get_fuelio_payload()
    trips = payload["trips"]
    assert len(trips) == 1
    sp = trips[0]
    assert sp["quality"] == "sparse"
    assert sp["status"] == "completed"
    assert sp["distance_km"] == 14.5
    assert sp["duration_min"] is None
    assert sp["avg_speed_kmh"] is None
    assert sp["speed_class"] is None
    assert payload["stats"]["sparse_gap_km"] == 14.5
    assert payload["stats"]["all_trips_min"] == 0.0
    assert payload["stats"]["all_trips_avg_speed"] is None


def test_tier1_monotonic_odo_guard_and_speed_spike_and_fuel_slosh(tmp_path, monkeypatch):
    ts, fs, _ = _wire_temp_app(tmp_path, monkeypatch)
    _insert_snaps(ts, [
        ("2026-12-20 10:00:00", "2026-12-20 10:00:00", 200.0, 70, None, 1, 30.0, 32.0, 0, 0, 0, None, None),
        # Stale backward odometer glitch + impossible GPS speed spike (190 vs wheel 40)
        ("2026-12-20 10:05:00", "2026-12-20 10:05:00", 185.0, 70, None, 1, 40.0, 190.0, 0, 0, 0, None, None),
        # Wheel 0 vs GPS 60 contradiction spike
        ("2026-12-20 10:10:00", "2026-12-20 10:10:00", 202.0, 69, None, 1, 0.0, 60.0, 1, 0, 0, None, None),
        # End of 4 km drive with 1% fuel slosh (0.45 L < 1.5 L, 4 km < 5 km) -> trip_avg_kml must be None
        ("2026-12-20 10:15:00", "2026-12-20 10:15:00", 204.0, 69, None, 0, 0.0, 0.0, 1, 0, 1, None, None),
        # Longer 20 km drive with 4% fuel used (1.8 L >= 1.5 L) -> estimated trip_avg_kml
        ("2026-12-20 12:00:00", "2026-12-20 12:00:00", 204.0, 69, None, 1, 50.0, 50.0, 0, 0, 0, None, None),
        ("2026-12-20 12:15:00", "2026-12-20 12:15:00", 214.0, 67, None, 1, 60.0, 58.0, 0, 0, 0, None, None),
        ("2026-12-20 12:30:00", "2026-12-20 12:30:00", 224.0, 65, None, 0, 0.0, 0.0, 1, 0, 1, None, None),
    ])
    ts.rebuild_journeys()
    trips = sorted(fs.get_fuelio_payload()["trips"], key=lambda t: t["start_time"])
    assert len(trips) == 2

    short_t, long_t = trips
    assert short_t["distance_km"] == 4.0
    assert short_t["max_speed_kmh"] == 40.0  # 190 & 60 spikes rejected
    assert short_t["trip_avg_kml"] is None  # fuel slosh rejected
    assert short_t["quality"] == "verified"

    assert long_t["distance_km"] == 20.0
    assert long_t["fuel_used_l_est"] == 1.8
    assert long_t["trip_avg_kml"] == round(20.0 / 1.8, 1)
    assert long_t["quality"] == "estimated"


def test_tier1_no_merge_across_locked_stop_and_stale_avg_drive_kml(tmp_path, monkeypatch):
    ts, fs, _ = _wire_temp_app(tmp_path, monkeypatch)
    _insert_snaps(ts, [
        ("2026-12-21 09:00:00", "2026-12-21 09:00:00", 300.0, 50, 14.5, 1, 35.0, 35.0, 0, 0, 0, None, None),
        ("2026-12-21 09:05:00", "2026-12-21 09:05:00", 303.0, 50, 14.5, 0, 0.0, 0.0, 1, 0, 1, None, None),
        # Locked 4-min stop (<= merge_stop_gap_min=6) must NOT merge two separate drives
        ("2026-12-21 09:09:00", "2026-12-21 09:09:00", 303.0, 50, 14.5, 1, 30.0, 30.0, 0, 0, 0, None, None),
        ("2026-12-21 09:12:00", "2026-12-21 09:12:00", 304.2, 50, None, 0, 0.0, 0.0, 1, 0, 1, None, None),
    ])
    ts.rebuild_journeys()
    trips = sorted(fs.get_fuelio_payload()["trips"], key=lambda t: t["start_time"])
    assert len(trips) == 2
    assert trips[0]["trip_avg_kml"] == 14.5
    # Single unchanged carry-over reading on a <2 km follow-up trip must be ignored
    assert trips[1]["trip_avg_kml"] is None


def test_tier2_recovered_nulls_analytics_filters_and_hide_restore(tmp_path, monkeypatch):
    ts, fs, client = _wire_temp_app(tmp_path, monkeypatch)
    _insert_snaps(ts, [
        # Verified highway drive (20 km in 20 min = 60 km/h)
        ("2026-12-22 08:00:00", "2026-12-22 08:00:00", 400.0, 60, 16.0, 1, 60.0, 60.0, 0, 0, 0, None, None),
        ("2026-12-22 08:20:00", "2026-12-22 08:20:00", 420.0, 56, 16.5, 0, 0.0, 0.0, 1, 0, 1, None, None),
        # Sparse 90-min jump (+15 km)
        ("2026-12-22 09:50:00", "2026-12-22 09:50:00", 435.0, 54, None, 0, 0.0, 0.0, 1, 0, 1, None, None),
        # Recovered >3h jump (+30 km)
        ("2026-12-22 15:00:00", "2026-12-22 15:00:00", 465.0, 50, None, 0, 0.0, 0.0, 1, 0, 1, None, None),
    ])
    ts.rebuild_journeys()
    fuelio_p = fs.get_fuelio_payload()
    by_q = {t["quality"]: t for t in fuelio_p["trips"]}
    assert set(by_q.keys()) == {"verified", "sparse", "recovered"}
    assert by_q["recovered"]["duration_min"] is None
    assert by_q["recovered"]["avg_speed_kmh"] is None
    assert compute_driving_score(by_q["sparse"], 14.0) is None
    assert compute_driving_score(by_q["recovered"], 14.0) is None
    assert compute_driving_score(by_q["verified"], 14.0) is not None

    dash = {
        "latest": None, "snapshots": [], "events": [],
        "settings": {"tank_capacity_l": 45.0, "low_12v_alert_pct": 65},
        "fuelio": fuelio_p,
        "analytics": {"maintenance": []},
    }
    sm = compute_smart_insights(dash, geofences=[], monthly_budget_inr=10000.0, reimburse_rate_per_km=12.0)
    # Only the 20 km verified trip counts in city/highway split and driving_score_trips!
    assert sm["city_highway_split"]["total_classified_km"] == 20.0
    assert sm["driving_score_trips"] == 1

    # Label + hide sparse trip without losing label or telemetry
    sparse_id = by_q["sparse"]["id"]
    assert client.patch(f"/api/journeys/{sparse_id}", json={"source": "bluelink", "label": "My Label", "notes": "Note"}).status_code == 200
    r_hide = client.patch(f"/api/journeys/{sparse_id}", json={"source": "bluelink", "hidden": True})
    assert r_hide.status_code == 200
    hp = r_hide.get_json()["dashboard"]["fuelio"]
    assert all(t["id"] != sparse_id for t in hp["trips"])
    assert len(hp["hidden_trips"]) == 1
    assert hp["hidden_trips"][0]["label"] == "My Label"

    # Hidden state + label must survive rebuild_journeys()
    ts.rebuild_journeys()
    hp2 = fs.get_fuelio_payload()
    assert all(t["id"] != sparse_id for t in hp2["trips"])
    assert len(hp2["hidden_trips"]) == 1

    # Restore cleanly
    r_show = client.patch(f"/api/journeys/{sparse_id}", json={"source": "bluelink", "hidden": False})
    assert r_show.status_code == 200
    hp3 = r_show.get_json()["dashboard"]["fuelio"]
    restored = next(t for t in hp3["trips"] if t["id"] == sparse_id)
    assert restored["label"] == "My Label"
    assert restored["notes"] == "Note"
    assert len(hp3["hidden_trips"]) == 0


def test_tier3_phone_hybrid_gps_fusion_keeps_odometer_and_isolation(tmp_path, monkeypatch):
    ts, fs, _ = _wire_temp_app(tmp_path, monkeypatch)
    _insert_snaps(ts, [
        # Sparse 60-min cloud poll gap: Bluelink odometer jumped exactly 12.0 km
        ("2026-12-23 18:00:00", "2026-12-23 18:00:00", 500.0, 60, None, 0, 0.0, 0.0, 1, 0, 1, None, None),
        ("2026-12-23 19:00:00", "2026-12-23 19:00:00", 512.0, 58, None, 0, 0.0, 0.0, 1, 0, 1, None, None),
    ])
    # Phone Hybrid GPS recorded the true 20-min drive inside that gap
    with ts._connect() as conn:
        conn.executemany(
            "INSERT INTO phone_fixes (trip, t, lat, lon, accuracy, speed, ended) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("phone_trip_abc123", _epoch_ms("2026-12-23 18:10:00"), 19.0760, 72.8777, 6.0, 28.0, 0),
                ("phone_trip_abc123", _epoch_ms("2026-12-23 18:20:00"), 19.1200, 72.8800, 5.0, 52.0, 0),
                ("phone_trip_abc123", _epoch_ms("2026-12-23 18:30:00"), 19.1700, 72.8850, 5.0, 195.0, 1),  # spike rejected
            ],
        )
    ts.rebuild_journeys()
    fuelio_p = fs.get_fuelio_payload()
    assert len(fuelio_p["trips"]) == 1
    t = fuelio_p["trips"][0]
    assert t["quality"] == "phone_fused"
    assert t["route_source"] == "phone"
    assert t["phone_trip_id"] == "phone_trip_abc123"
    # Bluelink odometer remains source of truth for distance_km!
    assert t["distance_km"] == 12.0
    # True phone timing & speed enrich the sparse gap!
    assert t["start_time"] == "2026-12-23 18:10:00"
    assert t["end_time"] == "2026-12-23 18:30:00"
    assert t["duration_min"] == 20.0
    assert t["avg_speed_kmh"] == 36.0
    assert t["max_speed_kmh"] == 52.0  # 195 spike filtered out

    # Detail endpoint serves phone polyline without polluting location_points!
    detail = ts.get_journey_detail(t["id"])
    assert len(detail["points"]) == 3
    assert all(p["point_source"] == "phone" for p in detail["points"])
    with ts._connect() as conn:
        veh_cnt = conn.execute("SELECT count(*) FROM location_points").fetchone()[0]
    assert veh_cnt == 0

    # Phone-fused trip IS included in driving score & city/highway split
    assert compute_driving_score(t, 14.0) is not None
