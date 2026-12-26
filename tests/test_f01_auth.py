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
