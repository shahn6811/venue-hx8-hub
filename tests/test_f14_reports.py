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
