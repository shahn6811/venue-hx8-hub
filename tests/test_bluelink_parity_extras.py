"""Unit tests for Bluelink-parity free/read-only extras: Around POIs & Climate/Defrost."""

from unittest.mock import Mock

import app as hub_app
import external_apis as ext
from telemetry_store import _extract_climate_extras


def test_nearby_poi_categories_and_non_fuel_skips_geoapify(monkeypatch):
    seen = {}

    def fake_overpass(query, *, timeout, max_attempts, resilient):
        seen["query"] = query
        return {
            "elements": [
                {"lat": 25.43, "lon": 83.67, "tags": {"name": "Hyundai Service Hub", "shop": "car_repair"}},
                {"lat": 25.48, "lon": 83.71, "tags": {"name": "Far Dealer", "shop": "car"}},
            ]
        }

    geo_spy = Mock(side_effect=AssertionError("Geoapify must not run for non-fuel categories"))
    monkeypatch.setattr(ext, "_fetch_overpass_with_mirrors", fake_overpass)
    monkeypatch.setattr(ext, "_fetch_geoapify_stations", geo_spy)

    res = ext.fetch_nearby_stations(25.43, 83.67, radius_m=50000, resilient=True, category="dealer")
    assert 'Hyundai' in seen["query"]
    assert "around:30000" in seen["query"]
    assert len(res) == 2
    assert res[0]["name"] == "Hyundai Service Hub"
    assert res[0]["category"] == "dealer"
    geo_spy.assert_not_called()


def test_api_stations_nearby_validates_category_and_clamps_radius(monkeypatch):
    captured = {}

    def fake_fetch(lat, lon, radius_m=8000, *, resilient=False, category="fuel"):
        captured.update({"lat": lat, "lon": lon, "radius_m": radius_m, "category": category})
        return [{"name": "NH Highway Dhaba", "brand": "Eat & Drink", "category": category, "lat": lat, "lon": lon, "distance_km": 1.2}]

    monkeypatch.setattr(hub_app, "fetch_nearby_stations", fake_fetch)
    monkeypatch.setattr(hub_app, "get_feature_flags", lambda *_: {"external_location": True, "geo_resilience": False})
    c = hub_app.app.test_client()

    bad = c.post("/api/stations/nearby", json={"lat": 25.4, "lon": 83.6, "category": "hack"})
    assert bad.status_code == 400

    ok = c.post("/api/stations/nearby", json={"lat": 25.4, "lon": 83.6, "radius_m": 99999, "category": "food"})
    assert ok.status_code == 200
    body = ok.get_json()
    assert body["category"] == "food"
    assert body["radius_m"] == 30000
    assert captured["radius_m"] == 30000
    assert captured["category"] == "food"


def test_extract_climate_extras_unknown_and_nested():
    assert _extract_climate_extras(None) == {"front_defrost": None, "rear_defrost": None, "ac_on": None}
    assert _extract_climate_extras("{}") == {"front_defrost": None, "rear_defrost": None, "ac_on": None}
    nested = '{"Cabin":{"HVAC":{"Defrost":{"Front":{"State":1},"Rear":{"State":0}},"Row1":{"Driver":{"AirControl":{"State":1}}}}}}'
    assert _extract_climate_extras(nested) == {"front_defrost": True, "rear_defrost": False, "ac_on": True}
    flat = '{"defrost": 0, "sideBackWindowHeat": 1, "airCtrlOn": 0}'
    assert _extract_climate_extras(flat) == {"front_defrost": False, "rear_defrost": True, "ac_on": False}
