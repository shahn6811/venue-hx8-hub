"""Loopback-only Chrome regression check. Run with python scripts/check_offline_ui.py."""
import logging
import os
from pathlib import Path
import runpy
import socket
import sys
import threading
from unittest.mock import MagicMock

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server
from werkzeug.wrappers import Response

root = Path(__file__).resolve().parents[1]
os.chdir(root)
sys.path.insert(0, str(root))
logging.disable(logging.CRITICAL)
for key in list(os.environ):
    if key.startswith(('VENUE_', 'BLUELINK_', 'TURSO_', 'TELEGRAM_', 'VERCEL', 'NOTIFY_')):
        os.environ.pop(key)


def block(*args, **kwargs):
    raise AssertionError("External network and vehicle disabled")


connect = socket.socket.connect
resolve = socket.getaddrinfo
socket.socket.connect = lambda s, a: connect(s, a) if a[0] in ('127.0.0.1', '::1') else block()
socket.getaddrinfo = lambda h, *a, **k: resolve(h, *a, **k) if h in ('127.0.0.1', 'localhost', '::1') else block()
fixture = runpy.run_path('tests/conftest.py')
import app as hub

assert fixture['_test_data'].name in str(hub.store.db_path)
hub.poller.client = MagicMock()
hub.poller.client.fetch_telemetry.side_effect = block
seen = []
fail_next = []


def handler(env, start):
    path = env['PATH_INFO']
    method = env['REQUEST_METHOD']
    seen.append((path, method))
    if path == '/api/costs' and method == 'POST' and fail_next:
        fail_next.pop()
        assert Response.from_app(hub.app, env).status_code == 201
        return Response('{}', status=500, content_type='application/json')(env, start)
    if path == '/api/documents/file/example.pdf':
        return Response('denied', status=403)(env, start)
    if path.startswith('/api/') and path not in ('/api/costs', '/api/dashboard', '/api/health', '/api/snapshots', '/api/timeline'):
        return Response('{}', content_type='application/json', status=403)(env, start)
    return hub.app(env, start)


server = make_server('127.0.0.1', 0, handler, threaded=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
url = 'http://127.0.0.1:' + str(server.server_port)
stats = """async()=> (await import('/static/js/offline-queue.js')).getQueueStats()"""
submit = """amount => {
    costTitle.value='Fixture';
    costAmount.value=amount;
    costForm.requestSubmit();
}"""


def check(browser, width):
    ctx = browser.new_context(viewport={'width':width, 'height':844}, has_touch=width == 390)
    errors = []
    ctx.on('weberror', lambda error: errors.append(error))
    ctx.add_init_script("if (location.hostname === '127.0.0.1') localStorage.setItem('venue_onboarded','1')")
    p = ctx.new_page()
    p.set_default_timeout(5500)
    p.goto(url+'/?tab=costs')
    p.wait_for_timeout(1100)
    assert p.evaluate("!!navigator.serviceWorker.controller")
    assert p.evaluate("document.documentElement.scrollWidth <= innerWidth")
    t = ctx.new_page()
    t.goto(url+'/')
    t.wait_for_timeout(800)
    p.evaluate("installHelp.click()")
    p.locator('#installDialog').wait_for()
    p.keyboard.press('Escape')
    ctx.set_offline(True)
    p.evaluate(submit, width)
    p.wait_for_timeout(500)
    assert p.evaluate(stats)['total'] == 1
    assert p.locator('#offlineBadge').bounding_box()['height'] >= 44
    p.locator('#offlineBadge').click()
    p.locator('dialog.offline-review[open]').wait_for()
    p.keyboard.press('Escape')
    fail_next.append(True)
    ctx.set_offline(False)
    for _ in range(45):
        p.wait_for_timeout(500)
        if not p.evaluate(stats)['total']:
            break
    assert not p.evaluate(stats)['total']
    with hub.db_mgr.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM costs WHERE amount=?", (width,)).fetchone()[0] == 1
    print(width, 'two-tab replay passed', flush=True)
    p.evaluate("""() => {
        sessionStorage.fixture = crypto.randomUUID();
        savePack.elements.pass.value = sessionStorage.fixture;
        savePack.requestSubmit();
    }""")
    p.wait_for_timeout(1200)
    assert p.evaluate("!!localStorage.getItem('hub-pack-v1')")
    ctx.set_offline(True)
    p.goto(url+'/?tab=fuel')
    p.locator('#unlock').wait_for()
    p.evaluate("""() => {
        pass.value=sessionStorage.fixture;
        sessionStorage.removeItem('fixture');
        unlock.requestSubmit();
    }""")
    p.locator('#lock').wait_for()
    p.locator('#lock').click()
    ctx.set_offline(False)
    p.wait_for_timeout(1400)
    assert p.evaluate("async()=> (await fetch('/api/documents/file/example.pdf')).status") == 403
    p.wait_for_timeout(300)
    assert not p.evaluate("localStorage.getItem('hub-pack-v1')")
    print(width, 'locked shortcut, unlock and revocation passed', flush=True)
    ctx.set_offline(True)
    p.evaluate("signOutBtn.click()")
    for page in (t,p):
        page.locator('#heading').wait_for()
        assert page.evaluate("!!localStorage.getItem('hub-logout-pending')")
    ctx.set_offline(False)
    p.wait_for_timeout(1500)
    assert not p.evaluate("localStorage.getItem('hub-logout-pending')")
    assert ('/logout','POST') in seen
    t.close()
    seen.clear()
    response = p.goto(url+'/?demo=1&tab=reports')
    assert "connect-src 'none'" in response.headers['content-security-policy']
    p.wait_for_timeout(1100)
    assert p.evaluate("document.documentElement.dataset.demo === 'true'")
    assert not any(path.startswith('/api/') for path, method in seen)
    assert p.evaluate("document.querySelectorAll('a[href^=\"/api/\"]').length === 0 || !Array.from(document.querySelectorAll('a[href^=\"/api/\"]')).some(a=>a.offsetWidth)")
    ctx.set_offline(True)
    p.evaluate("exitDemoModeFromTest=>document.querySelector('#demoRibbon button')?.click()")
    p.wait_for_timeout(400)
    assert p.locator('#demoRibbon').is_visible()
    assert not errors, len(errors)
    ctx.close()
    print(width, 'offline logout and demo passed', flush=True)


with sync_playwright() as pw:
    browser = pw.chromium.launch(channel='chrome', headless=True, args=[
        '--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
    for width in (390, 1366):
        check(browser, width)
    browser.close()
server.shutdown()
hub.poller.client.fetch_telemetry.assert_not_called()
