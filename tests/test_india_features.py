"""Tests for the 16 feature-flagged, 100%-free India Connected-Car Suite features."""

from datetime import datetime

import app as hub_app
from db_manager import DatabaseManager
from features import FEATURE_REGISTRY
from fuelio_store import FuelioStore
from india_features import (
    compute_arai_cab_gauge,
    compute_asc_audit,
    compute_driving_streaks,
    compute_e20_breakeven,
    compute_fastag_wallet,
    compute_highway_corridors,
    compute_pump_blackbox,
    compute_resale_dossier,
    compute_seasonal_coach,
    compute_toll_trip_match,
    compute_wash_care,
)
from reports import render_report_html
from telemetry_store import TelemetryStore
from time_utils import IST
from vault_store import CarSuperAppStore


def test_india_suite_flags_are_default_off():
    india = [x for x in FEATURE_REGISTRY if x["group"] == "India Suite"]
    assert len(india) == 16
    assert all(x["default"] is False for x in india)


def test_toll_match_and_corridors():
    trips = [
        {"uid": "bluelink:1", "title": "Mumbai-Pune", "start_time": "2026-12-20 08:00:00", "end_time": "2026-12-20 11:00:00", "distance_km": 148.0, "duration_min": 180, "trip_avg_kml": 15.2, "trip_cost": 980.0, "start_lat": 19.076, "start_lon": 72.877, "end_lat": 18.520, "end_lon": 73.856},
        {"uid": "bluelink:2", "title": "Mumbai-Pune Return", "start_time": "2026-12-22 14:00:00", "end_time": "2026-12-22 17:00:00", "distance_km": 150.0, "duration_min": 180, "trip_avg_kml": 14.8, "trip_cost": 1010.0, "start_lat": 18.520, "start_lon": 73.856, "end_lat": 19.076, "end_lon": 72.877},
    ]
    costs = [
        {"id": 10, "title": "FASTag Khalapur Toll", "category_name": "Tolls", "amount": 320.0, "event_time": "2026-12-20 09:10:00", "is_income": False},
        {"id": 11, "title": "FASTag Recharge", "category_name": "Tolls", "amount": 1000.0, "event_time": "2026-12-19 20:00:00", "is_income": False},
    ]
    tm = compute_toll_trip_match(trips, costs)
    assert tm["trip_tolls"]["bluelink:1"]["total_inr"] == 320.0
    assert tm["total_tolls_logged"] == 1
    assert tm["unmatched_count"] == 0

    corrs = compute_highway_corridors(trips, tm["trip_tolls"])
    assert len(corrs) == 1
    assert corrs[0]["trips"] == 2
    assert corrs[0]["avg_toll_inr"] == 160.0

    fw = compute_fastag_wallet(costs, trips, tm["trip_tolls"], {}, 500.0)
    assert fw["est_balance_inr"] == 680.0
    assert fw["status"] == "watch"


def test_e20_breakeven_and_arai_and_wash_and_season():
    eb = compute_e20_breakeven(
        [
            {"fuel_type": "Petrol 91", "avg_price_l": 95.0, "avg_kml": 14.0},
            {"fuel_type": "XP95", "avg_price_l": 102.0, "avg_kml": 14.5},
        ],
        avg_km_per_day=30.0,
    )
    assert eb["status"] == "base_wins"
    assert eb["req_gain_pct"] > eb["actual_gain_pct"]

    ac = compute_arai_cab_gauge({"weighted_avg_kml": 14.0, "tco_per_km": 9.0}, {"modes": [{"key": "highway", "avg_kml": 16.0}]}, 30.0, {"arai_kml": 18.3, "cab_rate_per_km": 18.0})
    assert ac["savings_per_km_vs_cab"] == 9.0
    assert ac["monthly_delta_vs_cab_inr"] == 8100

    wc = compute_wash_care(
        {"odometer_km": 10900},
        [{"title": "Foam Wash", "category_name": "Wash", "event_time": "2026-12-01 10:00:00", "odometer_km": 10000, "is_income": False}],
        [{"start_time": "2026-12-10 09:00:00", "distance_km": 120.0}],
        [{"vehicle_time": "2026-12-10 10:00:00", "fine_dust_pm": 145}],
        dust_threshold=100.0,
        now=datetime(2026, 12, 25, 10, 0, tzinfo=IST),
    )
    assert wc["urgency"] == "warn"
    assert wc["km_since"] == 900
    assert wc["dust_spikes_since"] == 1

    sc = compute_seasonal_coach([{"fl_tread_mm": 2.4}], {"fine_dust_pm": 130}, {"drop_pct_per_day": 2.1}, 100.0, now=datetime(2026, 7, 15, 10, 0, tzinfo=IST))
    assert sc["season"] == "Monsoon"
    assert any(t["severity"] == "danger" for t in sc["tips"])


def test_asc_audit_pump_blackbox_dossier_streaks_and_report():
    aa = compute_asc_audit(
        [{"id": 7, "title": "20k Paid Service", "category_name": "Service", "amount": 9200.0, "event_time": "2026-11-10 10:00:00", "odometer_km": 20000, "is_income": False}],
        {"7": {"asc_name": "Modi Hyundai", "estimate_inr": 7500.0, "warranty_covered": False}},
    )
    assert aa["flagged_count"] == 1
    assert aa["visits"][0]["variance_pct"] > 10

    refuels = [
        {"event_time": "2026-10-01 09:00:00", "odometer_km": 10000, "full_tank": True, "station": "HPCL A", "fuel_type": "Petrol 91", "price_per_l": 95.0},
        {"event_time": "2026-10-15 09:00:00", "odometer_km": 10400, "full_tank": True, "computed_kml": 15.0, "station": "Shell B", "fuel_type": "Petrol 91", "price_per_l": 97.0},
        {"event_time": "2026-11-01 09:00:00", "odometer_km": 10800, "full_tank": True, "computed_kml": 11.5, "station": "Bad Bunk", "fuel_type": "Petrol 91", "price_per_l": 96.0},
    ]
    pb = compute_pump_blackbox(refuels, [])
    assert any(r["verdict"] == "suspect_drop" for r in pb)

    dos = compute_resale_dossier(refuels, [{"title": "10k Service", "category_name": "Service", "is_income": False}], [{"event_time": "2026-10-01 10:00:00"}], [{"status": "valid"}], {"hpcl a": {"tag": "coco"}})
    assert dos["odo_monotonic"] is True
    assert dos["trusted_bunks_count"] == 1

    st = compute_driving_streaks([{"title": "Night Run", "distance_km": 85.0, "start_time": "2026-12-10 23:15:00"}], refuels, now=datetime(2026, 12, 30, 10, 0, tzinfo=IST))
    assert st["quietest_night_run"]["distance_km"] == 85.0
    assert st["price_window_6m"]["spread_l"] == 2.0

    html = render_report_html("sellers", {"fuelio": {"vehicles": [{"name": "Venue HX8"}], "stats": {}, "refuels": refuels, "costs": []}, "feature_flags": {"resale_dossier": True}, "india": {"resale_dossier": dos}})
    assert "Verified Ownership Continuity" in html
    assert "VERIFIED MONOTONIC" in html


def test_india_meta_api_endpoints(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "india.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    c = hub_app.app.test_client()

    r1 = c.post("/api/india/bunk-tag", json={"station": "HPCL Express COCO", "tag": "coco", "note": "Clean washroom"})
    assert r1.status_code == 200
    assert r1.get_json()["dashboard"]["india"]["bunk_tags"]["hpcl express coco"]["tag"] == "coco"

    r2 = c.post("/api/india/fastag-anchor", json={"balance_inr": 1250})
    assert r2.status_code == 200
    assert r2.get_json()["dashboard"]["india"]["fastag_wallet"]["anchor_balance_inr"] == 1250.0

    r3 = c.post("/api/india/baselines", json={"arai_kml": 18.3, "cab_rate_per_km": 20.0})
    assert r3.status_code == 200
    assert r3.get_json()["dashboard"]["india"]["baselines"]["cab_rate_per_km"] == 20.0

    r4 = c.post("/api/india/service-visit", json={"cost_id": 42, "asc_name": "Modi Hyundai", "estimate_inr": 5000, "warranty_covered": True})
    assert r4.status_code == 200
    assert c.post("/api/india/bunk-tag", json={"station": "HPCL Express COCO", "tag": "clear"}).status_code == 200


def test_guide_includes_all_india_flags_gated():
    from pathlib import Path
    guide_js = Path("static/js/guide.js").read_text(encoding="utf-8")
    india_keys = [x["key"] for x in FEATURE_REGISTRY if x["group"] == "India Suite"]
    assert len(india_keys) == 16
    for key in india_keys:
        assert f'flag: "{key}"' in guide_js, f"Missing guide entry for flag {key}"
    assert "all.filter((item) => flags[item.flag] === true)" in guide_js
    assert 'hasIndiaTopics ? [...CATEGORIES, "India Suite"] : CATEGORIES' in guide_js
