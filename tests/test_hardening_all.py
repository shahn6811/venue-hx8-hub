import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as hub_app
from fuelio_importer import _f as imp_float
from reports import render_report_html
from smart_features import build_service_brief, parse_fastag_sms


def _reset_auth(monkeypatch, passcode="secret123"):
    monkeypatch.setenv("VENUE_PASSCODE", passcode)
    monkeypatch.delenv("VENUE_API_TOKEN", raising=False)
    monkeypatch.setenv("VERCEL", "1")
    with hub_app.db_mgr._lock, hub_app.db_mgr.connect() as conn:
        conn.execute("DELETE FROM auth_lockouts")
        conn.execute("DELETE FROM revoked_tokens")
    hub_app.store.set_runtime_meta("auth_token_epoch", 0)


def test_vm1_token_per_device_logout_and_revoke_all(monkeypatch):
    _reset_auth(monkeypatch)
    c1 = hub_app.app.test_client()
    r1 = c1.post("/api/auth/login", json={"passcode": "secret123"})
    assert r1.status_code == 200
    t1 = r1.get_json()["token"]
    assert t1.startswith("vm1.") and len(t1.split(".")) == 4

    r2 = hub_app.app.test_client().post("/api/auth/login", json={"passcode": "secret123"})
    t2 = r2.get_json()["token"]

    stateless = hub_app.app.test_client()
    assert stateless.get("/api/summary", headers={"Authorization": f"Bearer {t1}"}).status_code == 200
    # Logout revokes only t1
    lo = stateless.post("/api/auth/logout", headers={"Authorization": f"Bearer {t1}"})
    assert lo.status_code == 200 and lo.get_json()["revoked"] is True
    assert stateless.get("/api/summary", headers={"Authorization": f"Bearer {t1}"}).status_code == 401
    assert stateless.get("/api/summary", headers={"Authorization": f"Bearer {t2}"}).status_code == 200

    # Revoke-all kills t2 too
    ra = stateless.post("/api/auth/revoke-all", headers={"Authorization": f"Bearer {t2}"})
    assert ra.status_code == 200
    assert stateless.get("/api/summary", headers={"Authorization": f"Bearer {t2}"}).status_code == 401


def test_no_global_lockout_dos(monkeypatch):
    _reset_auth(monkeypatch)
    c = hub_app.app.test_client()
    for _ in range(9):
        c.post("/api/auth/login", json={"passcode": "wrong"}, headers={"X-Real-IP": "198.51.100.1"})
    # Attacker IP is locked out (429)
    locked = c.post("/api/auth/login", json={"passcode": "secret123"}, headers={"X-Real-IP": "198.51.100.1"})
    assert locked.status_code == 429
    # Owner from a different IP still logs in cleanly (no global lockout DoS!)
    owner = c.post("/api/auth/login", json={"passcode": "secret123"}, headers={"X-Real-IP": "203.0.113.5"})
    assert owner.status_code == 200


def test_signed_download_url_for_mobile(monkeypatch):
    _reset_auth(monkeypatch)
    c = hub_app.app.test_client()
    tok = c.post("/api/auth/login", json={"passcode": "secret123"}).get_json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    bad = hub_app.app.test_client().post("/api/auth/signed-url", json={"path": "/api/dashboard"}, headers=hdr)
    assert bad.status_code == 400

    good = hub_app.app.test_client().post("/api/auth/signed-url", json={"path": "/api/reports/generate/sellers"}, headers=hdr)
    assert good.status_code == 200
    signed_url = good.get_json()["url"]
    rel = signed_url.split("localhost", 1)[-1] if "localhost" in signed_url else signed_url

    anon = hub_app.app.test_client()
    assert anon.get("/api/reports/generate/sellers").status_code == 401
    assert anon.get(rel).status_code == 200
    assert anon.get(rel + "x").status_code == 401


def test_durable_file_blobs_and_soft_delete_block(monkeypatch):
    _reset_auth(monkeypatch)
    c = hub_app.app.test_client()
    tok = c.post("/api/auth/login", json={"passcode": "secret123"}).get_json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    pdf_bytes = b"%PDF-1.4\n%fake pdf test content\n%%EOF"
    up = c.post(
        "/api/documents",
        data={
            "title": "Test RC Blob",
            "doc_type": "RC",
            "file": (io.BytesIO(pdf_bytes), "rc_blob.pdf"),
        },
        content_type="multipart/form-data",
        headers=hdr,
    )
    assert up.status_code == 201
    doc = up.get_json()["document"]
    fname = doc["filename"]
    # Simulate Vercel /tmp wipe
    disk_file = hub_app.db_mgr.documents_dir / fname
    if disk_file.exists():
        disk_file.unlink()

    dl = c.get(f"/api/documents/file/{fname}", headers=hdr)
    assert dl.status_code == 200
    assert dl.data == pdf_bytes
    assert "no-store" in dl.headers.get("Cache-Control", "")

    # Soft delete blocks direct download
    assert c.delete(f"/api/documents/{doc['id']}", headers=hdr).status_code == 200
    assert c.get(f"/api/documents/file/{fname}", headers=hdr).status_code == 404

    # /api/export/blobs exposes stored binary backup with sha256
    bl = c.get("/api/export/blobs", headers=hdr)
    assert bl.status_code == 200
    assert any(it["filename"] == fname and it.get("data_b64") and it.get("sha256") for it in bl.get_json()["items"])

    # Purge removes blob row too
    assert c.post("/api/trash/purge", json={"table": "documents", "id": doc["id"]}, headers=hdr).status_code == 200
    assert hub_app.db_mgr.get_file_blob(fname) is None


def test_idempotency_csp_and_no_query_key(monkeypatch):
    _reset_auth(monkeypatch)
    c = hub_app.app.test_client()
    tok = c.post("/api/auth/login", json={"passcode": "secret123"}).get_json()["token"]
    hdr = {"Authorization": f"Bearer {tok}", "Idempotency-Key": "idem-cost-001"}

    r1 = c.post("/api/costs", json={"title": "Idem Toll", "amount": 120, "category_id": 1}, headers=hdr)
    r2 = c.post("/api/costs", json={"title": "Idem Toll", "amount": 120, "category_id": 1}, headers=hdr)
    assert r1.status_code == 201 and r2.status_code == 201
    assert r2.headers.get("X-Idempotent-Replay") == "1"
    assert r1.get_json()["cost"]["id"] == r2.get_json()["cost"]["id"]

    # CSP no longer permits unsafe-eval (Tailwind Play CDN removed)
    html_resp = c.get("/", headers={"Authorization": f"Bearer {tok}"})
    assert html_resp.status_code == 200
    csp = html_resp.headers.get("Content-Security-Policy", "")
    assert "unsafe-eval" not in csp
    html_text = html_resp.get_data(as_text=True)
    assert "tailwind.built.css" in html_text
    assert html_text.index("styles.css") < html_text.index("tailwind.built.css")

    # app_meta explicitly discloses single Bluelink vehicle scope
    dash = c.get("/api/dashboard", headers={"Authorization": f"Bearer {tok}"}).get_json()
    assert dash["app_meta"]["single_bluelink_vehicle"] is True

    # FASTag rejects query-string ?key= on unauthenticated client
    rot = c.post("/api/webhooks/fastag/rotate-key", headers={"Authorization": f"Bearer {tok}"}).get_json()
    assert "?key=" not in rot["webhook_url"]
    anon = hub_app.app.test_client()
    assert anon.post(f"/api/webhooks/fastag?key={rot['key']}", json={"text": "FASTag debited Rs 80 at Plaza"}).status_code == 401
    assert anon.post("/api/webhooks/fastag", headers={"X-Fastag-Key": rot["key"]}, json={"text": "FASTag debited Rs 80 at Plaza"}).status_code == 201


def test_door_lock_none_stale_journey_and_drive_anchors():
    from bluelink_client import _extract_snapshot

    class DummyVeh:
        data = {
            "state": {
                "Vehicle": {
                    "Date": "20261228120000.000",
                    "Cabin": {
                        "Door": {
                            "Row1": {"Driver": {"Open": 0, "Lock": 0}, "Passenger": {"Open": 0, "Lock": 0}},
                            "Row2": {"Left": {"Open": 0}, "Right": {"Open": 0}},
                        }
                    },
                }
            }
        }
        location_latitude = None
        location_longitude = None
        location_last_updated_at = None

    snap = _extract_snapshot(DummyVeh(), mode="cached")
    assert snap["doors_ok"] is True
    assert snap["all_locked"] is None  # rear locks are missing
    assert snap["doors"]["rear_left"]["locked"] is None

    # Stale 'active' journey cleared when car is parked
    an = hub_app.store._compute_analytics(
        hub_app.store._connect(),
        snapshots=[{"vehicle_time": "2026-12-28 17:00:00", "sleep_mode": 1, "fuel_pct": 60, "odometer_km": 1000}],
        journeys=[{"id": 99, "status": "active", "start_time": "2026-12-28 16:30:00", "end_time": "2026-12-28 16:50:00", "distance_km": 5.0, "duration_min": 20.0}],
        refuels=[],
        settings={"tank_capacity_l": 45.0, "journey_gap_min": 20, "low_12v_alert_pct": 65, "high_dust_alert": 100},
    )
    assert an["active_journey"] is None


def test_turso_backup_endpoints_honest_501(monkeypatch):
    _reset_auth(monkeypatch)
    monkeypatch.setattr(hub_app, "is_turso_enabled", lambda: True)
    c = hub_app.app.test_client()
    tok = c.post("/api/auth/login", json={"passcode": "secret123"}).get_json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}
    assert c.get("/api/export/db", headers=hdr).status_code == 501
    assert c.get("/api/backup/zip", headers=hdr).status_code == 501
    assert c.post("/api/backup/restore", headers=hdr).status_code == 501


def test_fastag_return_trip_hash_service_brief_and_non_dict_json(monkeypatch):
    _reset_auth(monkeypatch)
    s1 = parse_fastag_sms("Rs 85 debited from FASTag at Toll Plaza A on 2026-12-27 09:15")
    s2 = parse_fastag_sms("Rs 85 debited from FASTag at Toll Plaza A on 2026-12-27 19:20")
    assert s1["is_debit"] and s2["is_debit"]
    assert s1["raw_hash"] != s2["raw_hash"]

    brief = build_service_brief({"smart": {"efficiency_drift": {"delta_pct": None}}})
    assert "Service Visit Brief" in brief["share_text"]
    assert imp_float("nan") is None
    assert imp_float("inf") is None

    c = hub_app.app.test_client()
    tok = c.post("/api/auth/login", json={"passcode": "secret123"}).get_json()["token"]
    hdr = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}
    for ep in ("/api/costs", "/api/valet", "/api/trip-planner", "/api/auth/signed-url"):
        res = c.post(ep, data=json.dumps([1, 2]), headers=hdr)
        assert res.status_code == 400, f"{ep} returned {res.status_code}"
    # seed-defaults accepts empty object cleanly without 500 AttributeError
    res_seed = c.post("/api/reminders/seed-defaults", data=json.dumps([1, 2]), headers=hdr)
    assert res_seed.status_code == 200
    bad_vid = c.post("/api/reminders/seed-defaults", json={"vehicle_id": "abc"}, headers=hdr)
    assert bad_vid.status_code == 400

    # OBD raw_json cap
    huge_obd = c.post("/api/obd/push", json={"rpm": 1200, "extra": "x" * 18000}, headers=hdr)
    assert huge_obd.status_code == 400

    # TCO report filters KPIs by date range and picks matching vehicle_id
    html_tco = render_report_html(
        "tco",
        {
            "fuelio": {
                "vehicles": [{"id": 1, "name": "CarOne", "make": "H"}, {"id": 2, "name": "CarTwo", "make": "K"}],
                "stats": {"total_fuel_spend": 99999, "total_other_expense": 88888, "total_income": 0, "odo_span_km": 1000},
                "refuels": [{"event_time": "2026-10-05 10:00:00", "effective_cost_inr": 1500, "odometer_km": 100}],
                "costs": [{"event_time": "2026-10-06 10:00:00", "title": "Wash", "amount": 500, "is_income": False, "odometer_km": 200}],
                "trips": [],
                "reminders": [],
            },
            "latest": {"odometer_km": 200},
            "tyre_logs": [],
            "documents": [],
        },
        start="2026-10-01",
        end="2026-10-31",
        vehicle_id=2,
    )
    assert "CarTwo" in html_tco and "CarOne" not in html_tco
    assert "1,500.00" in html_tco and "99,999.00" not in html_tco
    assert "Filtered period" in html_tco


def test_location_timestamp_and_reverse_geocode(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import bluelink_client as bc
    import external_apis as ea
    import vault_store as vs

    # 1. Naive YYYYMMDDHHMMSS is IST (Hyundai IN /location/park), ISO Z converts UTC->IST, 2000 sentinel ignored
    assert bc._format_location_time("20261228170000") == "2026-12-28 17:00:00"
    assert bc._format_location_time("20261228170000.000") == "2026-12-28 17:00:00"
    assert bc._format_location_time("2026-12-28T11:30:00Z") == "2026-12-28 17:00:00"
    assert bc._format_location_time(datetime(2000, 1, 1, 0, 0, 0, tzinfo=bc.IST)) is None
    assert bc._format_location_time(
        {"Year": 2026, "Mon": 12, "Day": 28, "Hour": 17, "Min": 5, "Sec": 9}
    ) == "2026-12-28 17:05:09"

    # 2. Fresher CCS2 Location beats stale /location/park overwritten onto vehicle.location_*
    veh = SimpleNamespace(
        location_latitude=25.43,
        location_longitude=83.66,
        location_last_updated_at=datetime(2026, 12, 28, 12, 48, 0, tzinfo=bc.IST),
        last_updated_at=datetime(2026, 12, 28, 17, 10, 0, tzinfo=bc.IST),
        data={
            "Location": {
                "GeoCoord": {"Latitude": 25.5812, "Longitude": 83.5774, "Altitude": 72},
                "TimeStamp": {"Year": 2026, "Mon": 12, "Day": 28, "Hour": 17, "Min": 2, "Sec": 0},
            }
        },
    )
    snap = bc._extract_snapshot(veh, mode="cached")
    assert snap["location"]["lat"] == 25.5812
    assert snap["location"]["lon"] == 83.5774
    assert snap["location"]["location_time"] == "2026-12-28 17:02:00"

    # 3. Nominatim reverse geocode prefers village/town over coarse county (Tehsil)
    monkeypatch.setattr(
        ea,
        "_http_get_json",
        lambda url, timeout=8.0: {
            "address": {
                "road": "Station Road",
                "village": "Zamania",
                "county": "Dildarnagar",
            }
        },
    )
    assert ea.fetch_nominatim_reverse(25.41, 83.56) == "Station Road, Zamania"

    # 4. Vault reverse_geocode uses v2 cache key so legacy coarse entries are refreshed
    calls = []
    monkeypatch.setattr(vs, "fetch_nominatim_reverse", lambda lat, lon: calls.append((lat, lon)) or "Station Road, Zamania")
    res = hub_app.vault.reverse_geocode(25.4101, 83.5602)
    assert res["place_name"] == "Station Road, Zamania"
    assert len(calls) == 1
    res_cached = hub_app.vault.reverse_geocode(25.4101, 83.5602)
    assert res_cached["cached"] is True
    assert len(calls) == 1


def test_india_gps_request_contract(monkeypatch):
    """No EU live location call on any path, including explicit async refresh."""
    from types import SimpleNamespace
    from unittest.mock import Mock
    import bluelink_client as bc

    monkeypatch.setattr(bc.time, "sleep", lambda _: None)
    for force, ack in [(False, False), (True, False), (True, True)]:
        calls = []
        def get(url, headers, timeout):
            suffix = url.split("/vehicles/primary/")[-1]
            calls.append(suffix)
            if suffix == "ccs2/carstatus" and ack:
                payload = {"msgId": "fixture", "retCode":"S", "resCode":"0000"}
            elif suffix == "location/park":
                payload = {"retCode":"S", "resMsg":{"gpsDetail":{
                    "coord":{"lat":20,"lon":70}, "time":"20261228120000"}}}
            elif suffix in ("ccs2/carstatus/latest", "ccs2/carstatus"):
                payload = {"resMsg":{"state":{"Vehicle":{"Date":"20261228180000.000"}}}}
            else:
                raise AssertionError("Unexpected provider path")
            return Mock(status_code=200, json=lambda: payload)

        api = Mock(SPA_API_URL="https://fixture.invalid/")
        api.session.get.side_effect = get
        api._update_vehicle_properties.side_effect = lambda v, data: setattr(v, "data", data)
        primary = SimpleNamespace(id="primary", ccu_ccs2_protocol_support=1)
        vm = SimpleNamespace(api=api, token=None, vehicles={"primary":primary,"secondary":Mock()})
        client = bc.BluelinkClient()
        client._run_fetch(vm, force=force)
        expected = ["ccs2/carstatus"] if force else []
        if ack or not force:
            expected.append("ccs2/carstatus/latest")
        assert calls == expected + ["location/park"]
        assert client._last_gps_diag.get("async_ack", False) == ack
        assert client._last_gps_diag["selected"] == "park"
        assert bc._extract_snapshot(primary, "cached")["location"]["location_time"] == "2026-12-28 12:00:00"


def test_park_rejection_is_redacted_and_keeps_embedded_fix():
    from types import SimpleNamespace
    from unittest.mock import Mock
    import bluelink_client as bc

    api = Mock(SPA_API_URL="https://fixture.invalid/")
    vehicle = SimpleNamespace(id="primary")
    api._update_vehicle_properties.side_effect = lambda v, data: setattr(v, "data", data)
    api.session.get.side_effect = [
        Mock(status_code=200, json=lambda: {"resMsg":{"vehicleLocation":{
            "coord":{"lat":20,"lon":70}, "time":"2026-12-28T11:30:00Z"}}}),
        Mock(status_code=400, json=lambda: {"resCode":"1234","message":"private"}),
    ]
    client = bc.BluelinkClient()
    client._safe_ccs2_call(SimpleNamespace(api=api,token=None), vehicle, force=False)
    assert client._last_gps_diag == {"mode":"last_known", "park_status":"http_400",
        "park_code":"1234", "selected":"status", "fix_time":"2026-12-28 17:00:00"}
    assert bc._extract_snapshot(vehicle, "cached")["location"]["lat"] == 20


def test_india_validates_whole_fixes_and_keeps_zero_speed():
    import bluelink_client as bc
    status = {"state":{"Location":{"TimeStamp":"20261228120000",
        "GeoCoord":{"Latitude":20,"Longitude":70,"Altitude":8},
        "Speed":{"Value":0}}}}
    park = {"coord":{"lat":21,"lon":71,"alt":99},"time":"20261228110000","speed":{"value":50}}
    source, fix = bc._vehicle_fix(None, status, park)
    assert (source,fix["alt_m"],fix["gps_speed_kmh"]) == ("status",8,0)
    park["time"] = "20261228130000"
    assert bc._vehicle_fix(None, status, park)[0] == "park"
    for invalid in [None, "unavailable", "2026-12-28", "20261228129900", {"Year": 2026}]:
        park["time"] = invalid
        assert bc._vehicle_fix(None, status, park)[0] == "status"
    park["time"] = "20261228130000"
    for invalid in [None, "NaN", 181, True]:
        park["coord"]["lon"] = invalid
        assert bc._vehicle_fix(None, status, park)[0] == "status"
    assert bc._vehicle_fix(None, {}, {"coord":{"lat":20,"lon":70}}) == ("none",None)


def test_status_http_400_is_not_a_gps_failure_or_async_ack():
    from types import SimpleNamespace
    from unittest.mock import Mock
    import bluelink_client as bc
    import pytest

    api = Mock(SPA_API_URL="https://fixture.invalid/")
    vm = SimpleNamespace(api=api, token=None)
    api.session.get.return_value = Mock(status_code=400, json=lambda: {"resCode":"4004", "message":"private"})
    client = bc.BluelinkClient()
    with pytest.raises(bc.APIError, match=r"Vehicle status HTTP 400 .*4004") as error:
        client._safe_ccs2_call(vm, SimpleNamespace(id="primary"), force=True)
    assert "private" not in str(error.value)
    assert api.session.get.call_count == 1
    assert not client._last_gps_diag
