"""Loopback-only Chrome regression check. Run with python scripts/check_overview_ui.py."""
from datetime import datetime, timedelta
import json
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

from time_utils import IST


def stamp(minutes):
    return (datetime.now(IST) - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


client = hub.app.test_client()
empty = client.get('/api/dashboard').get_json()
with hub.db_mgr.connect() as db:
    db.execute("INSERT INTO vehicles(id,name) VALUES(2,'Manual')")
for age in (600, 95, 10):
    hub.store.record_snapshot(dict(vehicle_time=stamp(age), fetched_at=stamp(age), source='cached',
                                   fuel_pct=60, range_km=310, battery_12v_pct=70, sleep_mode=1,
                                   odometer_km=600, all_locked=False, doors_ok=True))
with hub.db_mgr.connect() as db:
    db.execute("UPDATE telemetry_snapshots SET lat=12.34,lon=56.78,location_time=?", (stamp(95),))
primary = client.get('/api/dashboard').get_json()
manual = client.get('/api/dashboard?vehicle_id=2').get_json()
primary['smart']['range_comparison']['real_world_dte_km'] = 270
primary['fuelio']['stats'].update(fuel_cost_per_km=9, tco_per_km=8.8, total_other_expense=0)
manual['analytics']['active_journey'] = {'id': 3, 'start_time': stamp(12)}
mode = 'fail'
unexpected = []


def handler(env, start):
    path = env['PATH_INFO']
    if mode == 'save' and path in ('/api/dashboard', '/api/refuels', '/api/trips'):
        return hub.app(env, start)
    if env['REQUEST_METHOD'] != 'GET' or path.startswith('/api/poll'):
        unexpected.append(path)
        return Response('{}', status=403)(env, start)
    if path == '/api/dashboard':
        data = manual if 'vehicle_id=2' in env['QUERY_STRING'] else primary
        if mode == 'empty':
            data = empty
        if mode == 'slow':
            threading.Event().wait(0.6)
        return Response(json.dumps(data), content_type='application/json',
                        status=503 if mode == 'fail' else 200)(env, start)
    if path.startswith('/api/'):
        return Response('{}', content_type='application/json', status=403)(env, start)
    return hub.app(env, start)


server = make_server('127.0.0.1', 0, handler, threaded=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
url = 'http://127.0.0.1:' + str(server.server_port)


def check(browser, width):
    global mode
    mode = 'fail'
    ctx = browser.new_context(viewport={'width': width, 'height': 844}, has_touch=width == 390, timezone_id='UTC')
    errors = []
    ctx.on('weberror', lambda error: errors.append(error))
    ctx.add_init_script("if(location.hostname==='127.0.0.1')localStorage.setItem('venue_onboarded','1')")
    p = ctx.new_page()
    p.set_default_timeout(5000)
    ev = p.evaluate
    p.goto(url + '/')
    p.locator('#homeRetryBtn').wait_for()
    assert ev("quickAddFuelBtn.disabled && quickAddTripBtn.disabled && forceWakeBtn.disabled")
    mode = 'ok'
    p.locator('#homeRetryBtn').click()
    p.locator('#quickParkMapsBtn').wait_for()
    assert ev("document.documentElement.scrollWidth <= innerWidth")
    assert ev("kpiBatterySub.textContent.includes('Low charge') && homeTcoKm.textContent.includes('Net')")
    assert ev("kpiDustSub.textContent.includes('stale') && quickParkMapsBtn.textContent.includes('stale')")
    assert ev("mobileSync.textContent.includes('Sleep')")
    def open_quick(action):
        if width < 1024:
            p.locator('#mobileQuickFab').click()
            p.locator(f'[data-fab-action="{action}"]').click()
        else:
            p.locator('#quickAddFuelBtn' if action == 'fuel' else '#quickAddTripBtn').click()

    if width == 390:
        assert ev("""[vehicleSelect,homePeriodSelect,chartMetricSelect,chartRangeSelect,mobileQuickFab,
                       quickParkMapsBtn].every(el=>el.offsetHeight>=44)""")
        assert ev("!quickAddFuelBtn.offsetHeight && !quickAddTripBtn.offsetHeight")
        assert ev("getComputedStyle(document.querySelector('.quick-strip')).overflowX==='auto'")
    open_quick('fuel')
    assert ev("!refuelLat.value && !refuelLon.value && refuelOdo.value==='600'")
    fuel_time = ev("refuelTime.value.slice(0,16)")
    ev("refuelModal.classList.add('hidden')")
    open_quick('trip')
    assert ev("tripStartTime.value.replace('T',' ')") in (fuel_time, stamp(0)[:16])
    ev("tripModal.classList.add('hidden')")
    p.select_option('#chartMetricSelect', 'speed')
    assert ev("mainChartEmpty.offsetHeight>0 && mainChartMeta.innerText.includes('0 pts')")
    ev("""async()=> {
        const d=(await import('/static/js/core.js')).state.data;
        d.analytics.total_snapshots=500;
        d.snapshots=Array.from({length:300},(_,i)=>({vehicle_time:new Date(Date.now()-i*30000).toISOString(),
          wheel_speed_kmh:0})).reverse();
    }""")
    p.select_option('#chartRangeSelect', '6h')
    assert ev("!mainChartEmpty.offsetHeight && mainChartMeta.textContent.includes('capped')")
    assert ev("""async()=> {
        const {overviewSegments}=await import('/static/js/maps.js');
        const pts=[0,1,2,65,66,67].map((minute,i)=>({journey_id:[1,1,2,2,null,null][i],
          location_time:new Date(minute*60000).toISOString()}));
        return overviewSegments(pts).map(a=>a.length).join(',')==='2,1,1,1,1';
    }""")

    def confirm_switch():
        btn = p.locator('dialog[open] button', has_text='Switch & Discard')
        if btn.count() and btn.is_visible():
            btn.click()

    other = ctx.new_page()
    other.goto(url+'/')
    other.locator('#quickParkMapsBtn').wait_for()
    p.bring_to_front()
    mode = 'fail'
    p.select_option('#vehicleSelect','2')
    confirm_switch()
    p.locator('#homeRetryBtn').wait_for()
    assert ev("vehicleSelect.value==='1' && kpiOdo.textContent.includes('600')")
    before = ev("localStorage.getItem('hub-last-sync')")
    ev("unitToggleBtn.click();privacyToggleBtn.click()")
    for page in (p, other):
        page.locator('#privacyActiveBanner').wait_for()
        assert page.evaluate("""!quickParkMapsBtn.hasAttribute('href') && !kpiDust.title &&
                              !kpiDust.textContent.includes('12.3400')""")
    assert before == ev("localStorage.getItem('hub-last-sync')")
    other.close()
    ctx.set_offline(True)
    ev("privacyToggleBtn.click()")
    p.select_option('#homePeriodSelect','this_month')
    assert ev("homePeriodSelect.value==='all' && localStorage.getItem('venue_period')!=='this_month'")
    ev("privacyToggleBtn.click()")
    assert ev("!quickParkMapsBtn.hasAttribute('href') && !kpiDust.title")
    ev("privacyToggleBtn.click();const t=Date.now();Date.now=()=>t+7200000")
    p.wait_for_timeout(1250)
    assert ev("activityText.innerText.includes('stale') && alertReadingTime.textContent.includes('stale')")
    assert ev("quickParkMapsBtn.textContent.includes('3h') && kpiDustSub.textContent.includes('3h')")
    mode = 'ok'
    ctx.set_offline(False)
    p.locator('#homeRetryBtn').wait_for(state='hidden')
    mode = 'slow'
    p.select_option('#vehicleSelect','2')
    confirm_switch()
    assert ev("forceWakeBtn.disabled && quickAddFuelBtn.disabled")
    p.locator('#homeNonPrimaryNote').wait_for()
    assert ev("""forceWakeBtn.disabled && drawerWakeBtn.disabled && wakeConfirmProceedBtn.disabled &&
                  refreshCachedBtn.disabled && !activeJourneyBanner.offsetHeight && vehicleSelect.value==='2'""")
    ev("quickAddFuelBtn.click();fetchWeatherBtn.click()")
    assert ev("!refuelLat.value && !refuelLon.value && !refuelOdo.value")
    ev("refuelModal.classList.add('hidden')")
    mode = 'ok'
    p.select_option('#vehicleSelect','1')
    confirm_switch()
    p.locator('#quickParkMapsBtn').wait_for()
    mode = 'empty'
    ev("window.dispatchEvent(new Event('online'))")
    p.locator('#quickParkMapsBtn').wait_for(state='hidden')
    assert ev("!kpiDust.title && !kpiRangeDeltaPill.offsetWidth && !kpiRangeDeltaPill.textContent")
    # Exercise real writes against the isolated Flask/SQLite store.
    mode = 'save'
    p.reload()
    p.locator('#quickParkMapsBtn').wait_for()
    open_quick('fuel')
    with p.expect_response('**/api/refuels') as response:
        ev("""odo => {refuelOdo.value=odo;refuelLiters.value=20;refuelPrice.value=90;
                    refuelCost.value=1800;refuelForm.requestSubmit()}""", 600 + width)
    assert response.value.status == 201, response.value.status
    p.locator('#refuelModal').wait_for(state='hidden')
    open_quick('trip')
    title = f"Local fixture {width}"
    with p.expect_response('**/api/trips') as response:
        ev("name=>{tripTitle.value=name;tripDistKm.value=5;tripForm.requestSubmit()}", title)
    assert response.value.status == 201, response.value.status
    p.locator('#tripModal').wait_for(state='hidden')
    with hub.db_mgr.connect() as db:
        assert db.execute("""SELECT count(*) FROM refuel_events WHERE vehicle_id=1
                          AND odometer_km=? AND lat IS NULL AND lon IS NULL""", (600 + width,)).fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM external_trips WHERE vehicle_id=1 AND title=?", (title,)).fetchone()[0] == 1
    assert not errors, len(errors)
    assert not unexpected, len(unexpected)
    ctx.close()
    print(width, "Overview passed", flush=True)


with sync_playwright() as pw:
    browser = pw.chromium.launch(channel='chrome', headless=True, args=[
        '--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
    for width in (390, 1366):
        check(browser, width)
    browser.close()
server.shutdown()
hub.poller.client.fetch_telemetry.assert_not_called()
