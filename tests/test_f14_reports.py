"""Comprehensive F-14 Report Center & Multi-Mode Calculator tests."""

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from reports import render_report_html
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def test_f14_ownership_value_validation_and_all_reports_render(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f14.db"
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
    client = hub_app.app.test_client()

    # Negative / non-numeric ownership values return 400 (not 500)
    assert client.post("/api/ownership-value", json={"purchase_price_inr": -1}).status_code == 400
    assert client.post("/api/ownership-value", json={"purchase_price_inr": "abc"}).status_code == 400
    assert client.post("/api/ownership-value", json={"purchase_price_inr": 1200000, "current_value_inr": 950000}).status_code == 200

    # All 8 catalog endpoints return 200; unknown kind returns 400
    assert client.get("/api/reports/generate/nope").status_code == 400
    for kind in ("sellers", "custom", "tco", "trips", "annual", "efficiency", "maintenance", "trips_csv"):
        r = client.get(f"/api/reports/generate/{kind}?vehicle_id=٣")
        assert r.status_code == 200, f"failed on {kind}"

    # Tyre table omits "None" and includes spare PSI; sellers 0% battery shows "0%" (not "—")
    html_sellers = render_report_html(
        "sellers",
        {
            "latest": {"odometer_km": 1200, "battery_12v_pct": 0},
            "fuelio": {"vehicles": [{"make": "Hyundai", "name": "Venue", "plate": "SECRET99"}], "stats": {}, "refuels": [], "costs": [], "trips": [], "reminders": []},
            "tyre_logs": [{"event_time": "2026-12-20", "event_type": "rotation", "fl_psi": None, "fr_psi": None, "rl_psi": None, "rr_psi": None, "spare_psi": 35}],
            "documents": [],
        },
        include_plate=False,
    )
    assert "SECRET99" not in html_sellers
    assert "None/None" not in html_sellers
    assert "Spare 35" in html_sellers
    assert ">0%<" in html_sellers
    # Invalid column list falls back cleanly instead of empty headers
    html_trips = render_report_html("trips", {"fuelio": {"vehicles": [{}], "trips": []}}, columns=["bogus"])
    assert "<th>Date</th>" in html_trips

    # Secondary vehicle seller report must NOT leak primary Bluelink odometer / battery
    html_v2 = render_report_html(
        "sellers",
        {
            "smart": {"is_bluelink_vehicle": False},
            "latest": {"odometer_km": 99999, "battery_12v_pct": 88},
            "fuelio": {"vehicles": [{"id": 1, "name": "Venue"}, {"id": 2, "name": "SecondCar"}], "stats": {}, "refuels": [], "costs": [], "trips": [], "reminders": []},
            "tyre_logs": [],
            "documents": [],
        },
        vehicle_id=2,
    )
    assert "99999" not in html_v2
    assert ">88%<" not in html_v2

    # trips_csv rejects inverted dates; filters by vehicle_id & date range; sanitizes formulas
    assert client.get("/api/reports/generate/trips_csv?start=2026-12-30&end=2026-12-01").status_code == 400
    assert client.post("/api/trips", json={
        "vehicle_id": 1, "start_time": "2026-10-05 09:00:00", "distance_km": 20.0, "title": "=SUM(A1)",
    }).status_code == 201
    assert client.post("/api/trips", json={
        "vehicle_id": 1, "start_time": "2026-12-10 09:00:00", "distance_km": 30.0, "title": "In Range",
    }).status_code == 201
    csv_text = client.get("/api/reports/generate/trips_csv?start=2026-12-01&end=2026-12-31&vehicle_id=1").get_data(as_text=True)
    assert "In Range" in csv_text
    assert "SUM(A1)" not in csv_text
    csv_all = client.get("/api/reports/generate/trips_csv?vehicle_id=1").get_data(as_text=True)
    assert "'=SUM(A1)" in csv_all

    # Refuels CSV filters strictly by vehicle_id
    assert client.post("/api/refuels", json={
        "vehicle_id": 1, "event_time": "2026-12-01 10:00:00",
        "odometer_km": 1000.0, "liters_actual": 20.0, "price_per_l": 100.0, "cost_inr": 2000.0, "station": "PumpV1",
    }).status_code == 201
    assert client.post("/api/refuels", json={
        "vehicle_id": 2, "event_time": "2026-12-02 10:00:00",
        "odometer_km": 2000.0, "liters_actual": 15.0, "price_per_l": 100.0, "cost_inr": 1500.0, "station": "PumpV2",
    }).status_code == 201
    ref_v2 = client.get("/api/export/csv/refuels?vehicle_id=2").get_data(as_text=True)
    assert "PumpV2" in ref_v2 and "PumpV1" not in ref_v2
