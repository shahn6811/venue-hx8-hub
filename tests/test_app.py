import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import zipfile

import pytest

ROOT = Path(__file__).resolve().parent.parent
REQUIRES_SEED = pytest.mark.skipif(
    not (ROOT / "data" / "fuelio_import_seed.csv").exists(),
    reason="Requires gitignored local data/fuelio_import_seed.csv",
)
sys.path.insert(0, str(ROOT))

from bluelink_client import _sanitize
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


@pytest.fixture(autouse=True)
def _restore_data_dir():
    orig_dir = os.environ.get("TELEMETRY_DATA_DIR")
    yield
    if os.environ.get("TELEMETRY_DATA_DIR") != orig_dir and orig_dir is not None:
        import importlib
        os.environ["TELEMETRY_DATA_DIR"] = orig_dir
        if "config" in sys.modules:
            importlib.reload(sys.modules["config"])
        if "app" in sys.modules:
            importlib.reload(sys.modules["app"])


@pytest.fixture()
def temp_env(tmp_path):
    db_path = tmp_path / "telemetry.db"
    json_mirror = tmp_path / "mirror.json"
    seed_csv = ROOT / "data" / "fuelio_import_seed.csv"
    tstore = TelemetryStore(db_path, json_mirror)
    fstore = FuelioStore(db_path, seed_csv_path=seed_csv)
    dbm = DatabaseManager(db_path)
    vault = CarSuperAppStore(dbm)
    yield tmp_path, db_path, tstore, fstore, dbm, vault


@REQUIRES_SEED
def test_fuelio_exact_math_and_idempotent_reimport(temp_env):
    _, _, _, fstore, _, _ = temp_env
    payload = fstore.get_fuelio_payload()
    assert payload["stats"]["fill_count"] == 11
    fuelio_trips = [t for t in payload["trips"] if t["source"] == "fuelio"]
    assert len(fuelio_trips) == 30
    assert payload["stats"]["weighted_avg_kml"] == pytest.approx(9.17, abs=0.01)

    badges = {r["event_time"][:10]: r["status_badge"] for r in payload["refuels"]}
    assert badges["2026-12-01"] == "missed_prev"
    assert badges["2026-12-14"] == "first_full_after_missed"
    assert badges["2026-11-16"] == "partial"

    # Re-importing the exact same CSV creates ZERO duplicates
    csv_text = (ROOT / "data" / "fuelio_import_seed.csv").read_text(encoding="utf-8")
    res = fstore.import_fuelio_csv(csv_text)
    assert res["refuels_imported"] == 0
    assert res["trips_imported"] == 0


def test_fuel_slosh_smoothing_merge_and_gap_recovery(temp_env):
    _, _, tstore, _, _, _ = temp_env
    tstore.update_settings({"merge_stop_gap_min": 6, "journey_gap_min": 20})

    samples = [
        ("2026-12-25 10:00:00", 100.0, 84, 1, 30.0),
        ("2026-12-25 10:01:00", 100.6, 85, 1, 35.0),
        ("2026-12-25 10:02:00", 101.2, 84, 1, 32.0),
        ("2026-12-25 10:03:00", 101.5, 84, 0, 0.0),  # 3-min quick stop
        ("2026-12-25 10:06:00", 102.0, 84, 1, 25.0),
        ("2026-12-25 10:08:00", 103.0, 83, 0, 0.0),
        ("2026-12-26 10:00:00", 125.0, 79, 0, 0.0),  # PC was off (+22 km)
    ]
    for ts, odo, fuel, ign, spd in samples:
        tstore.record_snapshot({
            "vehicle_time": ts, "fetched_at": ts, "source": "cached",
            "odometer_km": odo, "fuel_pct": fuel, "range_km": 400,
            "battery_12v_pct": 85, "sleep_mode": 0 if ign else 1,
            "ignition1": ign, "wheel_speed_kmh": spd, "doors_ok": True,
        })

    dash = tstore.get_dashboard_payload(limit_snapshots=100)
    # 3-sample median removes single-point 85% slosh spike
    s_map = {s["vehicle_time"]: s for s in dash["snapshots"]}
    assert s_map["2026-12-25 10:01:00"]["fuel_pct"] == 85
    assert s_map["2026-12-25 10:01:00"]["fuel_pct_smoothed"] == 84

    # Gap-bridge recovery captures the +22 km drive while PC was off
    statuses = [j["status"] for j in dash["journeys"]]
    assert "recovered" in statuses
    rec = next(j for j in dash["journeys"] if j["status"] == "recovered")
    assert rec["distance_km"] == pytest.approx(22.0, abs=0.1)


def test_soft_delete_and_trash_restore(temp_env):
    _, _, _, fstore, dbm, vault = temp_env
    c = fstore.save_cost({"title": "Fastag Recharge", "category_id": 7, "amount": 500})
    assert len(fstore.get_fuelio_payload()["costs"]) == 1
    assert fstore.delete_cost(c["id"]) is True
    assert len(fstore.get_fuelio_payload()["costs"]) == 0

    trash = dbm.list_trash()
    assert any(it["table"] == "costs" and it["id"] == c["id"] for it in trash)
    assert dbm.restore_item("costs", c["id"]) is True
    assert len(fstore.get_fuelio_payload()["costs"]) == 1

    # Documents & tyres soft delete
    d = vault.save_document({"title": "PUC Cert", "doc_type": "PUC", "expiry_date": "2027-01-05"})
    assert len(vault.list_documents()) == 1
    assert vault.soft_delete_document(d["id"]) is True
    assert len(vault.list_documents()) == 0
    assert dbm.restore_item("documents", d["id"]) is True
    assert len(vault.list_documents()) == 1


@REQUIRES_SEED
def test_vault_tyres_obd_and_timeline(temp_env):
    _, _, _, fstore, _, vault = temp_env
    tl = vault.save_tyre_log({"event_type": "rotation", "odometer_km": 3340, "fl_psi": 33, "fr_psi": 33, "rl_psi": 32, "rr_psi": 32})
    assert tl["fl_psi"] == 33
    obd = vault.record_obd_sample({"rpm": 1450, "speed_kmh": 48, "coolant_c": 88, "voltage_v": 14.1})
    assert obd["ok"] is True
    assert vault.get_obd_summary()["latest"]["coolant_c"] == 88

    f = fstore.get_fuelio_payload()
    tline = vault.build_timeline(
        trips=f["trips"], refuels=f["refuels"], costs=f["costs"],
        events=[], documents=vault.list_documents(), tyre_logs=vault.list_tyre_logs(),
        group_by="day", kind_filter="all", offset=0, limit=30,
    )
    assert tline["total"] >= 42
    assert len(tline["groups"]) > 0


def test_zip_backup_verify_and_restore(temp_env):
    tmp_path, db_path, _, fstore, dbm, _ = temp_env
    fstore.save_cost({"title": "Insurance", "category_id": 3, "amount": 18000})
    zip_path = tmp_path / "full.zip"
    dbm.build_full_zip_backup(zip_path)
    assert zip_path.exists()

    # Validate tampered checksum is rejected
    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(bad_zip, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "manifest.json":
                m = json.loads(data.decode("utf-8"))
                m["sha256"]["telemetry.db"] = "0" * 64
                data = json.dumps(m).encode("utf-8")
            zout.writestr(item, data)
    with pytest.raises(ValueError, match="Checksum mismatch"):
        dbm.verify_and_restore_zip(bad_zip)

    # Valid restore succeeds cleanly
    res = dbm.verify_and_restore_zip(zip_path)
    assert res["ok"] is True


def test_privacy_sanitization():
    dirty = {
        "vin": "TESTVIN0000000001",
        "access_token": "secret-tok",
        "Password": "pw",
        "nested": {"vinId": "TESTVIN0000000001", "FuelLevel": 82},
    }
    clean = _sanitize(dirty)
    txt = json.dumps(clean)
    assert "TESTVIN" not in txt
    assert "secret-tok" not in txt
    assert '"FuelLevel": 82' in txt


@REQUIRES_SEED
def test_flask_api_contracts_and_pwa():
    os.environ["VENUE_DISABLE_POLLER"] = "1"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        os.environ["TELEMETRY_DATA_DIR"] = td
        shutil.copy2(ROOT / "data" / "fuelio_import_seed.csv", Path(td) / "fuelio_import_seed.csv")
        import importlib
        import config
        import app as app_mod
        importlib.reload(config)
        importlib.reload(app_mod)
        client = app_mod.app.test_client()

        assert client.get("/").status_code == 200
        assert client.get("/manifest.webmanifest").status_code == 200
        sw = client.get("/sw.js")
        assert sw.status_code == 200
        assert sw.headers.get("Service-Worker-Allowed") == "/"

        h = client.get("/api/health")
        assert h.status_code == 200
        assert h.get_json()["ok"] is True

        assert client.get("/api/summary").status_code == 200
        assert client.get("/api/timeline?group_by=day&limit=20").status_code == 200
        assert client.get("/api/snapshots?limit=20&offset=0").status_code == 200
        assert client.get("/api/search?q=nayara").status_code == 200
        assert client.get("/api/trash").status_code == 200
        assert client.get("/api/documents").status_code == 200
        assert client.get("/api/tyres").status_code == 200
        assert client.get("/api/obd").status_code == 200

        gz = client.get("/api/dashboard", headers={"Accept-Encoding": "gzip"})
        assert gz.status_code == 200
        assert gz.headers.get("Content-Encoding") == "gzip"
        assert "Accept-Encoding" in gz.headers.get("Vary", "")

        # CSRF protection blocks cross-site mutations
        csrf = client.post(
            "/api/poll",
            json={"force": True},
            headers={"Origin": "https://evil.example"},
        )
        assert csrf.status_code == 403

        # Query validation returns 400 (never 500)
        assert client.get("/api/snapshots?limit=abc").status_code == 400
        assert client.post("/api/geocode", json={"lat": 999, "lon": 77}).status_code == 400

        # Missing ID updates return 404 (never 500)
        assert client.patch("/api/costs/999999", json={"title": "Missing", "amount": 10}).status_code == 404
        assert client.patch("/api/reminders/999999", json={"title": "Missing"}).status_code == 404
        assert client.patch("/api/vehicles/999999", json={"name": "Missing"}).status_code == 404

        # Spoofed PDF upload rejected by magic-byte check
        bad_pdf = (io.BytesIO(b"<html><script>alert(1)</script></html>"), "receipt.pdf")
        up = client.post("/api/documents", data={"title": "Fake", "doc_type": "Other", "file": bad_pdf}, content_type="multipart/form-data")
        assert up.status_code == 400


def test_shared_lock_busy_timeout_and_trash_count(temp_env):
    from db_manager import get_db_lock
    _, db_path, tstore, fstore, dbm, vault = temp_env
    assert tstore._lock is fstore._lock is dbm._lock is vault._lock is get_db_lock(db_path)
    with tstore._connect() as c1, fstore._connect() as c2:
        assert c1.execute("PRAGMA busy_timeout").fetchone()[0] >= 15000
        assert c2.execute("PRAGMA busy_timeout").fetchone()[0] >= 15000
        assert c1.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    assert dbm.count_trash() == 0
    c = fstore.save_cost({"title": "Parking", "category_id": 5, "amount": 50})
    fstore.delete_cost(c["id"])
    assert dbm.count_trash() == 1


def test_soft_deleted_refuel_excluded_and_csv_sanitized(temp_env):
    _, _, tstore, fstore, dbm, _ = temp_env
    r = fstore.save_refuel_full({"odometer_km": 9999, "liters_actual": 20, "cost_inr": 2000, "station": "=CMD|test"})
    assert "'=CMD|test" in tstore.export_csv("refuels")
    assert tstore.delete_refuel(r["id"]) is True
    dash = tstore.get_dashboard_payload()
    assert all(x["id"] != r["id"] for x in dash["refuels"])
    import csv, io
    csv_rows = list(csv.DictReader(io.StringIO(tstore.export_csv("refuels"))))
    assert all(row["id"] != str(r["id"]) and row["odometer_km"] != "9999.0" for row in csv_rows)
    assert dbm.restore_item("refuel_events", r["id"]) is True
    assert any(x["id"] == r["id"] for x in tstore.get_dashboard_payload()["refuels"])


def test_journey_ids_and_notes_preserved_on_rebuild(temp_env):
    _, _, tstore, _, _, _ = temp_env
    for ts, odo, spd in (
        ("2026-12-25 10:00:00", 100.0, 25.0),
        ("2026-12-25 10:02:00", 101.0, 35.0),
    ):
        tstore.record_snapshot({
            "vehicle_time": ts, "fetched_at": ts, "source": "cached",
            "odometer_km": odo, "fuel_pct": 80, "range_km": 400,
            "battery_12v_pct": 86, "sleep_mode": 0, "ignition1": 1,
            "wheel_speed_kmh": spd, "doors_ok": True,
        })
    j1 = tstore.get_dashboard_payload()["journeys"][0]
    tstore.update_journey_meta(j1["id"], "Morning Commute", "Kept across poll")
    tstore.record_snapshot({
        "vehicle_time": "2026-12-25 10:04:00", "fetched_at": "2026-12-25 10:04:00", "source": "cached",
        "odometer_km": 102.2, "fuel_pct": 79, "range_km": 395,
        "battery_12v_pct": 86, "sleep_mode": 0, "ignition1": 1,
        "wheel_speed_kmh": 30.0, "doors_ok": True,
    })
    j2 = tstore.get_dashboard_payload()["journeys"][0]
    assert j2["id"] == j1["id"]
    assert j2["label"] == "Morning Commute"
    assert j2["notes"] == "Kept across poll"


def test_backup_requires_manifest_and_verifies_uploads(temp_env):
    tmp_path, _, _, _, dbm, _ = temp_env
    att = dbm.uploads_dir / "receipt.txt"
    att.write_text("original", encoding="utf-8")
    zip_path = tmp_path / "good.zip"
    dbm.build_full_zip_backup(zip_path)

    # Strip manifest.json -> must reject
    no_man = tmp_path / "noman.zip"
    with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(no_man, "w") as zout:
        for item in zin.infolist():
            if item.filename != "manifest.json":
                zout.writestr(item, zin.read(item.filename))
    with pytest.raises(ValueError, match="manifest"):
        dbm.verify_and_restore_zip(no_man)

    # Tamper upload file inside ZIP -> must reject
    bad_att = tmp_path / "badatt.zip"
    with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(bad_att, "w") as zout:
        for item in zin.infolist():
            data = b"TAMPERED" if item.filename == "uploads/receipt.txt" else zin.read(item.filename)
            zout.writestr(item, data)
    with pytest.raises(ValueError, match="Checksum mismatch"):
        dbm.verify_and_restore_zip(bad_att)


@REQUIRES_SEED
def test_refuel_validation_weekly_yir_and_smart_budget(temp_env):
    from datetime import datetime
    from unittest.mock import patch
    from smart_analytics import compute_smart_insights, IST

    _, _, _, fstore, _, _ = temp_env
    with pytest.raises(ValueError, match="discount"):
        fstore.save_refuel_full({"odometer_km": 5000, "liters_actual": 10, "cost_inr": 1000, "discount": 1500})
    with pytest.raises(ValueError, match="non-negative"):
        fstore.save_refuel_full({"odometer_km": -5, "liters_actual": 10, "cost_inr": 1000})

    p = fstore.get_fuelio_payload()
    assert sum(w["duration_min"] for w in p["trends"]["weekly_trips"]) == pytest.approx(p["stats"]["all_trips_min"], abs=0.5)
    # 25689.54 (includes 2026-11-16 partial fill ₹2000!) / 2230.0 km = ₹11.52/km
    assert p["stats"]["fuel_cost_per_km"] == pytest.approx(11.52, abs=0.01)

    # Test leap-year & lump-sum other_cost budget projection + smoothed fuel % + dynamic truth matrix
    fake_dash = {
        "active_vehicle_id": 2,
        "latest": {"fuel_pct": 77, "fuel_pct_smoothed": 78, "range_km": 400, "odometer_km": 5000, "vehicle_time": "2028-02-10 10:00:00"},
        "snapshots": [],
        "events": [],
        "settings": {"tank_capacity_l": 45.0},
        "analytics": {"maintenance": []},
        "fuelio": {
            "vehicles": [{"id": 2, "tank_capacity_l": 60.0}],
            "stats": {"weighted_avg_kml": 12.5, "fill_count": 2},
            "refuels": [],
            "trips": [],
            "visited_stations": [],
            "trends": {"monthly": [{"month": "2028-02", "fuel_spend": 10000.0, "other_cost": 20000.0}]},
        },
    }
    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2028, 2, 10, 12, 0, 0, tzinfo=tz or IST)

    with patch("smart_analytics.datetime", _FakeDT):
        sm = compute_smart_insights(fake_dash, [], monthly_budget_inr=30000.0)
    assert sm["range_comparison"]["remaining_liters_est"] == pytest.approx(46.8, abs=0.1)
    assert sm["budget"]["projected_inr"] == pytest.approx(49000.0, abs=0.1)  # (10000/10)*29 + 20000
    est_row = next(r for r in sm["fetch_audit"]["truth_matrix"] if r["source"] == "EST")
    assert "60 L" in est_row["detail"] and "12.50 km/L" in est_row["detail"]


def test_bluelink_no_double_wake_and_circuit_breaker():
    from unittest.mock import MagicMock, patch
    from hyundai_kia_connect_api.exceptions import AuthenticationError
    import bluelink_client as bc

    cli = bc.BluelinkClient()
    vm = MagicMock()
    vm.vehicles = {"primary": MagicMock(id="primary")}
    vm.force_refresh_vehicle_state.side_effect = TimeoutError("read timeout")
    with patch.object(cli, "_ensure_vm", return_value=vm):
        with pytest.raises(RuntimeError, match="NOT auto-retrying"):
            cli.fetch_telemetry(force=True)
    assert vm.force_refresh_vehicle_state.call_count == 1

    vm2 = MagicMock()
    vm2.vehicles = {"primary": MagicMock(id="primary")}
    vm2.update_vehicle_with_cached_state.side_effect = AuthenticationError("bad token")
    with patch.object(cli, "_ensure_vm", return_value=vm2):
        for _ in range(3):
            with pytest.raises(RuntimeError):
                cli.fetch_telemetry(force=False)
        with pytest.raises(RuntimeError, match="circuit breaker"):
            cli.fetch_official_trips()
    assert vm2.update_month_trip_info.call_count == 0


def test_logger_redacts_general_vin_and_weather_handles_iso_t():
    import logging
    from unittest.mock import patch
    from logger_setup import _SecretRedactionFilter
    import external_apis

    rec = logging.LogRecord("t", logging.INFO, "", 0, "VIN KMHXX00XX00000001 token=abc123 ts=20261225120000123", (), None)
    _SecretRedactionFilter().filter(rec)
    assert "KMHXX" not in rec.msg
    assert "abc123" not in rec.msg
    assert "20261225120000123" in rec.msg

    seen_urls = []
    def _fake_get(url, timeout=10.0, cache_ttl_s=0):
        seen_urls.append(url)
        return {"hourly": {"temperature_2m": [22.5] * 24, "weather_code": [1] * 24}}
    with patch.object(external_apis, "_http_get_json", side_effect=_fake_get):
        external_apis.fetch_weather(28.6, 77.2, "2026-12-01T14:30")
    assert seen_urls[0].startswith("https://archive-api.open-meteo.com/v1/archive?")


def test_poller_respects_auto_poll_disabled(temp_env):
    from unittest.mock import MagicMock
    from poller import AdaptivePoller
    import time as _t

    _, _, tstore, _, _, _ = temp_env
    tstore.update_settings({"auto_poll_enabled": False})
    cli = MagicMock()
    p = AdaptivePoller(cli, tstore)
    p.start()
    _t.sleep(0.25)
    p.stop(join_timeout=2.0)
    assert cli.fetch_telemetry.call_count == 0


def test_auto_refuel_draft_isolation_and_station_match(temp_env):
    _, _, tstore, fstore, _, _ = temp_env
    # Seed a known station near 28.6139, 77.2090 via confirmed fill-up
    fstore.save_refuel_full({
        "event_time": "2026-12-20 10:00:00", "odometer_km": 3250, "liters_actual": 20.0,
        "cost_inr": 2000.0, "station": "HP Test Station", "lat": 28.6140, "lon": 77.2091,
    })
    base_fuel = fstore.get_fuelio_payload()
    base_count = base_fuel["stats"]["fill_count"]
    base_spend = base_fuel["stats"]["total_fuel_spend"]

    # Record pre-refuel and post-refuel snapshots (+45% jump at ~15m from station)
    tstore.record_snapshot({
        "vehicle_time": "2026-12-25 11:00:00", "fetched_at": "2026-12-25 11:00:00", "source": "cached",
        "odometer_km": 3400.0, "fuel_pct": 30, "range_km": 170,
        "battery_12v_pct": 85, "sleep_mode": 1, "ignition1": 0, "doors_ok": True,
        "location": {"lat": 28.6139, "lon": 77.2090, "location_time": "2026-12-25 11:00:00"},
    })
    tstore.record_snapshot({
        "vehicle_time": "2026-12-25 11:10:00", "fetched_at": "2026-12-25 11:10:00", "source": "cached",
        "odometer_km": 3400.2, "fuel_pct": 75, "range_km": 465,
        "battery_12v_pct": 85, "sleep_mode": 1, "ignition1": 0, "doors_ok": True,
        "location": {"lat": 28.6139, "lon": 77.2090, "location_time": "2026-12-25 11:10:00"},
    })

    # Draft must be isolated from confirmed stats & CSV exports
    after = fstore.get_fuelio_payload()
    assert after["stats"]["fill_count"] == base_count
    assert after["stats"]["total_fuel_spend"] == pytest.approx(base_spend, abs=0.01)
    assert len(after["draft_refuels"]) == 1
    draft = after["draft_refuels"][0]
    assert draft["station"] == "HP Test Station"
    assert draft["range_before_km"] == 170
    assert draft["range_after_km"] == 465
    assert "3400.2" not in tstore.export_csv("refuels")

    # Dismiss moves draft out of active list without affecting confirmed fills
    assert fstore.dismiss_draft_refuel(draft["id"]) is True
    assert len(fstore.get_fuelio_payload()["draft_refuels"]) == 0


@REQUIRES_SEED
def test_tco_alignment_grade_tie_and_seed_reminders(temp_env):
    from smart_analytics import compute_smart_insights
    _, _, _, fstore, _, _ = temp_env
    f = fstore.get_fuelio_payload()
    assert f["stats"]["total_other_expense"] == 0
    assert f["stats"]["tco_per_km"] == pytest.approx(f["stats"]["fuel_cost_per_km"], abs=0.01)

    sm = compute_smart_insights(
        {"latest": {"odometer_km": 3368.9, "fuel_pct": 78, "range_km": 473, "vehicle_time": "2026-12-25 18:00:00"},
         "snapshots": [], "events": [], "settings": {"tank_capacity_l": 45.0},
         "analytics": {"maintenance": []}, "fuelio": f},
        [],
    )
    by_grade = {g["fuel_type"]: g["sample_status"] for g in sm["grade_comparison"]}
    assert by_grade["Petrol 95"] == "winner"
    assert by_grade["Petrol 91"] == "higher"
    assert by_grade["95 E20"] == "insufficient"

    added1 = fstore.seed_default_reminders(vehicle_id=1, current_odo_km=3368.9)
    added2 = fstore.seed_default_reminders(vehicle_id=1, current_odo_km=3368.9)
    assert added1 >= 4
    assert added2 == 0


def test_notifier_quiet_hours_and_cooldown():
    from datetime import datetime
    from unittest.mock import patch
    import notifier

    meta = {}
    ev = notifier.CarAlertEvaluator(lambda k, d=None: meta.get(k, d), lambda k, v: meta.__setitem__(k, v))
    quiet_dt = datetime(2026, 12, 25, 23, 30, 0, tzinfo=notifier.IST)
    day_dt = datetime(2026, 12, 26, 10, 0, 0, tzinfo=notifier.IST)
    draft = [{"id": 7, "fuel_before_pct": 30, "fuel_after_pct": 75, "odometer_km": 3400}]

    with patch.object(notifier, "is_configured", return_value=True), \
         patch.object(notifier, "send_notification", return_value={"ok": True, "sent_via": ["webhook"]}) as mock_send:
        # Quiet hours suppress non-critical info alert
        sent_q = ev.evaluate(None, {}, draft, [], quiet_hours=True, now=quiet_dt)
        assert sent_q == []
        # Critical unlocked-away alert fires EVEN during quiet hours
        sent_c = ev.evaluate(
            {"sleep_mode": 1, "all_locked": False, "doors_ok": False, "vehicle_time": "2026-12-25 23:25:00"},
            {"parking": {"away_from_saved": True}}, [], [], quiet_hours=True, now=quiet_dt,
        )
        assert len(sent_c) == 1 and sent_c[0]["priority"] == "critical"
        # Same alert inside cooldown does NOT fire again
        sent_c2 = ev.evaluate(
            {"sleep_mode": 1, "all_locked": False, "doors_ok": False, "vehicle_time": "2026-12-25 23:29:00"},
            {"parking": {"away_from_saved": True}}, [], [], quiet_hours=True, now=quiet_dt,
        )
        assert sent_c2 == []
        # During daytime, draft alert fires once
        sent_d1 = ev.evaluate(None, {}, draft, [], quiet_hours=True, now=day_dt)
        sent_d2 = ev.evaluate(None, {}, draft, [], quiet_hours=True, now=day_dt)
        assert len(sent_d1) == 1 and sent_d2 == []
        assert mock_send.call_count == 2


@REQUIRES_SEED
def test_v33_api_confirm_multipart_vehicle_edit_and_purge():
    os.environ["VENUE_DISABLE_POLLER"] = "1"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        os.environ["TELEMETRY_DATA_DIR"] = td
        shutil.copy2(ROOT / "data" / "fuelio_import_seed.csv", Path(td) / "fuelio_import_seed.csv")
        import importlib
        import config
        import app as app_mod
        importlib.reload(config)
        importlib.reload(app_mod)
        client = app_mod.app.test_client()

        # Draft confirm with atomic PNG receipt upload (valid 1x1 PNG header)
        png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
            b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        app_mod.store.record_snapshot({
            "vehicle_time": "2026-12-25 12:00:00", "fetched_at": "2026-12-25 12:00:00", "source": "cached",
            "odometer_km": 3500.0, "fuel_pct": 25, "range_km": 140,
            "battery_12v_pct": 85, "sleep_mode": 1, "ignition1": 0, "doors_ok": True,
        })
        app_mod.store.record_snapshot({
            "vehicle_time": "2026-12-25 12:05:00", "fetched_at": "2026-12-25 12:05:00", "source": "cached",
            "odometer_km": 3500.1, "fuel_pct": 80, "range_km": 480,
            "battery_12v_pct": 85, "sleep_mode": 1, "ignition1": 0, "doors_ok": True,
        })
        dash0 = client.get("/api/dashboard").get_json()
        draft_id = dash0["fuelio"]["draft_refuels"][0]["id"]
        resp = client.post(
            f"/api/refuels/{draft_id}/confirm",
            data={
                "edit_revision": "0", "odometer_km": "3500.1", "liters_actual": "25.0", "cost_inr": "2550",
                "fuel_type": "95 E20", "full_tank": "1",
                "file": (io.BytesIO(png_bytes), "receipt.png"),
            },
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200
        rj = resp.get_json()
        assert len(rj["dashboard"]["fuelio"]["draft_refuels"]) == 0
        confirmed = next(x for x in rj["dashboard"]["fuelio"]["refuels"] if x["id"] == draft_id)
        assert len(confirmed["attachments"]) == 1

        # Vehicle PATCH update
        vp = client.patch("/api/vehicles/1", json={"name": "Venue HX8", "make": "Hyundai", "model": "HX8 Turbo", "year": 2026, "tank_capacity_l": 45})
        assert vp.status_code == 200
        assert vp.get_json()["vehicle"]["model"] == "HX8 Turbo"

        # Seed defaults endpoint
        sr = client.post("/api/reminders/seed-defaults", json={"vehicle_id": 1})
        assert sr.status_code == 200 and sr.get_json()["added"] >= 4

        # Unconfigured notifications/test cleanly returns 400
        nt = client.post("/api/notifications/test")
        assert nt.status_code in (200, 400, 502)

        # Trash purge permanently removes soft-deleted cost
        cr = client.post("/api/costs", json={"title": "Temp Toll", "category_id": 7, "amount": 100})
        cid = cr.get_json()["cost"]["id"]
        assert client.delete(f"/api/costs/{cid}").status_code == 200
        pg = client.post("/api/trash/purge", json={"table": "costs", "id": cid})
        assert pg.status_code == 200
        assert all(it["id"] != cid for it in pg.get_json()["trash"])


@REQUIRES_SEED
def test_time_utils_version_and_offline_vendor_bundle():
    import time_utils
    import config

    assert config.APP_VERSION == "3.3.0"
    assert time_utils.parse_dt("2026-12-25 14:30") is not None
    assert time_utils.parse_dt("2026-12-25T14:30:05") is not None
    assert time_utils.parse_dt("2026-12-25") is not None
    assert time_utils.parse_dt("2026-12-25 14:30:00").utcoffset().total_seconds() == 5.5 * 3600
    assert time_utils.parse_dt("") is None

    os.environ["VENUE_DISABLE_POLLER"] = "1"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        os.environ["TELEMETRY_DATA_DIR"] = td
        shutil.copy2(ROOT / "data" / "fuelio_import_seed.csv", Path(td) / "fuelio_import_seed.csv")
        import importlib
        import app as app_mod
        importlib.reload(config)
        importlib.reload(app_mod)
        client = app_mod.app.test_client()

        health = client.get("/api/health").get_json()
        assert health["version"] == "3.3.0"
        assert "notifier_configured" in health
        assert "backup_copy_configured" in health

        html = client.get("/").get_data(as_text=True)
        for bad in ("cdn.tailwindcss.com", "cdn.jsdelivr.net", "unpkg.com", "fonts.googleapis.com", "fonts.gstatic.com"):
            assert bad not in html
        assert "/static/css/tailwind.built.css" in html
        assert "/static/vendor/chart.umd.min.js" in html
        assert "/static/vendor/leaflet.js" in html
        assert "/static/vendor/fonts/fonts.css" in html
        assert "v3.3.0" in html

        assert client.get("/phone-gps").status_code == 302
        app_mod.store.set_runtime_meta("feature_flags", {"hybrid_gps": True})
        gps_html = client.get("/phone-gps").get_data(as_text=True)
        assert "cdn.tailwindcss.com" not in gps_html
        assert "/static/css/tailwind.built.css" in gps_html
        assert "no-cache" in client.get("/").headers.get("Cache-Control", "")


def test_bluelink_resmsg_keyerror_retries_cached_only():
    from unittest.mock import MagicMock, patch
    import bluelink_client as bc

    cli = bc.BluelinkClient()
    vm_bad = MagicMock()
    vm_bad.vehicles = {"primary": MagicMock(id="primary")}
    vm_bad.update_vehicle_with_cached_state.side_effect = KeyError("resMsg")
    vm_bad.force_refresh_vehicle_state.side_effect = KeyError("resMsg")

    # Cached fetch retries once with a fresh session, then gives a readable error
    with patch.object(cli, "_ensure_vm", return_value=vm_bad):
        with pytest.raises(RuntimeError, match="incomplete response"):
            cli.fetch_telemetry(force=False)
    assert vm_bad.update_vehicle_with_cached_state.call_count == 2

    # Force wake NEVER retries on KeyError('resMsg')
    with patch.object(cli, "_ensure_vm", return_value=vm_bad):
        with pytest.raises(RuntimeError, match="NOT auto-retrying"):
            cli.fetch_telemetry(force=True)
    assert vm_bad.force_refresh_vehicle_state.call_count == 1


@REQUIRES_SEED
def test_turso_adapter_and_passcode_auth_gate():
    import sqlite3
    from unittest.mock import MagicMock, patch
    import turso_adapter as ta

    assert ta._normalize_turso_url("libsql://my-db.turso.io/") == "https://my-db.turso.io/v2/pipeline"
    stmts = ta._split_sql_statements("CREATE TABLE t(a TEXT DEFAULT 'x;y'); INSERT INTO t VALUES ('a'); -- end")
    assert len(stmts) == 2

    conn = ta.TursoConnection("libsql://demo.turso.io", "tok")
    ok_resp = MagicMock(status_code=200, ok=True)
    ok_resp.json.return_value = {
        "results": [{
            "type": "ok",
            "response": {
                "type": "execute",
                "result": {
                    "cols": [{"name": "id"}, {"name": "name"}],
                    "rows": [[{"type": "integer", "value": "7"}, {"type": "text", "value": "Venue"}]],
                    "affected_row_count": 0,
                    "last_insert_rowid": None,
                },
            },
        }]
    }
    with patch.object(conn._session, "post", return_value=ok_resp):
        row = conn.execute("SELECT id, name FROM vehicles WHERE id = ?", (7,)).fetchone()
        assert row["id"] == 7 and row[1] == "Venue"

    err_resp = MagicMock(status_code=200, ok=True)
    err_resp.json.return_value = {"results": [{"type": "error", "error": {"message": "UNIQUE constraint failed"}}]}
    with patch.object(conn._session, "post", return_value=err_resp):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO vehicles(id) VALUES (1)")
    conn.close()

    # Verify VENUE_PASSCODE login gate & Bearer token API access
    os.environ["VENUE_DISABLE_POLLER"] = "1"
    os.environ["VENUE_PASSCODE"] = "secret-9988"
    os.environ["VENUE_API_TOKEN"] = "ci-tok-123"
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            os.environ["TELEMETRY_DATA_DIR"] = td
            shutil.copy2(ROOT / "data" / "fuelio_import_seed.csv", Path(td) / "fuelio_import_seed.csv")
            import importlib
            import config
            import app as app_mod
            importlib.reload(config)
            importlib.reload(app_mod)
            client = app_mod.app.test_client()

            assert client.get("/").status_code == 302
            assert client.get("/api/dashboard").status_code == 401
            h = client.get("/api/health").get_json()
            assert h["auth_required"] is True and "database" not in h

            # Wrong passcode fails
            assert client.post("/login", data={"passcode": "wrong"}).status_code == 401
            # Correct passcode unlocks session
            r_ok = client.post("/login", data={"passcode": "secret-9988"})
            assert r_ok.status_code == 302
            assert client.get("/").status_code == 200
            assert client.get("/api/dashboard").status_code == 200

            # Separate client with Bearer token can call APIs without session
            api_client = app_mod.app.test_client()
            assert api_client.get("/api/summary", headers={"Authorization": "Bearer ci-tok-123"}).status_code == 200
    finally:
        os.environ.pop("VENUE_PASSCODE", None)
        os.environ.pop("VENUE_API_TOKEN", None)


def test_safe_ccs2_wake_async_ack_falls_back_to_cached_without_double_wake():
    from unittest.mock import MagicMock, patch
    import bluelink_client as bc

    cli = bc.BluelinkClient()
    called_urls = []

    def _fake_get(url, headers=None, timeout=20):
        called_urls.append(url)
        r = MagicMock()
        r.status_code = 200
        if url.endswith("/ccs2/carstatus"):
            # Hyundai async wake ack omitting resMsg
            r.json.return_value = {"retCode": "S", "resCode": "0000", "msgId": "abc"}
        elif url.endswith("/ccs2/carstatus/latest"):
            r.json.return_value = {"retCode": "S", "resCode": "0000", "resMsg": {"state": {"Vehicle": {"Drivetrain": {"Odometer": 3370.0}}}}}
        else:
            r.json.return_value = {"resMsg": {"mainList": []}}
        return r

    veh = MagicMock()
    veh.id = "veh-1"
    veh.ccu_ccs2_protocol_support = 1
    veh.data = {"state": {"Vehicle": {"Drivetrain": {"Odometer": 3370.0}, "Date": "20261225171500.000"}}}
    veh.location_latitude = None
    veh.location_longitude = None
    veh.location_last_updated_at = None
    veh.name = "Venue"
    veh.model = "Venue HX8"
    veh.engine_type = "ICE"

    api = MagicMock()
    api.SPA_API_URL = "https://example.hyundai/api/"
    api._get_authenticated_headers.return_value = {}
    api._get_location.return_value = None
    api.session.get.side_effect = _fake_get

    vm = MagicMock()
    vm.api = api
    vm.token = MagicMock()
    vm.vehicles = {"veh-1": veh}

    with patch.object(cli, "_ensure_vm", return_value=vm), patch("bluelink_client.time.sleep"):
        res = cli.fetch_telemetry(force=True)
    assert res["snapshot"]["source"] == "force"
    assert sum(1 for u in called_urls if u.endswith("/ccs2/carstatus")) == 1
    assert sum(1 for u in called_urls if u.endswith("/ccs2/carstatus/latest")) == 1

    # Rejected wake (retCode='F' with no resMsg) raises clean resCode error without retry
    called_urls.clear()
    def _fake_reject(url, headers=None, timeout=20):
        called_urls.append(url)
        r = MagicMock()
        r.status_code = 200
        r.json.return_value = {"retCode": "F", "resCode": "4004"}
        return r
    api.session.get.side_effect = _fake_reject
    with patch.object(cli, "_ensure_vm", return_value=vm):
        with pytest.raises(RuntimeError, match="resCode=4004"):
            cli.fetch_telemetry(force=True)
    assert sum(1 for u in called_urls if u.endswith("/ccs2/carstatus")) == 1


@REQUIRES_SEED
def test_mobile_passcode_token_and_rate_limit():
    from unittest.mock import patch
    os.environ["VENUE_DISABLE_POLLER"] = "1"
    os.environ["VENUE_PASSCODE"] = "4321"
    os.environ["VENUE_API_TOKEN"] = "master-secret-xyz"
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            os.environ["TELEMETRY_DATA_DIR"] = td
            shutil.copy2(ROOT / "data" / "fuelio_import_seed.csv", Path(td) / "fuelio_import_seed.csv")
            import importlib
            import config
            import app as app_mod
            importlib.reload(config)
            importlib.reload(app_mod)
            client = app_mod.app.test_client()

            h = client.get("/api/health").get_json()
            assert h["auth_required"] is True and h["passcode_enabled"] is True

            # Valid passcode returns revocable vm1. token (NEVER master VENUE_API_TOKEN)
            ok = client.post("/api/auth/login", json={"passcode": "4321"})
            assert ok.status_code == 200
            data = ok.get_json()
            tok = data["token"]
            assert tok.startswith("vm1.")
            assert tok != "master-secret-xyz"
            assert data["expires_in_s"] == 90 * 24 * 3600

            # Separate stateless client (no cookies) authenticates with vm1. token
            api_c = app_mod.app.test_client()
            assert api_c.get("/api/summary", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
            assert api_c.get("/api/summary", headers={"Authorization": "Bearer master-secret-xyz"}).status_code == 200
            assert api_c.get("/api/summary", headers={"Authorization": f"Bearer {tok}tamper"}).status_code == 401

            # Rotating VENUE_PASSCODE immediately revokes issued vm1. token
            os.environ["VENUE_PASSCODE"] = "8765"
            assert api_c.get("/api/summary", headers={"Authorization": f"Bearer {tok}"}).status_code == 401
            os.environ["VENUE_PASSCODE"] = "4321"

            # Rate-limit locks out IP after 8 failed attempts
            with patch("app.time.sleep"):
                for _ in range(7):
                    r = api_c.post("/api/auth/login", json={"passcode": "0000"}, headers={"X-Forwarded-For": "203.0.113.5"})
                    assert r.status_code == 401
                r8 = api_c.post("/api/auth/login", json={"passcode": "0000"}, headers={"X-Forwarded-For": "203.0.113.5"})
                assert r8.status_code == 429
                # Even right passcode is blocked during lockout window
                r9 = api_c.post("/api/auth/login", json={"passcode": "4321"}, headers={"X-Forwarded-For": "203.0.113.5"})
                assert r9.status_code == 429
    finally:
        os.environ.pop("VENUE_PASSCODE", None)
        os.environ.pop("VENUE_API_TOKEN", None)


@REQUIRES_SEED
def test_feature_flags_and_smart_features_suite():
    from datetime import datetime
    from time_utils import IST
    import smart_features as sf

    # Receipt parser
    rc = sf.parse_receipt_text("Paid Rs.2,550.00 at IndianOil XP95 25.01 L @ 101.95/L on 26/12/2026 14:20")
    assert rc["ok"] is True
    assert rc["parsed"]["cost_inr"] == 2550.0
    assert rc["parsed"]["liters_actual"] == 25.01
    assert rc["parsed"]["station"] == "IndianOil"
    assert rc["parsed"]["fuel_type"] == "95 E20"
    assert rc["parsed"]["event_time"].startswith("2026-12-26 14:20")

    # FASTag SMS parser
    ft = sf.parse_fastag_sms("Rs.85.00 debited from your FASTag at Khalapur Toll Plaza on 26-12-2026 09:15. Avl Bal Rs.620.")
    assert ft["is_debit"] is True and ft["amount"] == 85.0 and "Khalapur" in ft["plaza"]
    promo = sf.parse_fastag_sms("Your FASTag was recharged with Rs.500. Thank you!")
    assert promo["is_debit"] is False

    # Trip planner verdicts
    p_go = sf.compute_trip_plan(distance_km=50, round_trip=True, current_fuel_l=30, tank_capacity_l=45, real_avg_kml=10, last_price_l=102)
    assert p_go["verdict"] == "go" and p_go["liters_needed"] == 10.0
    p_must = sf.compute_trip_plan(distance_km=250, round_trip=True, current_fuel_l=20, tank_capacity_l=45, real_avg_kml=10, last_price_l=102)
    assert p_must["verdict"] == "must_refuel"

    # Trip split math
    sp = sf.compute_trip_split(
        title="Lonavala", people=4, start_date="", end_date="", distance_km=200,
        extra_tolls_inr=300, fuel_mode="auto", refuels=[], costs=[],
        fuel_cost_per_km=10.0, avg_kml=10.0, last_price_l=100.0,
    )
    assert sp["total_inr"] == 2300.0 and sp["per_person_inr"] == 575.0
    assert "Lonavala" in sp["share_text"]

    # Valet violations
    vres = sf.evaluate_valet_rules(
        {"enabled": True, "max_speed_kmh": 60, "radius_m": 500, "anchor_lat": 19.0, "anchor_lon": 72.8, "anchor_odo_km": 3000},
        {"location_time": "2026-12-26 23:10:00", "lat": 19.01, "lon": 72.81, "wheel_speed_kmh": 78, "odometer_km": 3004.5, "activity": "driving", "vehicle_time": "2026-12-26 23:10:00"},
        now=datetime(2026, 12, 26, 23, 10, 0, tzinfo=IST),
    )
    keys = {v["key"] for v in vres["violations"]}
    assert {"valet_speed", "valet_geofence", "valet_afterhours"} <= keys
    assert vres["cfg"]["distance_driven_km"] == 4.5

    # Flask end-to-end tests for feature flags, webhook auth + dedup, parking note, emergency card, service brief
    os.environ["VENUE_DISABLE_POLLER"] = "1"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        os.environ["TELEMETRY_DATA_DIR"] = td
        shutil.copy2(ROOT / "data" / "fuelio_import_seed.csv", Path(td) / "fuelio_import_seed.csv")
        import importlib
        import config
        import app as app_mod
        importlib.reload(config)
        importlib.reload(app_mod)
        client = app_mod.app.test_client()

        # Feature flags toggle round-trip
        assert client.get("/api/features").get_json()["flags"]["trip_split"] is True
        r_f = client.post("/api/features", json={"key": "trip_split", "enabled": False})
        assert r_f.status_code == 200 and r_f.get_json()["flags"]["trip_split"] is False
        assert client.get("/api/dashboard").get_json()["feature_flags"]["trip_split"] is False

        # FASTag webhook requires key
        rot = client.post("/api/webhooks/fastag/rotate-key").get_json()
        key = rot["key"]
        assert client.post("/api/webhooks/fastag", json={"text": "Rs.85 debited from FASTag at Khalapur Toll"}).status_code == 401
        ok1 = client.post("/api/webhooks/fastag", headers={"X-Fastag-Key": key}, json={"text": "Rs.85 debited from FASTag at Khalapur Toll on 26-12-2026"})
        assert ok1.status_code == 201 and ok1.get_json()["saved"] is True
        ok2 = client.post("/api/webhooks/fastag", headers={"X-Fastag-Key": key}, json={"text": "Rs.85 debited from FASTag at Khalapur Toll on 26-12-2026"})
        assert ok2.status_code == 200 and ok2.get_json()["duplicate"] is True

        # Parking note + emergency card + service brief HTML
        pn = client.post("/api/parking-note", json={"pillar": "B2 · Pillar 14", "note": "Near lift", "timer_min": 120})
        assert pn.status_code == 200 and pn.get_json()["parking_note"]["pillar"] == "B2 · Pillar 14"
        ec = client.post("/api/emergency-card", json={"rsa_phone": "1800-11-4645", "blood_group": "O+"})
        assert ec.status_code == 200 and ec.get_json()["emergency_card"]["blood_group"] == "O+"
        sb_json = client.get("/api/reports/service-brief")
        assert sb_json.status_code == 200 and "brief" in sb_json.get_json()
        sb_html = client.get("/api/reports/service-brief?format=html")
        assert sb_html.status_code == 200 and "Hyundai Service Visit Brief" in sb_html.get_data(as_text=True)

        # Trip planner & split API
        tp = client.post("/api/trip-planner", json={"distance_km": 120, "round_trip": True})
        assert tp.status_code == 200 and "plan" in tp.get_json()
        ts = client.post("/api/trips/split", json={"title": "Goa", "people": 3, "distance_km": 300})
        assert ts.status_code == 200 and ts.get_json()["split"]["people"] == 3


@REQUIRES_SEED
def test_report_center_depreciation_and_route_planner():
    from unittest.mock import patch
    os.environ["VENUE_DISABLE_POLLER"] = "1"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        os.environ["TELEMETRY_DATA_DIR"] = td
        shutil.copy2(ROOT / "data" / "fuelio_import_seed.csv", Path(td) / "fuelio_import_seed.csv")
        import importlib
        import config
        import app as app_mod
        importlib.reload(config)
        importlib.reload(app_mod)
        client = app_mod.app.test_client()

        assert len(client.get("/api/reports/catalog").get_json()["reports"]) == 8
        ov = client.post("/api/ownership-value", json={"purchase_price_inr": 1350000, "current_value_inr": 1150000})
        assert ov.status_code == 200 and ov.get_json()["ownership_value"]["purchase_price_inr"] == 1350000

        for kind in ("sellers", "custom", "tco", "trips", "annual", "efficiency", "maintenance"):
            r = client.get(f"/api/reports/generate/{kind}")
            assert r.status_code == 200 and "Print / Save PDF" in r.get_data(as_text=True), kind
        assert client.get("/api/reports/generate/tco").get_data(as_text=True).find("200,000.00") != -1
        csv_r = client.get("/api/reports/generate/trips_csv")
        assert csv_r.status_code == 200 and "text/csv" in csv_r.headers.get("Content-Type", "")
        csv_txt = csv_r.get_data(as_text=True)
        assert "source,start_time,end_time,title" in csv_txt
        assert client.get("/api/reports/generate/tco?start=2026-12-31&end=2026-01-01").status_code == 400
        assert client.get("/api/reports/generate/trips_csv?start=2026-12-31&end=2026-01-01").status_code == 400
        assert client.get("/api/reports/generate/bogus").status_code == 400
        hsts_r = client.get("/api/health", headers={"X-Forwarded-Proto": "https"})
        assert "max-age=31536000" in (hsts_r.headers.get("Strict-Transport-Security") or "")

        # external_location defaults to False, blocking outbound route lookups
        rp_blocked = client.post("/api/route-planner", json={"origin": "Mumbai", "destination": "Lonavala"})
        assert rp_blocked.status_code == 403
        assert client.post("/api/features", json={"key": "external_location", "enabled": True}).status_code == 200

        with patch.object(app_mod, "fetch_nominatim_search", side_effect=[
            {"name": "Mumbai", "display_name": "Mumbai, India", "lat": 19.076, "lon": 72.8777},
            {"name": "Lonavala", "display_name": "Lonavala, India", "lat": 18.7557, "lon": 73.4091},
        ]), patch.object(app_mod, "fetch_osrm_road_route", return_value={
            "points": [[19.076, 72.8777], [18.9, 73.1], [18.7557, 73.4091]],
            "distance_km": 83.4, "duration_min": 105.0, "estimated": True,
        }), patch.object(app_mod, "fetch_stations_on_route", return_value=[
            {"name": "HP Express", "lat": 18.9, "lon": 73.1, "distance_from_route_km": 0.4},
        ]):
            rp = client.post("/api/route-planner", json={"origin": "Mumbai", "destination": "Lonavala", "round_trip": True})
            assert rp.status_code == 200
            rj = rp.get_json()
            assert rj["distance_km"] == 83.4 and rj["eta_min"] == 105
            assert rj["plan"]["total_km"] == 166.8
            assert rj["stations"][0]["name"] == "HP Express"
