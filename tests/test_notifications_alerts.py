"""Tests for notifier bug fixes, channel readiness, and multi-type alert tester."""

from datetime import datetime
import json
from unittest.mock import patch

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
import notifier
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def _wire_temp_app(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "notify_test.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    return ts, hub_app.app.test_client()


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


def test_ntfy_header_sanitizes_non_latin1_characters(monkeypatch):
    monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://ntfy.sh/venue-test-topic-xyz")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    captured = {}

    def _fake_urlopen(req, timeout=8.0):
        captured["title"] = req.get_header("Title")
        captured["priority"] = req.get_header("Priority")
        # Python http.client encodes headers with latin-1; verify it cannot raise UnicodeEncodeError
        captured["title"].encode("latin-1")
        return _FakeResp({})

    with patch.object(notifier.urllib.request, "urlopen", side_effect=_fake_urlopen):
        res = notifier.send_notification(
            "Venue HX8 Hub — Test Alert ₹100 → Done",
            "Body text",
            priority="critical",
        )
    assert res["ok"] is True
    assert res["sent_via"] == ["webhook"]
    assert captured["priority"] == "urgent"
    assert "—" not in captured["title"]


def test_expo_push_detects_ticket_error_on_http_200(monkeypatch):
    monkeypatch.delenv("NOTIFY_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    with patch.object(
        notifier.urllib.request,
        "urlopen",
        return_value=_FakeResp({"data": [{"status": "error", "details": {"error": "DeviceNotRegistered"}}]}),
    ):
        res = notifier.send_notification(
            "Test", "Body", expo_tokens=["ExponentPushToken[abcdefghijk12345]"]
        )
    assert res["ok"] is False
    assert "expo_push" not in res["sent_via"]
    assert any("DeviceNotRegistered" in e for e in res["errors"])


def test_evaluator_fires_reminder_windows_dust_tpms_and_fluids():
    meta = {}
    ev = notifier.CarAlertEvaluator(lambda k, d=None: meta.get(k, d), lambda k, v: meta.__setitem__(k, v))
    day_dt = datetime(2026, 12, 26, 11, 0, 0, tzinfo=notifier.IST)

    with patch.object(notifier, "is_configured", return_value=True), \
         patch.object(notifier, "send_notification", return_value={"ok": True, "sent_via": ["webhook"]}):
        sent = ev.evaluate(
            {"tire_pressure_low": True, "fine_dust_pm": 150, "brake_fluid_warning": True},
            {},
            [],
            [{"source": "document", "title": "PUC", "category": "Glovebox", "status": "due_soon", "remaining_days": 29}],
            quiet_hours=True,
            now=day_dt,
            high_dust_alert=100,
        )
    keys = {s["key"] for s in sent}
    assert "tpms_low" in keys
    assert "high_dust" in keys
    assert "brake_fluid" in keys
    assert "rem:document:PUC:d30" in keys


def test_notifications_test_preview_invalid_and_expo_health(tmp_path, monkeypatch):
    ts, client = _wire_temp_app(tmp_path, monkeypatch)
    monkeypatch.delenv("NOTIFY_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    # Preview works even when unconfigured
    p = client.post("/api/notifications/test", json={"alert_type": "unlocked_away", "preview": True})
    assert p.status_code == 200
    pj = p.get_json()
    assert pj["preview"] is True and pj["priority"] == "critical" and pj["suppressed_by_quiet_hours"] is False

    # Unknown alert type rejected cleanly
    bad = client.post("/api/notifications/test", json={"alert_type": "nope"})
    assert bad.status_code == 400

    # Unconfigured live test returns 400 with channels breakdown
    live = client.post("/api/notifications/test", json={"alert_type": "low_12v"})
    assert live.status_code == 400
    assert live.get_json()["channels"]["telegram"] is False

    # Register Expo push token + enable flag -> /api/health reports notifier_configured=True
    client.post("/api/features", json={"flags": {"expo_push_alerts": True}})
    reg = client.post("/api/push/register", json={"token": "ExponentPushToken[abcdefghijk12345]"})
    assert reg.status_code == 200
    health = client.get("/api/health").get_json()
    assert health["notifier_configured"] is True
    assert health["notifier_channels"]["expo_push"] is True

    # Live send returns sent_via + alert metadata
    with patch.object(hub_app, "send_notification", return_value={"ok": True, "sent_via": ["expo_push"], "errors": [], "configured": True}):
        ok = client.post("/api/notifications/test", json={"alert_type": "low_12v"})
    assert ok.status_code == 200
    okj = ok.get_json()
    assert okj["sent_via"] == ["expo_push"] and okj["alert_type"] == "low_12v"


def test_security_alert_parked_windows_home_rearm_and_new_issue():
    meta = {}
    ev = notifier.CarAlertEvaluator(lambda k, d=None: meta.get(k, d), lambda k, v: meta.__setitem__(k, v))
    t0 = datetime(2026, 12, 31, 23, 15, 0, tzinfo=notifier.IST)  # quiet hours!
    t1 = datetime(2026, 12, 31, 23, 20, 0, tzinfo=notifier.IST)
    t2 = datetime(2026, 12, 31, 23, 25, 0, tzinfo=notifier.IST)
    t3 = datetime(2026, 12, 31, 23, 30, 0, tzinfo=notifier.IST)

    with patch.object(notifier, "is_configured", return_value=True), \
         patch.object(notifier, "send_notification", return_value={"ok": True, "sent_via": ["webhook"]}) as mock_send:
        # Driving with window open must NOT trigger parked security alert
        assert ev.evaluate(
            {"activity": "driving", "driving_ready": True, "all_locked": False, "any_window_open": True},
            {}, [], [], quiet_hours=True, now=t0,
        ) == []

        # Parked (sleep_mode=0) at Home geofence with Front Right window open MUST fire critical alert immediately (bypasses quiet hours)
        s1 = ev.evaluate(
            {"activity": "parked", "sleep_mode": 0, "all_locked": True, "doors_ok": True,
             "any_window_open": True, "windows": {"front_right": {"open": True, "level": 50}}},
            {"parking": {"geofence": "Home", "away_from_saved": False}}, [], [], quiet_hours=True, now=t0,
        )
        assert len(s1) == 1 and s1[0]["priority"] == "critical"
        assert "Front Right window open" in s1[0]["title"]
        assert "at Home" in mock_send.call_args[0][1]

        # Same issue 5m later does NOT spam
        assert ev.evaluate(
            {"activity": "parked", "sleep_mode": 0, "all_locked": True, "doors_ok": True,
             "any_window_open": True, "windows": {"front_right": {"open": True, "level": 50}}},
            {"parking": {"geofence": "Home"}}, [], [], quiet_hours=True, now=t1,
        ) == []

        # New unsafe condition (boot opened too!) fires IMMEDIATELY even inside 1h cooldown
        s2 = ev.evaluate(
            {"activity": "parked", "sleep_mode": 0, "all_locked": True, "doors_ok": True,
             "any_window_open": True, "trunk_open": True, "windows": {"front_right": {"open": True, "level": 50}}},
            {"parking": {"geofence": "Home"}}, [], [], quiet_hours=True, now=t1,
        )
        assert len(s2) == 1 and "Boot open" in mock_send.call_args[0][1]

        # Car secured -> re-arms immediately
        assert ev.evaluate(
            {"activity": "parked", "sleep_mode": 0, "all_locked": True, "doors_ok": True,
             "any_window_open": False, "trunk_open": False, "hood_open": False, "sunroof_open": False},
            {"parking": {"geofence": "Home"}}, [], [], quiet_hours=True, now=t2,
        ) == []

        # Unlocked again 5m later -> fires immediately!
        s3 = ev.evaluate(
            {"activity": "parked", "sleep_mode": 0, "all_locked": False, "doors_ok": True},
            {"parking": {"geofence": "Home"}}, [], [], quiet_hours=True, now=t3,
        )
        assert len(s3) == 1 and "Doors unlocked" in s3[0]["title"]
