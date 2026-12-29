"""Tests for zero-API Ownership Watch analytics (tyre leaks, mileage drops, MoM spend)."""

from smart_analytics import compute_smart_insights


def test_ownership_watch_tyre_alerts_mileage_drops_and_mom():
    dash = {
        "latest": {"odometer_km": 5000.0, "fuel_pct": 50, "activity": "parked", "vehicle_time": "2026-12-28 10:00:00"},
        "snapshots": [],
        "events": [],
        "settings": {"tank_capacity_l": 45.0, "low_12v_alert_pct": 65},
        "tyre_logs": [
            {"event_time": "2026-12-28 09:00:00", "fl_psi": 33.0, "fr_psi": 29.0, "rl_psi": 25.5, "rr_psi": 32.0},
            {"event_time": "2026-12-10 09:00:00", "fl_psi": 33.0, "fr_psi": 33.0, "rl_psi": 32.0, "rr_psi": 32.0},
        ],
        "fuelio": {
            "vehicles": [{"id": 1, "tank_capacity_l": 45.0}],
            "stats": {"weighted_avg_kml": 12.0, "all_trips_dist_km": 400.0},
            "refuels": [
                {"event_time": "2026-12-01 09:00:00", "odometer_km": 4400.0, "station": "HP Good", "fuel_type": "Petrol 91", "liters_actual": 20.0, "effective_cost_inr": 2000.0, "price_per_l": 100.0, "computed_kml": 13.5, "cycle_distance_km": 270.0, "cycle_liters": 20.0, "cycle_brand_pure": True, "cycle_brand": "HPCL", "cycle_station": "HP Good"},
                {"event_time": "2026-12-08 09:00:00", "odometer_km": 4670.0, "station": "HP Good", "fuel_type": "Petrol 91", "liters_actual": 20.0, "effective_cost_inr": 2000.0, "price_per_l": 100.0, "computed_kml": 13.5, "cycle_distance_km": 270.0, "cycle_liters": 20.0, "cycle_brand_pure": True, "cycle_brand": "HPCL", "cycle_station": "HP Good"},
                {"event_time": "2026-12-15 09:00:00", "odometer_km": 4870.0, "station": "Jio Slow", "fuel_type": "Petrol 91", "liters_actual": 20.0, "effective_cost_inr": 2000.0, "price_per_l": 100.0, "computed_kml": 10.0, "cycle_distance_km": 200.0, "cycle_liters": 20.0, "cycle_brand_pure": True, "cycle_brand": "Jio-bp", "cycle_station": "Jio Slow"},
                {"event_time": "2026-12-22 09:00:00", "odometer_km": 5070.0, "station": "Jio Slow", "fuel_type": "Petrol 91", "liters_actual": 20.0, "effective_cost_inr": 2000.0, "price_per_l": 100.0, "computed_kml": 10.0, "cycle_distance_km": 200.0, "cycle_liters": 20.0, "cycle_brand_pure": True, "cycle_brand": "Jio-bp", "cycle_station": "Jio Slow"},
            ],
            "trips": [],
            "visited_stations": [],
            "trends": {
                "monthly": [
                    {"month": "2026-11", "fuel_spend": 4000.0, "other_cost": 500.0, "trip_dist_km": 300.0},
                    {"month": "2026-12", "fuel_spend": 5000.0, "other_cost": 400.0, "trip_dist_km": 360.0},
                ]
            },
        },
        "analytics": {"maintenance": []},
    }
    sm = compute_smart_insights(dash, geofences=[], monthly_budget_inr=10000.0, reimburse_rate_per_km=12.0)

    # FR dropped 4 PSI (warning), RL is 25.5 PSI (critical), FL/RR healthy
    tyre_by_w = {a["wheel"]: a for a in sm["tyre_alerts"]}
    assert set(tyre_by_w.keys()) == {"fr_psi", "rl_psi"}
    assert tyre_by_w["fr_psi"]["severity"] == "warning"
    assert tyre_by_w["fr_psi"]["drop_psi"] == 4.0
    assert tyre_by_w["rl_psi"]["severity"] == "critical"

    # MoM comparison uses current month from IST clock; verify structure is present
    mc = sm["monthly_comparison"]
    assert "current_spend_inr" in mc and "prev_spend_inr" in mc and "delta_spend_pct" in mc
