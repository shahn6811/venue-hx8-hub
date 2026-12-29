"""Chrome regression checks against an isolated in-process Flask app. No real GPS or vehicle access."""
from pathlib import Path
import sys
sys.path.insert(0,str(Path.cwd()))
import os,runpy,socket,logging
def block(*a,**k): raise AssertionError("no network")
original=socket.socket.connect
socket.socket.connect=lambda self,address:original(self,address) if address[0] in ('127.0.0.1','::1') else block()
socket.getaddrinfo=block
logging.disable(logging.CRITICAL)
os.environ['PYTHONDONTWRITEBYTECODE']='1'
for k in list(os.environ):
    if k.startswith(('VENUE_','BLUELINK_','TURSO_','TELEGRAM_','VERCEL','NOTIFY_')):os.environ.pop(k)
tmp=runpy.run_path('tests/conftest.py')
import app as hub
from unittest.mock import MagicMock
assert tmp['_test_data'].name in str(hub.store.db_path)
hub.poller.client=MagicMock()
hub.poller.client.fetch_telemetry.side_effect=block
c=hub.app.test_client()

from playwright.sync_api import sync_playwright
from urllib.parse import urlsplit
import time
assert c.get("/api/tracking").status_code==403
hub.store.set_runtime_meta("feature_flags",{"hybrid_gps":True})
now=int(time.time()*1000)
hub.store.record_snapshot(dict(vehicle_time="2025-12-20 12:00:00",fetched_at="2025-12-20 12:00:00",source="cached",odometer_km=1200,sleep_mode=1,location=dict(lat=20,lon=70,location_time="2025-12-20 12:00:00")))
point=dict(trip="phone_fixture_01", t=now-10000, lat=21, lon=71, a=12, s=30)
assert c.post('/api/tracking',json=dict(points=[point])).status_code==200
with sync_playwright() as pw:
    b=pw.chromium.launch(channel='chrome',headless=True,args=['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND'])
    for w in (390,1366):
        ctx=b.new_context(viewport={'width':w,'height':844},service_workers='block',color_scheme='dark',has_touch=w==390)
        page=ctx.new_page()
        page.set_default_timeout(4500)
        errors=[]; tiles=[]; reads=[]; posts=[]
        def route(r):
            req=r.request;url=urlsplit(req.url);p=url.path
            if url.hostname!='fixture.invalid':
                if url.hostname.endswith('tile.openstreetmap.org'):tiles.append(1)
                return r.abort()
            if p=='/api/poll':errors.append('poll');return r.abort()
            if req.method!='GET':
                if p=='/api/tracking':posts.append(len(req.post_data_json['points']));return r.fulfill(json={'accepted':posts[-1]})
                return r.abort()
            reads.append(p)
            res=c.get(p+('?' +url.query if url.query else ''))
            r.fulfill(status=res.status_code,content_type=res.content_type,body=res.get_data())
        ctx.route("**/*",route)
        page.on("pageerror",lambda e:errors.append(type(e).__name__))
        page.add_init_script("""localStorage.setItem('venue_onboarded','1');Object.defineProperty(navigator,'geolocation',{value:{watchPosition:(cb,err)=>{window.geo=cb;window.deny=err;return 1},clearWatch:()=>{}}})""")
        page.add_init_script(f"localStorage.setItem('venue_theme', '{'light' if w==390 else 'dark'}')")
        page.goto("https://fixture.invalid/phone-gps")
        page.wait_for_function("document.querySelector('#network').textContent.startsWith('Synced')")
        print(w,'overflow,button heights,tooltip count',page.evaluate("[document.body.scrollWidth-innerWidth,...['mask','fit','enable','manual'].map(id=>document.getElementById(id).offsetHeight),document.querySelectorAll('.leaflet-tooltip').length]"))
        assert page.evaluate("document.body.scrollWidth<=innerWidth && ['fit','mask','enable','manual'].every(id=>document.getElementById(id).offsetHeight>=44)")
        assert page.locator('.leaflet-tooltip').count()==2
        assert not tiles
        page.select_option('#trips',point['trip'])
        page.get_by_text("Hidden in history").wait_for()
        assert page.locator('.leaflet-tooltip').count()==1
        page.click('#fit')
        page.click('#manual')
        page.evaluate('window.deny({code:1})')
        assert page.is_visible('#manual')
        ctx.set_offline(True)
        page.click('#manual')
        page.evaluate("window.geo({timestamp:Date.now(),coords:{accuracy:10,latitude:20,longitude:72,speed:5}})")
        page.on('dialog',lambda d:d.accept())
        page.click('#mask')
        assert page.is_visible('#discard')
        ctx.set_offline(False)
        page.wait_for_timeout(150)
        assert not posts
        page.reload()
        page.wait_for_timeout(300)
        assert page.inner_text('#mask')=='Show map'
        page.evaluate("window.dispatchEvent(new Event('online'))")
        page.wait_for_timeout(250)
        assert not posts
        page.click('#mask')
        page.wait_for_timeout(350)
        assert posts == [2]
        page.evaluate("localStorage.setItem('venue_privacy','1')")
        tiles.clear()
        page.goto('https://fixture.invalid/')
        page.wait_for_timeout(1100)
        print('private overview paths/tiles/errors',page.locator('#overviewMap svg path').count(),len(tiles),errors)
        assert not tiles and not errors and not page.locator('#overviewMap svg path').count()
        assert page.is_hidden('#quickParkMapsBtn')
        assert page.inner_text('#overviewMap')=='Location hidden in privacy mode'
        page.evaluate("document.getElementById('privacyToggleBtn').click()")
        page.locator('#quickParkMapsBtn').wait_for()
        assert 'stale' in page.inner_text('#quickParkMapsBtn')
        assert not errors
        # Reproduce an upload response arriving while the offline queue is full.
        page.evaluate("localStorage.setItem('venue_privacy','0')")
        pending = []
        received = []
        def delayed(route):
            if route.request.method == "GET":
                return route.fallback()
            batch = route.request.post_data_json["points"]
            received.extend(batch)
            if len(received)==60:
                pending.append(route)
            else:
                route.fulfill(json={"accepted":len(batch)})
        page.route("**/api/tracking**", delayed)
        page.evaluate("""sessionStorage.setItem('phone-trip-outbox-v1',JSON.stringify({
                    account:'',points:Array.from({length:720},(_,i)=>({trip:'original_trip',lat:20,lon:70,a:10,s:20,t:Date.now()-6000*(721-i)}))
        }))""")
        page.goto("https://fixture.invalid/phone-gps")
        page.click("#manual")
        page.evaluate("window.geo({timestamp:Date.now(),coords:{accuracy:8,latitude:21,longitude:70,speed:2}})")
        assert pending
        pending.pop().fulfill(json={"accepted":60})
        page.wait_for_function("JSON.parse(sessionStorage.getItem('phone-trip-outbox-v1')).points.length===0")
        assert len(received)==721 and len({p["t"] for p in received})==721
        assert received[-1]["trip"]!="original_trip"
        assert not errors
        ctx.close()
    b.close()
