"""Comprehensive F-19 PWA Manifest, Service Worker & Trademark/Privacy tests."""

import app as hub_app


def test_f19_manifest_and_service_worker_hygiene():
    client = hub_app.app.test_client()

    rm = client.get("/manifest.webmanifest")
    assert rm.status_code == 200
    raw = rm.get_data(as_text=True)
    assert "fuelio" not in raw.lower()
    mj = rm.get_json()
    assert mj["display"] == "standalone"
    assert mj["background_color"] == "#07090e"
    assert len(mj["icons"]) >= 3
    assert len(mj["shortcuts"]) >= 3

    rs = client.get("/sw.js")
    assert rs.status_code == 200
    assert "no-cache" in (rs.headers.get("Cache-Control") or "")
    assert "venue-hub-v" in rs.get_data(as_text=True)
