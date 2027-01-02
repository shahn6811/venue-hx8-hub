"""Tests for optional feature-flagged third-party API integrations."""

import io
import json
import urllib.error

import app as hub_app
from db_manager import DatabaseManager
import external_apis
from fuelio_store import FuelioStore
import notifier
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def _wire_temp_app(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "opt_apis.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    external_apis._EXT_CACHE.clear()
    return ts, dm, hub_app.app.test_client()


class _FakeResp:
    def __init__(self, payload: dict, status: int = 200):
        self._bytes = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self, _n=-1):
        return self._bytes

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def test_integration_status_hides_secrets_and_defaults_off(tmp_path, monkeypatch):
    _, _, client = _wire_temp_app(tmp_path, monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "SUPER_SECRET_KEY_123")
    monkeypatch.setenv("ORS_API_KEY", "ANOTHER_SECRET_456")

    r = client.get("/api/integrations/status")
    assert r.status_code == 200
    body_txt = r.get_data(as_text=True)
    assert "SUPER_SECRET_KEY_123" not in body_txt
    assert "ANOTHER_SECRET_456" not in body_txt
    st = r.get_json()["status"]
    assert st["gemini_ocr"] is True
    assert st["ors"] is True
    assert "tollguru" not in st
    assert "mappls" not in st
    assert st["open_meteo_aqi"] is True
    assert st["carto_tiles"] is False

    # CartoDB key stays boolean-only in /api/integrations/status, omitted in ?demo=1, present only on non-demo /
    monkeypatch.setenv("CARTO_BASEMAPS_API_KEY", "SYNTHETIC_CARTO_KEY_XYZ")
    r_carto = client.get("/api/integrations/status")
    assert "SYNTHETIC_CARTO_KEY_XYZ" not in r_carto.get_data(as_text=True)
    assert r_carto.get_json()["status"]["carto_tiles"] is True
    demo_resp = client.get("/?demo=1")
    assert "SYNTHETIC_CARTO_KEY_XYZ" not in demo_resp.get_data(as_text=True)
    assert "basemaps.cartocdn.com" not in demo_resp.headers.get("Content-Security-Policy", "")
    home_resp = client.get("/")
    assert '<meta name="venue-carto-key" content="SYNTHETIC_CARTO_KEY_XYZ"' in home_resp.get_data(as_text=True)
    assert "basemaps.cartocdn.com" in home_resp.headers.get("Content-Security-Policy", "")

    flags = client.get("/api/features").get_json()["flags"]
    for k in ("geo_resilience", "air_quality_compare", "enhanced_routing", "receipt_ocr", "expo_push_alerts", "sentry_telemetry"):
        assert flags[k] is False


def test_air_quality_flag_gating_and_filter_delta(tmp_path, monkeypatch):
    _, _, client = _wire_temp_app(tmp_path, monkeypatch)
    assert client.post("/api/air-quality", json={"lat": 19.07, "lon": 72.87}).status_code == 403

    client.post("/api/features", json={"flags": {"external_location": True}})
    assert client.post("/api/air-quality", json={"lat": 19.07, "lon": 72.87}).status_code == 403

    client.post("/api/features", json={"flags": {"air_quality_compare": True}})
    monkeypatch.setattr(
        external_apis.urllib.request,
        "urlopen",
        lambda _req, timeout=10.0: _FakeResp({
            "current": {"pm2_5": 100.0, "pm10": 180.0, "us_aqi": 174, "european_aqi": 82, "time": "2026-12-30T01:30"}
        }),
    )
    r = client.post("/api/air-quality", json={"lat": 19.07, "lon": 72.87, "cabin_pm2_5": 25.0})
    assert r.status_code == 200
    j = r.get_json()
    assert j["us_aqi"] == 174
    assert j["category"] == "Unhealthy"
    assert j["filter_reduction_pct"] == 75.0
    assert j["source"] == "open-meteo-air-quality"


def test_overpass_mirror_fallback_and_persistent_cache(tmp_path, monkeypatch):
    _, dm, _ = _wire_temp_app(tmp_path, monkeypatch)
    monkeypatch.delenv("GEOAPIFY_API_KEY", raising=False)
    monkeypatch.delenv("LOCATIONIQ_API_KEY", raising=False)
    called_urls = []

    def fake_open(req, timeout=10.0):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        called_urls.append(url)
        if "overpass-api.de" in url:
            raise urllib.error.URLError("primary down")
        return _FakeResp({"elements": [{"lat": 19.08, "lon": 72.88, "tags": {"name": "Mirror HP", "brand": "HPCL"}}]})

    monkeypatch.setattr(external_apis.urllib.request, "urlopen", fake_open)
    stations = external_apis.fetch_nearby_stations(19.076, 72.8777, radius_m=5000, resilient=True)
    assert len(stations) == 1
    assert stations[0]["name"] == "Mirror HP"
    assert any("overpass-api.de" in u for u in called_urls)
    assert any("overpass.kumi.systems" in u for u in called_urls)

    # Clear RAM cache -> persistent SQLite cache must serve second call with ZERO HTTP requests!
    external_apis._EXT_CACHE.clear()
    before_calls = len(called_urls)
    stations2 = external_apis.fetch_nearby_stations(19.076, 72.8777, radius_m=5000, resilient=True)
    assert stations2[0]["name"] == "Mirror HP"
    assert len(called_urls) == before_calls
    with dm.connect() as conn:
        assert conn.execute("SELECT count(*) FROM external_api_cache").fetchone()[0] >= 1


def test_receipt_ocr_flag_validation_and_gemini_header(tmp_path, monkeypatch):
    _, _, client = _wire_temp_app(tmp_path, monkeypatch)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OCR_SPACE_API_KEY", raising=False)

    # Blocked when flag OFF
    r_off = client.post("/api/receipt/ocr", data={"file": (io.BytesIO(b"fake"), "bill.jpg")}, content_type="multipart/form-data")
    assert r_off.status_code == 403

    client.post("/api/features", json={"key": "receipt_ocr", "enabled": True})
    # Invalid format -> 400
    r_bad = client.post("/api/receipt/ocr", data={"file": (io.BytesIO(b"txt"), "bill.txt", "text/plain")}, content_type="multipart/form-data")
    assert r_bad.status_code == 400

    # No key configured -> 503 honest message
    r_nokey = client.post("/api/receipt/ocr", data={"file": (io.BytesIO(b"\xff\xd8\xff"), "bill.jpg", "image/jpeg")}, content_type="multipart/form-data")
    assert r_nokey.status_code == 503

    # With GEMINI_API_KEY -> key must go in header, NEVER query string, and auto_saved is False
    captured = {}

    def fake_gemini(req, timeout=20.0):
        captured["url"] = req.full_url
        captured["hdrs"] = {k.lower(): v for k, v in req.header_items()}
        return _FakeResp({
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": json.dumps({
                            "cost_inr": 2500.0,
                            "liters_actual": 24.51,
                            "price_per_l": None,
                            "odometer_km": 4210.0,
                            "station": "IndianOil XP95",
                            "fuel_type": "95 E20",
                            "event_time": "2026-12-29 10:15:00",
                        })
                    }]
                }
            }]
        })

    import smart_features
    monkeypatch.setenv("GEMINI_API_KEY", "test-gem-key-xyz")
    monkeypatch.setattr(smart_features.urllib.request, "urlopen", fake_gemini)
    r_ok = client.post("/api/receipt/ocr", data={"file": (io.BytesIO(b"\xff\xd8\xff"), "bill.jpg", "image/jpeg")}, content_type="multipart/form-data")
    assert r_ok.status_code == 200
    j = r_ok.get_json()
    assert j["auto_saved"] is False
    assert j["source"] == "gemini-3.5-flash-lite"
    assert j["parsed"]["price_per_l"] == round(2500.0 / 24.51, 2)
    assert "test-gem-key-xyz" not in captured["url"]
    assert captured["hdrs"].get("x-goog-api-key") == "test-gem-key-xyz"


def test_expo_push_registration_and_delivery(tmp_path, monkeypatch):
    _, _, client = _wire_temp_app(tmp_path, monkeypatch)
    tok = "ExponentPushToken[abcdefghijklmnop1234]"
    assert client.post("/api/push/register", json={"token": tok}).status_code == 403

    client.post("/api/features", json={"key": "expo_push_alerts", "enabled": True})
    assert client.post("/api/push/register", json={"token": "bad-token"}).status_code == 400
    assert client.post("/api/push/register", json={"token": tok}).status_code == 200
    assert hub_app._get_expo_push_tokens() == [tok]

    monkeypatch.setattr(notifier.urllib.request, "urlopen", lambda _req, timeout=8.0: _FakeResp({"data": [{"status": "ok"}]}))
    res = notifier.send_notification("Test", "Body", expo_tokens=[tok])
    assert res["ok"] is True
    assert "expo_push" in res["sent_via"]

    assert client.delete("/api/push/register", json={"token": tok}).status_code == 200
    assert hub_app._get_expo_push_tokens() == []


def test_ors_fallback_and_sentry_scrubber(monkeypatch):
    monkeypatch.delenv("ORS_API_KEY", raising=False)
    monkeypatch.setattr(
        external_apis.urllib.request,
        "urlopen",
        lambda _req, timeout=10.0: _FakeResp({
            "routes": [{"distance": 15000, "duration": 1800, "geometry": {"coordinates": [[72.87, 19.07], [72.90, 19.12]]}}]
        }),
    )
    osrm = external_apis.fetch_enhanced_road_route([(19.07, 72.87), (19.12, 72.90)])
    assert osrm["source"] == "osrm"
    assert osrm["distance_km"] == 15.0

    scrubbed = hub_app._scrub_sentry_event({
        "request": {
            "query_string": "token=abc",
            "headers": {"Authorization": "Bearer secret", "X-Fastag-Key": "fkey", "Accept": "application/json"},
            "data": {"vin": "MAL123", "lat": 19.07, "lon": 72.87, "note": "ok"},
        }
    })
    assert "query_string" not in scrubbed["request"]
    assert scrubbed["request"]["headers"]["Authorization"] == "[REDACTED]"
    assert scrubbed["request"]["headers"]["X-Fastag-Key"] == "[REDACTED]"
    assert scrubbed["request"]["headers"]["Accept"] == "application/json"
    assert scrubbed["request"]["data"]["vin"] == "[REDACTED]"
    assert scrubbed["request"]["data"]["lat"] == "[REDACTED]"
    assert scrubbed["request"]["data"]["note"] == "ok"
