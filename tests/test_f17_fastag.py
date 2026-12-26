"""Comprehensive F-17 FASTag SMS Webhook Auto-Logger tests."""

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from smart_features import parse_fastag_sms
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def test_f17_fastag_auth_proxy_url_form_sms_reversal_and_dedupe(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f17.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    client = hub_app.app.test_client()

    # Reversed/failed FASTag SMS must NOT be logged as debit
    rev = parse_fastag_sms("Your FASTag debit of Rs 150 at Khed Plaza was reversed.")
    assert rev["is_debit"] is False

    # Rotate key respects X-Forwarded-Proto: https
    rot = client.post("/api/webhooks/fastag/rotate-key", headers={"X-Forwarded-Proto": "https"})
    assert rot.status_code == 200
    assert rot.get_json()["webhook_url"].startswith("https://")
    key = rot.get_json()["key"]

    # Unauthorized, query-string ?key= rejected, & non-dict JSON handled cleanly
    assert client.post("/api/webhooks/fastag", json={"text": "FASTag debited Rs 95 at Panvel Plaza"}).status_code == 401
    assert client.post(f"/api/webhooks/fastag?key={key}", json={"text": "FASTag debited Rs 95 at Panvel Plaza"}).status_code == 401
    assert client.post("/api/webhooks/fastag", headers={"X-Fastag-Key": key}, json=["bad"]).status_code == 400

    # Form-encoded `sms` field accepted via X-Fastag-Key header, saved once, duplicate skipped
    sms = "FASTag debited Rs 150.00 at Khalapur Plaza on 2026-12-26 14:20"
    r1 = client.post("/api/webhooks/fastag", headers={"X-Fastag-Key": key}, data={"sms": sms})
    assert r1.status_code == 201
    assert r1.get_json()["saved"] is True

    r2 = client.post("/api/webhooks/fastag", headers={"X-Fastag-Key": key}, data={"message": sms})
    assert r2.status_code == 200
    assert r2.get_json()["duplicate"] is True
