"""Phase 8 regression cases. Only synthetic local records."""
import io
from smart_features import parse_receipt_text

from unittest.mock import Mock

import pytest

import app as hub
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    path = tmp_path / "fixture.db"
    store = TelemetryStore(path)
    fuel = FuelioStore(path)
    db = DatabaseManager(path)
    for key, value in {"store": store, "fuelio": fuel, "db_mgr": db,
                       "vault": CarSuperAppStore(db)}.items():
        monkeypatch.setattr(hub, key, value)
    monkeypatch.setattr(hub.poller, "store", store)
    monkeypatch.setattr(hub.client, "fetch_telemetry", Mock(side_effect=AssertionError("No car calls")))
    yield db
    hub.client.fetch_telemetry.assert_not_called()


def purchase(day, **fields):
    return dict(dict(event_time=f"2025-03-{day:02d} 10:00:00", odometer_km=100 * day,
                     liters_actual=10, cost_inr=1000, full_tank=1, station="HPCL", fuel_type="Petrol"), **fields)


@pytest.mark.parametrize("full", [0, 1])
def test_volume_gap_and_recovery(sandbox, full):
    for row in [purchase(1), purchase(2, liters_actual=None, full_tank=full), purchase(3)]:
        hub.fuelio.save_refuel_full(row)
    stats = hub.fuelio.get_fuelio_payload()["stats"]
    assert stats["weighted_avg_kml"] is None and stats["fuel_cost_per_km"] is None
    hub.fuelio.save_refuel_full(purchase(4))
    assert hub.fuelio.get_fuelio_payload()["stats"]["weighted_avg_kml"] == 10


def test_unknown_spend_and_partial_grade(sandbox):
    for row in [purchase(1), purchase(2, odometer_km=150, liters_actual=5, cost_inr=None, full_tank=0),
                purchase(3, fuel_type="Premium")]:
        hub.fuelio.save_refuel_full(row)
    view = hub.fuelio.get_fuelio_payload()
    assert view["stats"]["weighted_avg_kml"] == 13.33
    assert view["stats"]["fuel_cost_per_km"] is None
    assert view["refuels"][0]["cycle_grade"] == "Petrol"
    assert view["refuels"][0]["cycle_stations"] == ["HPCL"]
    hub.fuelio.save_refuel_full(purchase(4, cost_inr=0))
    stats = hub.fuelio.get_fuelio_payload()["stats"]
    assert stats["priced_cycles"] == 1 and stats["fuel_cost_per_km"] == 0


@pytest.mark.parametrize("bad", [
    dict(odometer_km=50), dict(odometer_km=None), dict(vehicle_id=999),
    dict(price_per_l=150), dict(liters_actual=None, cost_inr=None, price_per_l=99),
    dict(lat=12), dict(fuel_before_pct=70, fuel_after_pct=40), dict(liters_actual=90),
    dict(event_time="2099-01-01 10:00:00"), dict(event_time="2025-03-02 10:00:00xx"),
])
def test_reject_bad_fill(sandbox, bad):
    hub.fuelio.save_refuel_full(purchase(1))
    assert hub.app.test_client().post("/api/refuels", json=purchase(2, **bad)).status_code == 400
    assert hub.fuelio.get_fuelio_payload()["stats"]["fill_count"] == 1


def test_state_and_revision(sandbox):
    c = hub.app.test_client()
    hub.fuelio.save_refuel_full(purchase(1))
    with sandbox.connect() as conn:
        conn.execute("INSERT INTO vehicles(id,name) VALUES(2,'Second')")
        conn.execute("UPDATE refuel_events SET source='auto', status='draft'")
    url = "/api/refuels/1"
    assert c.post(url+"/dismiss?revision=0").status_code == 200
    assert c.post(url+"/confirm", json=dict(edit_revision=0)).status_code == 409
    assert c.patch(url, json=dict(edit_revision=1)).status_code == 409
    hub.fuelio.save_refuel_full(purchase(2))
    url = "/api/refuels/2"
    assert c.post(url+"/confirm", json=dict(edit_revision=0)).status_code == 409
    assert c.patch(url, json=dict(vehicle_id=2, edit_revision=0)).status_code == 400
    assert c.patch(url, json=dict(notes="missing")).status_code == 409
    assert c.patch(url, json=dict(edit_revision=0, notes="new")).status_code == 200
    assert c.delete(url+"?revision=0").status_code == 409
    assert c.delete(url+"?revision=1").status_code == 200


def test_receipt_and_private_csv(sandbox):
    text = "Rate INR 100.00 Qty 10 L Total INR 1000.00 on 31/02/2025 12:31"
    parsed = parse_receipt_text(text)["parsed"]
    assert parsed["cost_inr"] == 1000 and parsed["event_time"] is None
    assert parse_receipt_text("Paid INR 500 on 01/03/2025")["parsed"]["event_time"] is None
    hub.fuelio.save_refuel_full(purchase(1, lat=12.3, lon=72.3, city="SampleTown", notes="Private note"))
    c = hub.app.test_client()
    url = "/api/export/csv/refuels?vehicle_id="
    assert c.get(url+"invalid").status_code == 400
    assert c.get(url+"999").status_code == 400
    plain, masked = c.get(url+"1").data, c.get(url+"1&private=1").data
    for value in [b"HPCL", b"SampleTown", b"Private note", b"12.3"]:
        assert value in plain and value not in masked
    res = c.patch("/api/refuels/1", data={"lat":"", "lon":"", "edit_revision":"0",
                  "file":(io.BytesIO(bytes.fromhex("ffd8ff")+b"fixture"),"a.jpg")})
    assert res.status_code == 200 and res.json["refuel"]["lat"] is None


def test_import_preview_isolation_and_duplicates(sandbox):
    with sandbox.connect() as conn:
        conn.execute("INSERT INTO vehicles(id,name) VALUES(2,'Second')")
    c = hub.app.test_client()
    url = "/api/fuelio/import"
    history = "## Log\nDate,Odo (km),Fuel (l),Price,Full\n2025-01-01 10:00,100,10,1000,1\n"
    for invalid in ["date,litres", history*2, history.replace(",100,", ",oops,"),
                    history.replace(",10,", ",-10,"), history+"2025-02-01 10:00,10,10,1000,1\n"]:
        assert c.post(url, json=dict(vehicle_id=2, csv_text=invalid)).status_code == 400
    for vid in [1,2]:
        data = dict(vehicle_id=vid, csv_text="## Vehicle\nName\nUnwanted\n"+history)
        assert c.post(url+"?preview=1", json=data).json["counts"]["refuels_imported"] == 1
        assert hub.fuelio.get_fuelio_payload(vehicle_id=vid)["stats"]["fill_count"] == 0
        assert c.post(url, json=data).json["counts"]["refuels_imported"] == 1
        assert c.post(url, json=data).json["counts"]["duplicates"] == 1
    with sandbox.connect() as conn:
        assert conn.execute("SELECT name FROM vehicles WHERE id=2").fetchone()[0] == "Second"


def test_suggestions_ignore_future_duplicate_and_other_car(sandbox):
    with sandbox.connect() as conn:
        conn.execute("INSERT INTO vehicles(id,name) VALUES(2,'Second')")
    hub.fuelio.save_refuel_full(purchase(1, vehicle_id=2, lat=12, lon=72))
    hub.fuelio.save_refuel_full(purchase(2, station=None))
    with sandbox.connect() as conn:
        for day, km in [("2025-03-02",200),("2025-03-03",300),("2099-03-03",400)]:
            for clock, level in [("09:55:00",20),("10:00:00",80)]:
                stamp = day + " " + clock
                conn.execute("""INSERT INTO telemetry_snapshots
                    (vehicle_time,fetched_at,source,fuel_pct,odometer_km,lat,lon,location_time)
                    VALUES(?,?,'cached',?,?,12,72,?)""",(stamp,stamp,level,km,stamp))
    hub.store._detect_refuels_locked()
    hub.store._detect_refuels_locked()
    drafts = hub.fuelio.get_fuelio_payload()["draft_refuels"]
    assert len(drafts) == 1 and drafts[0]["odometer_km"] == 300 and not drafts[0]["station"]
