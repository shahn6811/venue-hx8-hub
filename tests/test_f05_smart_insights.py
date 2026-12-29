"""Comprehensive F-05 Smart Insights & Forecasting tests."""

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from smart_analytics import compute_smart_insights
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def test_f05_smart_insights_null_timestamps_heatmap_and_speed_threshold():
    dash = {
        "latest": {
            "odometer_km": 5000.0,
            "fuel_pct": 60,
            "fuel_pct_smoothed": 60,
            "range_km": 380,
            "lat": 19.076,
            "lon": 72.8777,
            "all_locked": None,
            "activity": "parked",
            "vehicle_time": "2026-12-26 20:00:00",
            "location_time": "2026-12-26 19:50:00",
        },
        "snapshots": [],
        "events": [],
        "settings": {"tank_capacity_l": 45.0, "low_12v_alert_pct": 65},
        "fuelio": {
            "vehicles": [{"id": 1, "tank_capacity_l": 45.0}],
            "stats": {"weighted_avg_kml": 10.0, "all_trips_dist_km": 200.0},
            "refuels": [
                {"computed_kml": 8.5, "event_time": "2026-12-20 10:00:00", "odometer_km": 4800.0, "fuel_type": "95 E20", "liters_actual": 20.0, "effective_cost_inr": 2000.0, "price_per_l": 100.0, "cycle_distance_km": 170.0, "cycle_liters": 20.0},
                {"computed_kml": 8.8, "event_time": "2026-12-22 10:00:00", "odometer_km": 4900.0, "fuel_type": "95 E20", "liters_actual": 10.0, "effective_cost_inr": 1000.0, "price_per_l": 100.0, "cycle_distance_km": 88.0, "cycle_liters": 10.0},
                {"computed_kml": 9.0, "event_time": "2026-12-25 10:00:00", "odometer_km": 5000.0, "fuel_type": "95 E20", "liters_actual": 10.0, "effective_cost_inr": 1000.0, "price_per_l": 100.0, "cycle_distance_km": 90.0, "cycle_liters": 10.0},
            ],
            "trips": [
                # Trip with missing timestamps must not crash merge_suggestions or fabricate Peak 00:00/Mon
                {"id": 1, "source": "bluelink", "status": "completed", "start_time": None, "end_time": None, "distance_km": 15.0, "avg_speed_kmh": 49.0},
            ],
            "visited_stations": [],
            "trends": {"monthly": []},
        },
        "analytics": {"maintenance": []},
    }
    sm = compute_smart_insights(dash, geofences=[], monthly_budget_inr=10000.0, reimburse_rate_per_km=12.0)
    assert sm["parking"]["locked"] is None
    assert sm["heatmap"]["peak_hour"] is None
    assert sm["heatmap"]["peak_day"] is None
    assert sm["efficiency_drift"]["speed_context"] == "highway"
    assert sm["city_highway_split"]["modes"][2]["pct"] == 100.0
    truth_details = " ".join(r["detail"] for r in sm["fetch_audit"]["truth_matrix"])
    assert "while PC is on" not in truth_details


def test_f05_geofence_lifecycle_and_validation(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f05.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    client = hub_app.app.test_client()

    # Invalid payloads rejected
    assert client.post("/api/geofences", json={"name": "", "lat": 19.0, "lon": 72.8}).status_code == 400
    assert client.post("/api/geofences", json={"name": "Bad", "lat": 120.0, "lon": 72.8}).status_code == 400

    # Create -> appears in dashboard geofences -> soft delete -> 404 on repeat delete
    r1 = client.post("/api/geofences", json={"name": "Office", "lat": 19.076, "lon": 72.8777, "radius_m": 250})
    assert r1.status_code == 201
    gf_id = r1.get_json()["geofence"]["id"]
    assert any(g["id"] == gf_id for g in r1.get_json()["dashboard"]["geofences"])

    r2 = client.delete(f"/api/geofences/{gf_id}")
    assert r2.status_code == 200
    assert all(g["id"] != gf_id for g in r2.get_json()["dashboard"]["geofences"])
    assert client.delete(f"/api/geofences/{gf_id}").status_code == 404


def test_f05_secondary_vehicle_isolation():
    dash = {
        "active_vehicle_id": 2,
        "latest": {
            "odometer_km": 95000.0,
            "fuel_pct": 50,
            "range_km": 300,
            "battery_12v_pct": 85,
            "lat": 19.076,
            "lon": 72.8777,
            "activity": "parked",
            "vehicle_time": "2026-12-26 20:00:00",
            "location_time": "2026-12-26 19:55:00",
        },
        "snapshots": [
            {"vehicle_time": "2026-12-25 08:00:00", "activity": "parked", "battery_12v_pct": 90, "odometer_km": 95000.0},
            {"vehicle_time": "2026-12-25 20:00:00", "activity": "parked", "battery_12v_pct": 86, "odometer_km": 95000.0},
        ],
        "events": [],
        "settings": {"tank_capacity_l": 45.0, "low_12v_alert_pct": 65},
        "fuelio": {
            "vehicles": [{"id": 1, "tank_capacity_l": 45.0}, {"id": 2, "tank_capacity_l": 35.0}],
            "stats": {"weighted_avg_kml": 15.0, "all_trips_dist_km": 0.0},
            "refuels": [
                {"event_time": "2026-12-01 10:00:00", "odometer_km": 1000.0, "liters_actual": 20.0, "effective_cost_inr": 2000.0, "price_per_l": 100.0},
                {"event_time": "2026-12-11 10:00:00", "odometer_km": 1300.0, "liters_actual": 20.0, "effective_cost_inr": 2000.0, "price_per_l": 100.0},
            ],
            "trips": [],
            "visited_stations": [],
            "trends": {"monthly": []},
        },
        "analytics": {"maintenance": [{"item_name": "Oil", "remaining_km": 300.0}]},
    }
    sm = compute_smart_insights(dash, geofences=[{"id": 1, "name": "Home", "lat": 19.076, "lon": 72.8777, "radius_m": 250}])
    assert sm["is_bluelink_vehicle"] is False
    # Must use Vehicle #2 refuels only (300 km / 10 days = 30.0 km/d), not Venue's 95000 km odometer
    assert sm["avg_km_per_day"] == 30.0
    assert sm["service_forecasts"][0]["est_days_left"] == 10
    assert sm["parking"] is None
    assert sm["fetch_audit"]["vehicle_data_age_min"] is None
    assert sm["fetch_audit"]["location_age_min"] is None
    assert sm["fetch_audit"]["gps_lag_vs_vehicle_min"] is None
    assert sm["battery_forecast"]["drop_pct_per_day"] is None
    assert sm["battery_forecast"]["current_pct"] is None
    assert sm["battery_forecast"]["health_status"] == "Primary Bluelink vehicle only"


def test_f05_cycle_weighted_grade_prior_drift_early_budget_and_odo_jump(monkeypatch):
    from datetime import datetime
    import smart_analytics as sa

    class _EarlyMonthDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 2, 10, 0, 0, tzinfo=tz)

    monkeypatch.setattr(sa, "datetime", _EarlyMonthDT)
    dash = {
        "active_vehicle_id": 1,
        "latest": {
            "odometer_km": 5500.0, "fuel_pct": 60, "fuel_pct_smoothed": 60,
            "battery_12v_pct": 85, "activity": "parked",
            "vehicle_time": "2026-12-02 09:00:00",
        },
        "snapshots": [
            # Parked segment spanning an unpolled drive (odometer jumps 5400 -> 5450): must split and ignore
            {"vehicle_time": "2026-12-01 00:00:00", "activity": "parked", "battery_12v_pct": 92, "odometer_km": 5400.0},
            {"vehicle_time": "2026-12-01 12:00:00", "activity": "parked", "battery_12v_pct": 82, "odometer_km": 5450.0},
        ],
        "events": [],
        "settings": {"tank_capacity_l": 45.0, "low_12v_alert_pct": 65},
        "fuelio": {
            "vehicles": [{"id": 1, "tank_capacity_l": 45.0}],
            "stats": {"weighted_avg_kml": 12.0, "all_trips_dist_km": 500.0},
            "refuels": [
                # Outlier partial fill with inflated price must NOT skew cycle cost_per_km
                {"event_time": "2026-12-02 08:00:00", "odometer_km": 5500.0, "fuel_type": "Petrol 95", "liters_actual": 5.0, "effective_cost_inr": 1000.0, "price_per_l": 200.0},
                # 4 measured cycles: latest 3 at 15 km/L vs prior 1 at 10 km/L -> +50% drift
                {"event_time": "2026-12-01 18:00:00", "odometer_km": 5450.0, "fuel_type": "Petrol 95", "liters_actual": 10.0, "effective_cost_inr": 1000.0, "cycle_cost_inr": 1000.0, "price_per_l": 100.0, "computed_kml": 15.0, "cycle_distance_km": 150.0, "cycle_liters": 10.0},
                {"event_time": "2026-12-01 14:00:00", "odometer_km": 5300.0, "fuel_type": "Petrol 95", "liters_actual": 10.0, "effective_cost_inr": 1000.0, "cycle_cost_inr": 1000.0, "price_per_l": 100.0, "computed_kml": 15.0, "cycle_distance_km": 150.0, "cycle_liters": 10.0},
                {"event_time": "2026-12-01 10:00:00", "odometer_km": 5150.0, "fuel_type": "Petrol 95", "liters_actual": 10.0, "effective_cost_inr": 1000.0, "cycle_cost_inr": 1000.0, "price_per_l": 100.0, "computed_kml": 15.0, "cycle_distance_km": 150.0, "cycle_liters": 10.0},
                {"event_time": "2026-12-01 06:00:00", "odometer_km": 5000.0, "fuel_type": "Petrol 95", "liters_actual": 10.0, "effective_cost_inr": 1000.0, "cycle_cost_inr": 1000.0, "price_per_l": 100.0, "computed_kml": 10.0, "cycle_distance_km": 100.0, "cycle_liters": 10.0},
            ],
            "trips": [],
            "visited_stations": [],
            "trends": {"monthly": [{"month": "2026-12", "fuel_spend": 3500.0, "other_cost": 0.0}]},
        },
        "analytics": {"maintenance": []},
    }
    sm = compute_smart_insights(dash, geofences=[], monthly_budget_inr=12000.0)
    # Grade cost_per_km is cycle-weighted: 4000 / 550 = 7.27 (not unweighted avg_price 120 / 13.75 = 8.73)
    p95 = next(g for g in sm["grade_comparison"] if g["fuel_type"] == "Petrol 95")
    assert p95["cost_per_km"] == 7.27
    # Drift compares recent 3 (15.0) vs prior (10.0) -> +50.0%
    dr = sm["efficiency_drift"]
    assert dr["baseline_includes_recent"] is False
    assert dr["baseline_kml"] == 10.0
    assert dr["delta_pct"] == 50.0
    # Early month (day 2) without velocity/est_cpk returns None instead of multiplying 3500 * 15.5
    assert sm["budget"]["early_month"] is True
    assert sm["budget"]["projected_inr"] is None
    # Odometer jump split the parked segment so no 12h drain segment survived
    assert sm["battery_forecast"]["segments_analyzed"] == 0
    assert sm["battery_forecast"]["drop_pct_per_day"] is None
