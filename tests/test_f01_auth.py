"""Comprehensive F-01 Auth, Session, Mobile Token, Lockout & Security Middleware tests."""

import time

import app as hub_app


def _reset_limits():
    with hub_app.db_mgr._lock, hub_app.db_mgr.connect() as conn:
        conn.execute("DELETE FROM auth_lockouts")
    hub_app.store.set_runtime_meta("auth_token_epoch", 0)


def test_f01_web_login_logout_and_app_meta(monkeypatch):
    monkeypatch.setenv("VENUE_PASSCODE", "Venue#2026")
    _reset_limits()
    client = hub_app.app.test_client()

    # Unauthenticated favicon should not redirect to /login
    fav = client.get("/favicon.ico")
    assert fav.status_code == 200

    # Unauthenticated dashboard returns 401; HTML root redirects to /login
    assert client.get("/api/dashboard").status_code == 401
    assert client.get("/").status_code == 302

    # Cross-site POST /login blocked (Login CSRF / lockout DoS guard)
    cs = client.post("/login", data={"passcode": "wrong"}, headers={"Sec-Fetch-Site": "cross-site"})
    assert cs.status_code == 403

    # Happy path alphanumeric passcode login
    ok = client.post("/login", data={"passcode": "Venue#2026"}, follow_redirects=False)
    assert ok.status_code == 302
    assert ok.headers["Location"].endswith("/")

    dash = client.get("/api/dashboard?limit=50")
    assert dash.status_code == 200
    assert dash.get_json()["app_meta"]["passcode_enabled"] is True

    # Logout via JSON POST clears session cleanly
    lo = client.post("/logout", headers={"Accept": "application/json"})
    assert lo.status_code == 200
    assert lo.get_json() == {"ok": True}
    assert client.get("/api/dashboard").status_code == 401


def test_f01_mobile_token_lifecycle_and_negative_inputs(monkeypatch):
    monkeypatch.setenv("VENUE_PASSCODE", "SecretPass!99")
    _reset_limits()
    client = hub_app.app.test_client()

    # Null, empty, whitespace, and oversized inputs all rejected with 401
    assert client.post("/api/auth/login", json={"passcode": None}).status_code == 401
    assert client.post("/api/auth/login", json={"passcode": "   "}).status_code == 401
    assert client.post("/api/auth/login", json={"passcode": "x" * 300}).status_code == 401
    assert client.post("/api/auth/login", data="not-json", content_type="application/json").status_code == 401

    # Valid login returns signed vm1. token
    r = client.post("/api/auth/login", json={"passcode": "SecretPass!99"})
    assert r.status_code == 200
    tok = r.get_json()["token"]
    assert tok.startswith("vm1.")

    # Use a fresh client with Bearer token only (no cookies)
    tok_client = hub_app.app.test_client()
    assert tok_client.get("/api/summary", headers={"Authorization": f"Bearer {tok}"}).status_code == 200

    # Tampered signature rejected
    bad_tok = tok[:-2] + ("aa" if tok[-2:] != "aa" else "bb")
    assert tok_client.get("/api/summary", headers={"Authorization": f"Bearer {bad_tok}"}).status_code == 401

    # Expired token rejected
    exp_tok = hub_app._issue_mobile_token("SecretPass!99", ttl_s=-10)
    assert tok_client.get("/api/summary", headers={"Authorization": f"Bearer {exp_tok}"}).status_code == 401

    # Rotating VENUE_PASSCODE immediately revokes previous mobile token
    monkeypatch.setenv("VENUE_PASSCODE", "RotatedPass!00")
    assert tok_client.get("/api/summary", headers={"Authorization": f"Bearer {tok}"}).status_code == 401
    _reset_limits()


def test_f01_lockout_sets_retry_after_header(monkeypatch):
    monkeypatch.setenv("VENUE_PASSCODE", "LockTest123")
    _reset_limits()
    client = hub_app.app.test_client()
    ip_hdr = {"X-Real-IP": "203.0.113.77"}

    for _ in range(7):
        r = client.post("/api/auth/login", json={"passcode": "wrong"}, headers=ip_hdr)
        assert r.status_code == 401

    locked = client.post("/api/auth/login", json={"passcode": "wrong"}, headers=ip_hdr)
    assert locked.status_code == 429
    assert int(locked.headers.get("Retry-After") or "0") > 0

    blocked_next = client.post("/api/auth/login", json={"passcode": "LockTest123"}, headers=ip_hdr)
    assert blocked_next.status_code == 429
    assert int(blocked_next.headers.get("Retry-After") or "0") > 0
    _reset_limits()


def test_p2_log_redaction_nostore_headers_and_secret_flag(monkeypatch):
    import logging
    from logger_setup import _SecretRedactionFilter

    # P2-02: extended redaction filter strips fastag/api/passcode/secret values
    filt = _SecretRedactionFilter()
    rec = logging.LogRecord(
        "venue_hub", logging.INFO, "", 1,
        "x-fastag-key: fk123 fastag_key=fk456 api_key=ak789 passcode=pc000 secret=sc111",
        (), None,
    )
    assert filt.filter(rec)
    for leak in ("fk123", "fk456", "ak789", "pc000", "sc111"):
        assert leak not in rec.getMessage()

    # P2-03 & P2-04: no-store cache headers on auth/key-rotate routes + secret_key_configured flag
    monkeypatch.setenv("VENUE_PASSCODE", "CacheTest123")
    monkeypatch.delenv("FLASK_SECRET_KEY", raising=False)
    _reset_limits()
    client = hub_app.app.test_client()
    r_login = client.post("/api/auth/login", json={"passcode": "CacheTest123"})
    assert r_login.status_code == 200
    assert r_login.headers.get("Cache-Control") == "private, no-store"
    tok_hdr = {"Authorization": f"Bearer {r_login.get_json()['token']}"}

    r_sig = client.post("/api/auth/signed-url", json={"path": "/api/documents/file/x.pdf"}, headers=tok_hdr)
    assert r_sig.headers.get("Cache-Control") == "private, no-store"

    r_rot = client.post("/api/webhooks/fastag/rotate-key", headers=tok_hdr)
    assert r_rot.headers.get("Cache-Control") == "private, no-store"

    r_dash = client.get("/api/dashboard", headers=tok_hdr)
    assert r_dash.status_code == 200
    assert r_dash.get_json()["app_meta"]["secret_key_configured"] is False

    r_out = client.post("/api/auth/logout", headers=tok_hdr)
    assert r_out.headers.get("Cache-Control") == "private, no-store"
    _reset_limits()
