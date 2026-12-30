"""Loopback-only journeys checks. Run from repo root with Playwright and Chrome."""
import logging
import os
from pathlib import Path
import runpy
import socket
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from unittest.mock import MagicMock
logging.disable(logging.CRITICAL)
for k in list(os.environ):
 if k.startswith(('VENUE_', 'BLUELINK_', 'TURSO_', 'TELEGRAM_', 'VERCEL', 'NOTIFY_')): os.environ.pop(k)
def block(*a,**k):raise AssertionError("Network disabled")
connect=socket.socket.connect
resolve=socket.getaddrinfo
socket.socket.connect=lambda s,a:connect(s,a) if a[0] in ('127.0.0.1','::1') else block()
socket.getaddrinfo=lambda h,*a,**k:resolve(h,*a,**k) if h in ('127.0.0.1','::1','localhost') else block()
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server
from werkzeug.wrappers import Response
import time

fixture = runpy.run_path("tests/conftest.py")
import app as hub

assert fixture["_test_data"].name in str(hub.store.db_path)
hub.poller.client = MagicMock()
hub.poller.client.fetch_telemetry.side_effect = block
hub.poller.trigger_wake = MagicMock(side_effect=block)
helpers = runpy.run_path("tests/test_f09_trips.py")
helpers["_cached_history"]([(-90,100,20),(-88,101,20),(-86,101,-2),(-83,103,25),(-81,105,25)])
history = helpers["_history"]
with hub.store._connect() as db:
    db.execute("INSERT INTO vehicles(id,name) VALUES(2,'Second')")
    for i, key in enumerate(("start_time", "end_time")):
        db.execute("INSERT INTO location_points(location_time,lat,lon,point_source) VALUES(?,?,72,'vehicle')",
                   (history()[0][key],12.34+i*0.001))
hub.store.rebuild_journeys()
client = hub.app.test_client()
for i in (1,2):
    assert client.post("/api/trips", json=dict(title="Test "+str(i), vehicle_id=1,
        start_time="2025-01-0"+str(3-i)+" 10:00:17", duration_min=20, distance_km=7,
        notes="Private fixture",start_name="Fixture Town",start_lat=12,start_lon=72,
        end_lat=13,end_lon=73)).status_code == 201

seen = []
def handler(env, start):
    path = env["PATH_INFO"]
    if path.startswith("/api/"):
        seen.append(path)
        if not path.startswith(("/api/dashboard","/api/trips","/api/journeys","/api/health","/api/settings","/api/snapshots")):
            return Response("{}",status=403)(env,start)
        if path == "/api/journeys/1" and env["REQUEST_METHOD"] == "PATCH":
            time.sleep(1.25)
    return hub.app(env,start)

def wait(page, predicate):
    for _ in range(70):
        if page.evaluate(predicate):
            return
        page.wait_for_timeout(100)
    raise AssertionError(predicate)

server = make_server("127.0.0.1",0,handler,threaded=True)
threading.Thread(target=server.serve_forever,daemon=True).start()
url = "http://127.0.0.1:"+str(server.server_port)
with sync_playwright() as pw:
    browser = pw.chromium.launch(channel="chrome",headless=True,args=[
        "--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])
    for width in (390,1366):
        ctx = browser.new_context(viewport={"width":width,"height":844},has_touch=width==390)
        ctx.add_init_script("if(location.hostname==='127.0.0.1')localStorage.setItem('venue_onboarded','1')")
        p = ctx.new_page()
        errors = []
        p.on("pageerror",lambda e: errors.append(e))
        p.set_default_timeout(6500)
        ev = p.evaluate

        def go():
            p.goto(url+"/?tab=journeys")
            p.locator('[data-tsrc="manual"]').first.wait_for()
            p.wait_for_timeout(450)

        def select():
            p.locator('[data-tsrc="manual"]').first.click()
            wait(p,"journeyDetailPanel.offsetHeight && journeyNotesInput.value")
            p.wait_for_timeout(250)

        go()
        p.locator('[data-tsrc="bluelink"]').last.click()
        wait(p,"playbackBar.offsetHeight>0")
        ev("playToggleBtn.click()")
        wait(p,"playToggleBtn.innerText==='Pause'")
        ev("playSlider.value=1;playSlider.dispatchEvent(new Event('input'))")
        assert ev("playToggleBtn.innerText==='Play' && routeEvidence.textContent.includes('Recorded GPS')")
        assert p.request.get(url+'/api/journeys/1/export.gpx').ok
        ev("applyQuickMergeBtn.click()")
        wait(p,"confirmDialog.open")
        assert ev("confirmDialogBody.textContent.includes('2 to 1')")
        ev("confirmDialogCancel.click()")
        assert len(history()) == 2
        select()
        assert ev("playbackBar.offsetHeight===0 && routeEvidence.innerText.includes('Endpoints')")
        if width==390:
            assert ev("journeyDetailPanel.getBoundingClientRect().top<innerHeight && document.documentElement.scrollWidth===390")
            assert ev("[tripSearchInput,rebuildJourneysBtn,openAddTripBtn,document.querySelector('[data-trip-filter]'),document.querySelector('[data-trip-sub]')].every(x=>x.offsetHeight>=44)")
        ev("editTripBtn.click()")
        wait(p,"document.activeElement===tripTitle")
        p.keyboard.press("Tab")
        assert ev("tripModal.contains(document.activeElement)")
        other = ctx.new_page()
        other.goto(url+"/")
        other.wait_for_timeout(850)
        other.evaluate("privacyToggleBtn.click()")
        wait(p,"!tripModal.offsetHeight && !tripStartLat.value && !tripNotes.value && !tripStartName.value && !journeyNotesInput.value && saveJourneyMetaBtn.disabled")
        other.evaluate("privacyToggleBtn.click()")
        other.close()
        go()
        select()
        with p.expect_response(lambda r:r.request.method=="PATCH") as response:
            ev("journeyNotesInput.value='Race fixture';saveJourneyMetaBtn.click()")
            p.wait_for_timeout(140)
            p.locator('[data-tsrc="manual"]').nth(1).click()
        assert response.value.ok
        p.wait_for_timeout(350)
        ev("editTripBtn.click()")
        assert ev("tripEditId.value==='2' && document.querySelector('.trip-card.is-selected').dataset.tid==='2'")
        p.keyboard.press("Escape")
        wait(p,"!tripModal.offsetHeight && document.activeElement===editTripBtn")
        go()
        select()
        ev("editTripBtn.click();tripTitle.value='Changed '+innerWidth;tripForm.requestSubmit()")
        wait(p,"!tripModal.offsetHeight && journeyLabelInput.value==='Changed '+innerWidth")
        p.fill("#tripSearchInput","nomatch")
        wait(p,"!journeyDetailPanel.offsetHeight && !deleteTripBtn.offsetHeight && !document.querySelector('[data-tid]')")
        p.fill("#tripSearchInput","")
        ev("openAddTripBtn.click();tripTitle.value='Created';tripDistKm.value='3';tripDurMin.value='15';tripForm.requestSubmit()")
        wait(p,"!tripModal.offsetHeight && tripsGroupedList.textContent.includes('Created')")
        ev("document.querySelector('[data-tsrc=manual]').click()")
        wait(p,"journeyLabelInput.value==='Created'")
        ev("deleteTripBtn.click()")
        wait(p,"confirmDialog.open")
        ev("confirmDialogOk.click()")
        wait(p,"!tripsGroupedList.textContent.includes('Created')")
        ev("document.querySelector('[data-trip-sub=compare]').click();cmpTripA.value='manual:1';cmpTripB.value='manual:2';runCompareBtn.click()")
        wait(p,"compareResultGrid.children.length===2")
        p.select_option("#vehicleSelect","2")
        ev("if(confirmDialog.open)confirmDialogOk.click()")
        wait(p,"cmpTripA.options.length===0 && compareResultGrid.children.length<2")
        p.goto(url+"/?tab=journeys&demo=1")
        p.locator("[data-tid]").first.click()
        p.locator("#journeyDetailPanel").wait_for()
        ev("document.querySelector('[data-trip-sub=compare]').click();runCompareBtn.click()")
        wait(p,"compareResultGrid.children.length===2")
        if width==1366:
            ctx.clear_cookies()
            ev("localStorage.clear();sessionStorage.clear()")
            go()
            ev("applyQuickMergeBtn.click()")
            wait(p,"confirmDialog.open")
            ev("confirmDialogOk.click()")
            wait(p,"document.querySelectorAll('[data-tsrc=bluelink]').length===1")
            assert len(history())==1
        assert not errors, "Unexpected browser error"
        print(width,"passed")
        ctx.close()
    browser.close()
server.shutdown()
assert not any(x.startswith("/api/poll") for x in seen)
hub.poller.client.fetch_telemetry.assert_not_called()
hub.poller.trigger_wake.assert_not_called()
