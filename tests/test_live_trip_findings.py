"""Regression tests for live-trip findings (LIVE-02, LIVE-06, LIVE-08, LIVE-09, LIVE-11)."""
from datetime import datetime, timedelta

from fuelio_store import FuelioStore
from india_features import compute_highway_corridors
from smart_analytics import compute_smart_insights
from telemetry_store import TelemetryStore
from time_utils import FMT, IST


def _ist_ms(ts_str: str) -> int:
    return int(datetime.strptime(ts_str, FMT).replace(tzinfo=IST).timestamp() * 1000)


def test_live_02_phone_tail_does_not_overwrite_bluelink_drive(tmp_path):
    st = TelemetryStore(tmp_path / "live02.db")
    base = datetime.now(IST).replace(microsecond=0) - timedelta(hours=2)
    snaps = [
        (0, 3463.7, 0.0),
        (5, 3465.1, 14.25),
        (12, 3467.2, 12.0),
        (20, 3469.5, 11.5),
        (26, 3470.5, 0.0),
    ]
    for mins, odo, spd in snaps:
        ts = (base + timedelta(minutes=mins)).strftime(FMT)
        st.record_snapshot({
            "vehicle_time": ts,
            "fetched_at": ts,
            "source": "cached",
            "odometer_km": odo,
            "fuel_pct": 48,
            "wheel_speed_kmh": spd,
            "ignition1": 1 if spd > 0 else 0,
            "driving_ready": spd > 0,
            "parking_position": 0 if spd > 0 else 1,
            "sleep_mode": 0,
        })
    # Inject stray 5-second post-park Phone GPS tail (exact Venue Drive #25 pattern!)
    t0 = (base + timedelta(minutes=26, seconds=30)).strftime(FMT)
    t1 = (base + timedelta(minutes=26, seconds=35)).strftime(FMT)
    with st._connect() as conn:
        conn.execute(
            "INSERT INTO phone_fixes(trip, t, lat, lon, accuracy, speed, ended) VALUES (?, ?, ?, ?, ?, ?, 1)",
            ("tail-trip", _ist_ms(t0), 25.00000, 83.00000, 5.0, 0.0),
        )
        conn.execute(
            "INSERT INTO phone_fixes(trip, t, lat, lon, accuracy, speed, ended) VALUES (?, ?, ?, ?, ?, ?, 1)",
            ("tail-trip", _ist_ms(t1), 25.00002, 83.00002, 5.0, 2.1),
        )
    st.rebuild_journeys()
    with st._connect() as conn:
        j = dict(conn.execute("SELECT * FROM journeys ORDER BY id DESC LIMIT 1").fetchone())
    assert j["distance_km"] == 6.8
    assert j["duration_min"] >= 20.0
    assert j["quality"] != "phone_fused"
    assert j["max_speed_kmh"] >= 14.0


def test_live_06_fine_dust_level_zero_omitted_and_nonzero_kept(tmp_path):
    st = TelemetryStore(tmp_path / "live06.db")
    t0 = "2027-01-02 10:25:00"
    st.record_snapshot({
        "vehicle_time": t0, "fetched_at": t0, "source": "cached",
        "fine_dust_pm": 257, "fine_dust_level": 4, "sleep_mode": 0,
    })
    dash4 = st.get_dashboard_payload(limit_snapshots=5)
    a4 = [a for a in dash4["analytics"]["alerts"] if "Fine Dust" in a["title"]][0]
    assert "(level 4)" in a4["detail"]

    t1 = "2027-01-02 10:40:00"
    st.record_snapshot({
        "vehicle_time": t1, "fetched_at": t1, "source": "cached",
        "fine_dust_pm": 509, "fine_dust_level": 0, "sleep_mode": 0,
    })
    dash0 = st.get_dashboard_payload(limit_snapshots=5)
    a0 = [a for a in dash0["analytics"]["alerts"] if "Fine Dust" in a["title"]][0]
    assert "509" in a0["detail"]
    assert "level 0" not in a0["detail"]
    assert "level" not in a0["detail"]


def test_live_08_recorded_coverage_and_recency_weighted_12v():
    latest_ts = "2027-01-02 11:40:00"
    dash = {
        "settings": {"low_12v_alert_pct": 75, "tank_capacity_l": 45.0},
        "latest": {"vehicle_time": latest_ts, "odometer_km": 1000.0, "battery_12v_pct": 83, "fuel_pct": 46},
        "snapshots": [
            # Old 3-sample steep drain (>14d ago, 8h parked sessions with <=12h gaps)
            {"vehicle_time": "2026-11-01 00:00:00", "battery_12v_pct": 90, "sleep_mode": 1, "odometer_km": 900.0},
            {"vehicle_time": "2026-11-01 08:00:00", "battery_12v_pct": 87, "sleep_mode": 1, "odometer_km": 900.0},
            {"vehicle_time": "2026-11-05 00:00:00", "battery_12v_pct": 90, "sleep_mode": 1, "odometer_km": 920.0},
            {"vehicle_time": "2026-11-05 08:00:00", "battery_12v_pct": 87, "sleep_mode": 1, "odometer_km": 920.0},
            {"vehicle_time": "2026-11-10 00:00:00", "battery_12v_pct": 90, "sleep_mode": 1, "odometer_km": 950.0},
            {"vehicle_time": "2026-11-10 08:00:00", "battery_12v_pct": 87, "sleep_mode": 1, "odometer_km": 950.0},
            # Recent 1 gentle span (<=14d ago, 8h)
            {"vehicle_time": "2027-01-01 00:00:00", "battery_12v_pct": 84, "sleep_mode": 1, "odometer_km": 1000.0},
            {"vehicle_time": "2027-01-01 08:00:00", "battery_12v_pct": 83, "sleep_mode": 1, "odometer_km": 1000.0},
        ],
        "fuelio": {
            "vehicles": [{"id": 1, "name": "Venue"}],
            "refuels": [],
            "costs": [],
            "reminders": [],
            "stats": {"all_trips_dist_km": 250.0, "recovered_gap_km": 100.0},
            "trips": [
                {"distance_km": 150.0, "status": "completed", "duration_min": 200, "start_time": "2027-01-01 10:00:00"},
                {"distance_km": 100.0, "status": "recovered", "duration_min": None, "start_time": "2027-01-01 15:00:00"},
            ],
        },
        "active_vehicle_id": 1,
    }
    sm = compute_smart_insights(dash, geofences=[])
    # Recorded coverage excludes 100 km recovered Poll Gap (150/1000 = 15%, not 25%!)
    assert sm["tracked_coverage_pct"] == 25.0
    assert sm["recorded_trip_km"] == 150.0
    assert sm["recorded_coverage_pct"] == 15.0
    bf = sm["battery_forecast"]
    # Only 1 recent span -> confidence must NOT claim "high"; recency-weighted < 9%/d
    assert bf["confidence"] == "medium"
    assert bf["recent_samples"] == 1
    assert bf["drop_pct_per_day"] < 9.0


def test_live_09_reminder_omits_zero_months_and_corridor_disambiguates(tmp_path):
    from db_manager import DatabaseManager
    db_path = tmp_path / "rem.db"
    st = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    DatabaseManager(db_path)
    with st._connect() as conn:
        conn.execute(
            "INSERT INTO maintenance_items(item_name, enabled, interval_km, interval_months, last_service_km) "
            "VALUES ('Air filter', 1, 60000, 0, 0)"
        )
    rems = fs.get_fuelio_payload(latest_odo_km=3500.0)["reminders"]
    air = [r for r in rems if r["title"] == "Air filter"][0]
    assert air["notes"] == "Every 60000 km"
    assert "0 mo" not in air["notes"]

    corridors = compute_highway_corridors([
        {"id": 1, "distance_km": 15.6, "duration_min": 30, "trip_avg_kml": 12.0, "trip_cost": 150,
         "start_lat": 25.00, "start_lon": 83.00, "end_lat": 25.10, "end_lon": 83.10, "label": "Evening drive"},
        {"id": 2, "distance_km": 15.6, "duration_min": 32, "trip_avg_kml": 11.5, "trip_cost": 155,
         "start_lat": 25.00, "start_lon": 83.00, "end_lat": 25.10, "end_lon": 83.10, "label": "Evening drive"},
        {"id": 3, "distance_km": 6.0, "duration_min": 14, "trip_avg_kml": 9.8, "trip_cost": 65,
         "start_lat": 25.40, "start_lon": 83.40, "end_lat": 25.45, "end_lon": 83.45, "label": "Evening drive"},
        {"id": 4, "distance_km": 6.0, "duration_min": 15, "trip_avg_kml": 10.1, "trip_cost": 64,
         "start_lat": 25.40, "start_lon": 83.40, "end_lat": 25.45, "end_lon": 83.45, "label": "Evening drive"},
    ], {})
    lbls = [c["label"] for c in corridors]
    assert len(set(lbls)) == 2
    assert any("15.6 km" in l for l in lbls)
    assert any("6.0 km" in l for l in lbls)


def test_live_11_single_gps_fix_is_endpoints_not_recorded(tmp_path):
    st = TelemetryStore(tmp_path / "live11.db")
    t0 = "2027-01-02 10:25:00"
    t1 = "2027-01-02 10:35:00"
    st.record_snapshot({
        "vehicle_time": t0, "fetched_at": t0, "source": "cached",
        "odometer_km": 100.0, "wheel_speed_kmh": 0.0, "ignition1": 1, "driving_ready": True, "sleep_mode": 0,
    })
    st.record_snapshot({
        "vehicle_time": t1, "fetched_at": t1, "source": "cached",
        "odometer_km": 105.0, "wheel_speed_kmh": 20.0, "ignition1": 1, "driving_ready": True, "sleep_mode": 0,
        "location": {"lat": 25.4, "lon": 83.6, "location_time": t1, "source": "vehicle"},
    })
    st.rebuild_journeys()
    with st._connect() as conn:
        jid = conn.execute("SELECT id FROM journeys ORDER BY id DESC LIMIT 1").fetchone()["id"]
    detail = st.get_journey_detail(jid)
    assert len(detail["points"]) == 1
    assert detail["route_kind"] == "endpoints"


def test_repeat_run_ignores_stale_identical_endpoints_and_alert_includes_time(tmp_path):
    import app as hub_app
    trips = [
        # Stale Bluelink pins: start === end at same parked spot -> must NOT cluster!
        {"id": 1, "distance_km": 6.8, "duration_min": 25.0, "start_lat": 25.43, "start_lon": 83.67, "end_lat": 25.43, "end_lon": 83.67, "start_name": "A", "end_name": "A"},
        {"id": 2, "distance_km": 12.9, "duration_min": 37.0, "start_lat": 25.43, "start_lon": 83.67, "end_lat": 25.43, "end_lon": 83.67, "start_name": "A", "end_name": "A"},
        # Genuine repeat A -> B drives (>250m apart) -> MUST cluster!
        {"id": 3, "distance_km": 8.0, "duration_min": 20.0, "start_lat": 25.43, "start_lon": 83.67, "end_lat": 25.50, "end_lon": 83.72, "start_name": "Home", "end_name": "Town"},
        {"id": 4, "distance_km": 8.2, "duration_min": 22.0, "start_lat": 25.43, "start_lon": 83.67, "end_lat": 25.50, "end_lon": 83.72, "start_name": "Home", "end_name": "Town"},
    ]
    hub_app._attach_commute_clusters(trips)
    assert "cluster_count" not in trips[0]
    assert "cluster_count" not in trips[1]
    assert trips[2]["cluster_count"] == 2
    assert trips[3]["cluster_count"] == 2

    st = TelemetryStore(tmp_path / "unlocked.db")
    st.record_snapshot({
        "vehicle_time": "2027-01-02 12:10:33", "fetched_at": "2027-01-02 12:10:33",
        "source": "cached", "sleep_mode": 0, "ignition1": 0, "parking_position": 1,
        "all_locked": False, "doors_ok": True,
    })
    alerts = st.get_dashboard_payload(limit_snapshots=5)["analytics"]["alerts"]
    pu = [a for a in alerts if a["title"] == "Parked Unlocked"][0]
    assert "as of 12:10 IST" in pu["detail"]
