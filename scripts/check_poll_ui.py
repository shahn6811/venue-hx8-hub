"""Run with python -B scripts/check_poll_ui.py from the repository root.
Chrome and Playwright are required. All requests are intercepted before dispatch.
"""
import logging
import os
from pathlib import Path
import runpy
import socket
import sys
from unittest.mock import MagicMock
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path.cwd()))
logging.disable(logging.CRITICAL)
connect = socket.socket.connect


def local_only(sock, addr):
    assert addr[0] in ("127.0.0.1", "::1")
    return connect(sock, addr)


socket.socket.connect = local_only
for name in list(os.environ):
    if name.startswith(("VENUE_", "VERCEL", "BLUELINK_", "TURSO_", "TELEGRAM_", "NOTIFY_")):
        os.environ.pop(name)
sandbox = runpy.run_path("tests/conftest.py")
import app

assert sandbox["_test_data"].name in str(app.store.db_path)
from datetime import datetime
from time_utils import IST
_fresh_ts = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
app.poller.client = MagicMock()
app.poller.client.fetch_telemetry.return_value = {"snapshot": {
    "vehicle_time": _fresh_ts, "fetched_at": _fresh_ts, "source": "cached",
    "battery_12v_pct": 84, "sleep_mode": 1}}
app.poller.client.fetch_official_trips.return_value = {}
client = app.app.test_client()
os.environ["VERCEL"] = "1"
assert client.post("/api/poll", json={"scheduled": True, "force": False}).status_code == 200


def check(browser, width, cooldown=False):
    context = browser.new_context(viewport={"width": width, "height": 844}, service_workers="block",
                                  color_scheme="dark", has_touch=width == 390)
    page = context.new_page()
    errors, writes, pending = [], [], []
    fail = set()
    page.on("pageerror", lambda e: errors.append(type(e).__name__))

    def route(r):
        req = r.request
        url = urlsplit(req.url)
        if url.hostname != "fixture.invalid":
            return r.abort()
        path = url.path
        if req.method != "GET":
            writes.append(path)
            if path not in ("/api/poll", "/api/settings") or (
                    path == "/api/poll" and req.post_data_json.get("force") is not False):
                errors.append("unexpected write")
                return r.abort()
        if path in fail:
            return r.fulfill(status=503, json={"error": "Offline"})
        if path == "/api/poll" and "delay" in fail:
            return pending.append(r)
        response = client.open(path + ("?" + url.query if url.query else ""), method=req.method,
                               data=req.post_data, content_type=req.headers.get("content-type"))
        r.fulfill(status=response.status_code, content_type=response.content_type, body=response.get_data())

    context.route("**/*", route)
    page.set_default_timeout(4500)
    page.add_init_script("localStorage.setItem('venue_onboarded','1')")
    page.goto("https://fixture.invalid/")
    page.wait_for_function("document.getElementById('autoPollToggleBtn').textContent === 'Cloud'")
    assert page.evaluate("document.body.scrollWidth <= innerWidth")
    mobile = width == 390
    wake = "#drawerWakeBtn" if mobile else "#forceWakeBtn"
    if mobile:
        page.tap("#mobileMoreBtn")
    if cooldown:
        assert page.is_disabled(wake)
    else:
        page.click(wake)
        assert page.is_visible("#wakeConfirmModal")
        page.wait_for_timeout(350)
        assert page.locator("#wakeConfirmProceedBtn").bounding_box()["height"] >= 44
        assert page.evaluate("document.activeElement.id") == "wakeConfirmCancelBtn"
        page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement.id") == "wakeConfirmProceedBtn"
        page.keyboard.press("Escape")
        assert not page.is_visible("#wakeConfirmModal")
        assert not writes
        page.click("#refreshCachedBtn")
        page.wait_for_function("!document.getElementById('refreshCachedBtn').disabled")
        assert writes == ["/api/poll"]
        if mobile:
            page.tap("#mobileMoreBtn")
        auto = "#drawerAutoBtn" if mobile else "#autoPollToggleBtn"
        for target in ["false", "true"]:
            page.click(auto)
            page.wait_for_function("v => document.getElementById('autoPollToggleBtn').getAttribute('aria-pressed') === v", arg=target)
        fail.add("/api/settings")
        page.click(auto)
        page.get_by_text("Save unconfirmed", exact=False).first.wait_for(state="attached")
        fail.clear()
        page.keyboard.press("Escape")
        page.click("#openSettingsBtn")
        page.fill("#setForceCooldown", "2")
        assert not page.evaluate("document.getElementById('settingsForm').checkValidity()")
        page.keyboard.press("Escape")
        page.locator("#confirmDialog").wait_for(state="visible")
        page.click("#confirmDialogOk")
        page.locator("#confirmDialog").wait_for(state="hidden")
        context.set_offline(True)
        page.locator("#syncWarning").wait_for(state="visible")
        context.set_offline(False)
        page.locator("#syncWarning").wait_for(state="hidden")
        fail.add("/api/dashboard")
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        page.locator("#syncWarning").wait_for(state="visible")
        fail.clear()
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        page.locator("#syncWarning").wait_for(state="hidden")
        fail.add("delay")
        page.click("#refreshCachedBtn")
        page.wait_for_timeout(1200)
        assert page.is_disabled("#forceWakeBtn") and pending
        page.evaluate("document.getElementById('openOnboardingBtn').click()")
        page.click("#onboardDemoBtn")
        page.locator("#demoRibbon").wait_for(state="visible")
        before = page.inner_text("#headerVehicleTitle")
        d = client.get("/api/dashboard").get_json()
        d["fuelio"]["vehicles"] = [{"name": "Private fixture", "id": 1}]
        while pending:
            try:
                pending.pop().fulfill(json={"dashboard": d, "result": {"ok": True}})
            except Exception:
                pass
        page.wait_for_timeout(200)
        assert page.is_visible("#demoRibbon") and page.inner_text("#headerVehicleTitle") == before
        count = len(writes)
        page.click("#openSettingsBtn")
        page.evaluate("document.getElementById('settingsForm').requestSubmit()")
        page.wait_for_timeout(250)
        assert len(writes) == count
    assert not errors, errors
    context.close()
    print("PASS", width, "cooldown" if cooldown else "sync, controls, validation and demo isolation")


with sync_playwright() as pw:
    browser = pw.chromium.launch(channel="chrome", headless=True,
                                 args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
    for protected in [False, True]:
        if protected:
            assert app.store.reserve_wake(120)
        for size in [1366, 390]:
            check(browser, size, protected)
    browser.close()
assert all(call.kwargs["force"] is False for call in app.poller.client.fetch_telemetry.call_args_list)
