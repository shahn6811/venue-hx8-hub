"""Comprehensive F-04 Home Dashboard & Bento Telemetry tests."""

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def _wire_temp_app(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f04.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    return ts, hub_app.app.test_client()


def test_f04_dashboard_empty_db_and_invalid_query_args(tmp_path, monkeypatch):
    _, client = _wire_temp_app(tmp_path, monkeypatch)

    # Empty DB returns safe nulls and zero alerts
    r = client.get("/api/dashboard")
    assert r.status_code == 200
    j = r.get_json()
    assert j["latest"] is None
    assert j["analytics"]["alerts"] == []
    assert j["analytics"]["fuel_remaining_l_est"] is None
    assert j["fuelio"]["period_trip_summary"]["count"] == 0

    # Non-ASCII Unicode digits must not crash int() with HTTP 500
    r_uni = client.get("/api/dashboard?limit=٢٣&vehicle_id=٣&period=not_real")
    assert r_uni.status_code == 200
    assert r_uni.get_json()["fuelio"]["active_period"] == "not_real"


def test_f04_alerts_null_doors_and_low_fuel_without_dte(tmp_path, monkeypatch):
    ts, client = _wire_temp_app(tmp_path, monkeypatch)
    # Unknown doors_ok=None must NOT fire a false Door Open danger alert;
    # low_fuel_warning with None pct/range must NOT emit "None%" or "None km".
    ts.record_snapshot({
        "vehicle_time": "2026-12-26 20:00:00",
        "fetched_at": "2026-12-26 20:00:00",
        "source": "cached",
        "odometer_km": 1000.0,
        "fuel_pct": None,
        "range_km": None,
        "low_fuel_warning": True,
        "battery_12v_pct": 85,
        "sleep_mode": 1,
        "doors_ok": None,
        "all_locked": True,
    })
    alerts = client.get("/api/dashboard").get_json()["analytics"]["alerts"]
    titles = [a["title"] for a in alerts]
    assert "Door Open" not in titles
    lf = next(a for a in alerts if a["title"] == "Low Fuel")
    assert "None" not in lf["detail"]
    assert "Low fuel warning triggered" in lf["detail"]

    # Explicit doors_ok=False MUST fire Door Open danger alert
    ts.record_snapshot({
        "vehicle_time": "2026-12-26 20:10:00",
        "fetched_at": "2026-12-26 20:10:00",
        "source": "cached",
        "odometer_km": 1001.0,
        "fuel_pct": 12,
        "range_km": 95,
        "battery_12v_pct": 85,
        "sleep_mode": 1,
        "doors_ok": False,
        "all_locked": False,
    })
    alerts2 = client.get("/api/dashboard").get_json()["analytics"]["alerts"]
    titles2 = [a["title"] for a in alerts2]
    assert "Door Open" in titles2
    assert "Parked Unlocked" in titles2


def test_f04_low_fuel_uses_smoothed_pct_and_ignores_single_slosh_dip(tmp_path, monkeypatch):
    ts, client = _wire_temp_app(tmp_path, monkeypatch)
    for t, pct in [
        ("2026-12-26 10:00:00", 18),
        ("2026-12-26 10:05:00", 18),
        ("2026-12-26 10:10:00", 14),  # raw dip to 14%, smoothed median stays 18%
    ]:
        ts.record_snapshot({
            "vehicle_time": t,
            "fetched_at": t,
            "source": "cached",
            "odometer_km": 1000.0,
            "fuel_pct": pct,
            "range_km": 120,
            "battery_12v_pct": 85,
            "sleep_mode": 0,
            "doors_ok": True,
            "all_locked": True,
        })
    j = client.get("/api/dashboard").get_json()
    assert j["latest"]["fuel_pct"] == 14
    assert j["latest"]["fuel_pct_smoothed"] == 18
    assert "Low Fuel" not in [a["title"] for a in j["analytics"]["alerts"]]


def test_f04_non_primary_vehicle_does_not_mix_bluelink_dte(tmp_path, monkeypatch):
    ts, client = _wire_temp_app(tmp_path, monkeypatch)
    ts.record_snapshot({
        "vehicle_time": "2026-12-26 12:00:00",
        "fetched_at": "2026-12-26 12:00:00",
        "source": "cached",
        "odometer_km": 5000.0,
        "fuel_pct": 60,
        "range_km": 350,
        "battery_12v_pct": 88,
        "sleep_mode": 1,
        "doors_ok": True,
        "all_locked": True,
    })
    v2 = client.post("/api/vehicles", json={"name": "Second Car", "model": "Hatch", "tank_capacity_l": 35.0})
    assert v2.status_code == 201
    v2_id = v2.get_json()["vehicle"]["id"]
    client.post("/api/refuels", json={
        "vehicle_id": v2_id, "event_time": "2026-12-01 09:00:00",
        "odometer_km": 100.0, "liters_actual": 20.0, "price_per_l": 100.0, "is_full_tank": True,
    })
    client.post("/api/refuels", json={
        "vehicle_id": v2_id, "event_time": "2026-12-10 09:00:00",
        "odometer_km": 300.0, "liters_actual": 10.0, "price_per_l": 100.0, "is_full_tank": True,
    })
    sm = client.get(f"/api/dashboard?vehicle_id={v2_id}").get_json()["smart"]
    assert sm["is_bluelink_vehicle"] is False
    assert sm["range_comparison"]["real_world_dte_km"] is None
    assert sm["range_comparison"]["remaining_liters_est"] is None
    assert sm["tracked_coverage_pct"] is None


def test_f04_recent_points_appends_newer_snapshot_fix(tmp_path, monkeypatch):
    ts, client = _wire_temp_app(tmp_path, monkeypatch)
    with ts._connect() as conn:
        conn.execute(
            "INSERT INTO location_points (location_time, lat, lon, point_source)"
            " VALUES ('2026-12-26 10:00:00', 19.07, 72.87, 'vehicle')"
        )
        conn.execute(
            "INSERT INTO telemetry_snapshots (vehicle_time, fetched_at, source, odometer_km, lat, lon, location_time)"
            " VALUES ('2026-12-26 11:00:00', '2026-12-26 11:00:00', 'cached', 1000.0, 19.12, 72.92, '2026-12-26 11:00:00')"
        )
    j = client.get("/api/dashboard").get_json()
    assert j["latest"]["location_time"] == "2026-12-26 11:00:00"
    assert j["recent_points"][-1]["location_time"] == "2026-12-26 11:00:00"
    assert j["recent_points"][-1]["lat"] == 19.12


def test_home_alerts_parking_and_vehicle_fix(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from time_utils import IST
    store, client = _wire_temp_app(tmp_path, monkeypatch)
    now = datetime.now(IST)

    def stamp(minutes):
        return (now - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")

    for age, km, pct in [(600, 500, 79), (90, 700, 70), (10, 700, 70)]:
        store.record_snapshot(dict(vehicle_time=stamp(age), fetched_at=stamp(age), source="cached",
                                   sleep_mode=int(age != 10), ignition1=0, doors_ok=True, all_locked=False,
                                   any_window_open=True, battery_12v_pct=pct, odometer_km=km))
    with store._connect() as db:
        db.execute("UPDATE telemetry_snapshots SET lat=14,lon=58,location_time=?", (stamp(90),))
        for age, source in [(3, "vehicle"), (1, "unknown"), (-90, "vehicle")]:
            db.execute("INSERT INTO location_points(location_time,lat,lon,point_source) VALUES (?,15,59,?)",
                       (stamp(age), source))
    data = client.get("/api/dashboard").get_json()
    assert data["latest"]["location_time"] == data["recent_points"][-1]["location_time"] == stamp(3)
    assert data["smart"]["parking"]["location_time"] == stamp(3)
    assert data["smart"]["parking"]["parked_since"] == stamp(90)
    assert data["analytics"]["parked_drain_pct"] == 0
    assert data["smart"]["battery_forecast"]["health_status"] == "Low charge"
    assert {"Window Open", "Parked Unlocked", "12V Battery Low"} <= {
        a["title"] for a in data["analytics"]["alerts"]}
    assert client.get("/api/dashboard?vehicle_id=999").status_code == 404


def test_home_year_and_net_cost(tmp_path, monkeypatch):
    from datetime import datetime
    from time_utils import IST
    store, client = _wire_temp_app(tmp_path, monkeypatch)
    year = datetime.now(IST).year

    def fill(day, odo):
        with store._connect() as db:
            db.execute("""INSERT INTO refuel_events(vehicle_id,event_time,odometer_km,full_tank,
                       liters_actual,price_per_l,cost_inr,source) VALUES (1,?,?,1,20,90,1800,'manual')""",
                       (day, odo))

    def annual():
        return client.get("/api/dashboard").get_json()["fuelio"]["year_in_review"]

    fill(f"{year-1}-11-01 00:00:00", 100)
    fill(f"{year-1}-12-01 00:00:00", 300)
    assert annual()["avg_kml"] is None
    assert annual()["odo_distance_km"] is None
    fill(f"{year}-01-01 00:00:00", 500)
    assert annual()["avg_kml"] is None
    fill(f"{year}-01-02 00:00:00", 800)
    assert annual()["avg_kml"] == 15
    assert annual()["odo_distance_km"] == 300
    assert client.post("/api/costs", json=dict(title="Income", vehicle_id=1, amount=100, is_income=True)).status_code == 201
    stats = client.get("/api/dashboard").get_json()["fuelio"]["stats"]
    assert stats["tco_per_km"] < stats["fuel_cost_per_km"]


def test_home_park_gap_and_prediction_quality():
    from smart_analytics import compute_smart_insights
    from telemetry_store import same_parking_session
    from datetime import datetime, timedelta
    from time_utils import IST
    now = datetime.now(IST)

    def day(n):
        return (now - timedelta(days=n)).strftime("%Y-%m-%d %H:%M:%S")

    parked = dict(activity="parked", vehicle_time=day(2), odometer_km=100)
    assert not same_parking_session(parked, dict(parked, vehicle_time=day(1)))
    dash = dict(latest=dict(vehicle_time=day(0), odometer_km=800, fuel_pct=50),
                fuelio=dict(stats=dict(weighted_avg_kml=10), refuels=[]))

    def estimate(days):
        dash["fuelio"]["refuels"] = [dict(event_time=day(n), odometer_km=400+i*200)
                                      for i, n in enumerate(days)]
        return compute_smart_insights(dash, [])["range_comparison"]["days_to_refuel"]

    assert estimate([600, 300]) is None
    assert estimate([20, 10]) > 0
    dash["latest"]["vehicle_time"] = day(3)
    assert estimate([20, 10]) is None
