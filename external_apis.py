"""
External API helpers for Fuelio Pro features:
- Zero-key defaults: Open-Meteo weather + air quality, OpenStreetMap Overpass/Nominatim, OSRM
- Optional feature-flagged enhancements: persistent DB cache, Overpass mirror fallback,
  Geoapify / LocationIQ geocoding & fuel POIs, OpenRouteService / Mappls routing, TollGuru tolls.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.parse
import urllib.request

from time_utils import IST
_EXT_CACHE: Dict[str, Tuple[float, Any]] = {}
_PERSIST_GET: Optional[Callable[[str], Optional[Tuple[float, Any]]]] = None
_PERSIST_SET: Optional[Callable[[str, float, Any], None]] = None
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MB cap against oversized external responses
_USER_AGENT = "VenueHX8-TelemetryHub/3.3 (personal-vehicle-hub)"

_OVERPASS_MIRRORS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)


def set_external_cache_backend(
    getter: Optional[Callable[[str], Optional[Tuple[float, Any]]]],
    setter: Optional[Callable[[str, float, Any], None]],
) -> None:
    """Attach optional persistent SQLite/Turso cache so Vercel cold starts stay warm."""
    global _PERSIST_GET, _PERSIST_SET
    _PERSIST_GET = getter
    _PERSIST_SET = setter


def _cache_key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]


def _get_cached(url: str, *, persistent: bool = False) -> Optional[Any]:
    now_mono = time.monotonic()
    cached = _EXT_CACHE.get(url)
    if cached and cached[0] > now_mono:
        return cached[1]
    if persistent and _PERSIST_GET is not None:
        try:
            row = _PERSIST_GET(_cache_key(url))
            if row and row[0] > time.time():
                ttl_left = max(1.0, row[0] - time.time())
                _EXT_CACHE[url] = (now_mono + ttl_left, row[1])
                return row[1]
        except Exception:
            pass
    return None


def _set_cached(url: str, data: Any, cache_ttl_s: int, *, persistent: bool = False) -> None:
    if cache_ttl_s <= 0:
        return
    now_mono = time.monotonic()
    if len(_EXT_CACHE) >= 200:
        expired = [k for k, (exp, _) in _EXT_CACHE.items() if exp <= now_mono]
        for k in expired:
            _EXT_CACHE.pop(k, None)
        if len(_EXT_CACHE) >= 200:
            oldest_k = min(_EXT_CACHE, key=lambda k: _EXT_CACHE[k][0])
            _EXT_CACHE.pop(oldest_k, None)
    _EXT_CACHE[url] = (now_mono + cache_ttl_s, data)
    if persistent and _PERSIST_SET is not None:
        try:
            _PERSIST_SET(_cache_key(url), time.time() + cache_ttl_s, data)
        except Exception:
            pass

_WMO_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog", 51: "Light drizzle", 53: "Drizzle", 55: "Dense drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain", 71: "Light snow", 73: "Snow",
    80: "Rain showers", 81: "Heavy showers", 82: "Violent showers",
    95: "Thunderstorm", 96: "Thunderstorm w/ hail", 99: "Severe thunderstorm",
}


def _http_get_json(
    url: str,
    timeout: float = 10.0,
    cache_ttl_s: int = 0,
    max_attempts: int = 2,
    *,
    persistent_cache: bool = False,
    headers: Optional[Dict[str, str]] = None,
) -> Any:
    if cache_ttl_s > 0:
        hit = _get_cached(url, persistent=persistent_cache)
        if hit is not None:
            return hit
    last_exc: Optional[Exception] = None
    attempts = max(1, min(3, int(max_attempts)))
    req_headers = {"User-Agent": _USER_AGENT}
    if headers:
        req_headers.update(headers)
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw_bytes) > _MAX_RESPONSE_BYTES:
                    raise ValueError("External API response exceeded 5 MB safety cap.")
                data = json.loads(raw_bytes.decode("utf-8"))
            if cache_ttl_s > 0:
                _set_cached(url, data, cache_ttl_s, persistent=persistent_cache)
            return data
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                time.sleep(0.5)
    raise last_exc  # type: ignore[misc]


def _http_post_json(
    url: str,
    payload: Dict[str, Any],
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 12.0,
) -> Any:
    req_headers = {"User-Agent": _USER_AGENT, "Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    raw = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw_bytes = resp.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw_bytes) > _MAX_RESPONSE_BYTES:
            raise ValueError("External API response exceeded 5 MB safety cap.")
        return json.loads(raw_bytes.decode("utf-8"))


def _aqi_category(us_aqi: Optional[float]) -> str:
    if us_aqi is None:
        return "Unknown"
    v = float(us_aqi)
    if v <= 50:
        return "Good"
    if v <= 100:
        return "Moderate"
    if v <= 150:
        return "Unhealthy (Sensitive)"
    if v <= 200:
        return "Unhealthy"
    if v <= 300:
        return "Very Unhealthy"
    return "Hazardous"


def fetch_air_quality(lat: float, lon: float, *, persistent_cache: bool = True) -> Dict[str, Any]:
    """Fetch outdoor PM2.5, PM10, and AQI from Open-Meteo Air Quality API (free, zero key)."""
    url = (
        "https://air-quality-api.open-meteo.com/v1/air-quality?"
        f"latitude={lat:.5f}&longitude={lon:.5f}"
        "&current=pm10,pm2_5,us_aqi,european_aqi&timezone=Asia%2FKolkata"
    )
    data = _http_get_json(url, timeout=10.0, cache_ttl_s=600, persistent_cache=persistent_cache)
    curr = data.get("current") or {}
    us_aqi = round(float(curr["us_aqi"])) if curr.get("us_aqi") is not None else None
    eu_aqi = round(float(curr["european_aqi"])) if curr.get("european_aqi") is not None else None
    return {
        "pm2_5": round(float(curr["pm2_5"]), 1) if curr.get("pm2_5") is not None else None,
        "pm10": round(float(curr["pm10"]), 1) if curr.get("pm10") is not None else None,
        "us_aqi": us_aqi,
        "european_aqi": eu_aqi,
        "category": _aqi_category(us_aqi),
        "source": "open-meteo-air-quality",
        "measured_at": curr.get("time"),
    }


def _fetch_overpass_with_mirrors(query: str, *, timeout: float, max_attempts: int, resilient: bool) -> Any:
    encoded = urllib.parse.quote(query)
    logical_key = f"overpass:{encoded}"
    if resilient:
        hit = _get_cached(logical_key, persistent=True)
        if hit is not None:
            return hit
    mirrors = _OVERPASS_MIRRORS if resilient else (_OVERPASS_MIRRORS[0],)
    last_exc: Optional[Exception] = None
    for base in mirrors:
        url = f"{base}?data={encoded}"
        try:
            data = _http_get_json(url, timeout=timeout, cache_ttl_s=0 if resilient else 600, max_attempts=max_attempts, persistent_cache=False)
            if resilient:
                _set_cached(logical_key, data, 600, persistent=True)
            return data
        except Exception as exc:
            last_exc = exc
    raise last_exc  # type: ignore[misc]


def _fetch_geoapify_stations(lat: float, lon: float, radius_m: int) -> Optional[List[Dict[str, Any]]]:
    key = os.environ.get("GEOAPIFY_API_KEY", "").strip()
    if not key:
        return None
    url = (
        "https://api.geoapify.com/v2/places?categories=service.vehicle.fuel"
        f"&filter=circle:{lon:.5f},{lat:.5f},{radius_m}&limit=30&apiKey={urllib.parse.quote(key)}"
    )
    try:
        data = _http_get_json(url, timeout=8.0, cache_ttl_s=600, persistent_cache=True)
        feats = data.get("features") or []
        out: List[Dict[str, Any]] = []
        for ft in feats:
            props = ft.get("properties") or {}
            p_lat, p_lon = props.get("lat"), props.get("lon")
            if p_lat is None or p_lon is None:
                continue
            out.append({
                "name": props.get("name") or props.get("brand") or props.get("operator") or "Petrol Pump",
                "brand": props.get("brand") or props.get("operator") or "Fuel Station",
                "lat": round(float(p_lat), 6),
                "lon": round(float(p_lon), 6),
                "address": props.get("formatted") or props.get("address_line2") or None,
                "distance_km": round(_haversine_km(lat, lon, float(p_lat), float(p_lon)), 2),
                "open_24_7": "24/7" in str(props.get("opening_hours") or ""),
                "provider": "geoapify",
            })
        out.sort(key=lambda s: s["distance_km"])
        return out
    except Exception:
        return None


def fetch_weather(lat: float, lon: float, event_time: Optional[str] = None) -> Dict[str, Any]:
    """
    Fetch temperature (°C) and weather description from Open-Meteo (free, no key).
    Accepts both space and ISO 'T' separators; uses archive API when date is >= 2 days old.
    """
    target_dt = None
    if event_time:
        norm = str(event_time).strip().replace("T", " ")
        for fmt, ln in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
            if len(norm) >= ln:
                try:
                    target_dt = datetime.strptime(norm[:ln], fmt)
                    break
                except ValueError:
                    continue

    now_local = datetime.now(IST).replace(tzinfo=None)
    if target_dt and (now_local - target_dt).days >= 2:
        day_str = target_dt.strftime("%Y-%m-%d")
        hour_idx = max(0, min(23, target_dt.hour))
        url = (
            "https://archive-api.open-meteo.com/v1/archive?"
            f"latitude={lat:.5f}&longitude={lon:.5f}&start_date={day_str}&end_date={day_str}"
            "&hourly=temperature_2m,weather_code&timezone=Asia%2FKolkata"
        )
        data = _http_get_json(url, timeout=10.0, cache_ttl_s=86400)
        temps = data.get("hourly", {}).get("temperature_2m") or []
        codes = data.get("hourly", {}).get("weather_code") or []
        temp = temps[hour_idx] if hour_idx < len(temps) else None
        code = codes[hour_idx] if hour_idx < len(codes) else None
        return {
            "temp_c": round(float(temp), 1) if temp is not None else None,
            "condition": _WMO_CODES.get(int(code), "Unknown") if code is not None else "Unknown",
            "source": "open-meteo-archive",
        }

    url = (
        "https://api.open-meteo.com/v1/forecast?"
        f"latitude={lat:.5f}&longitude={lon:.5f}&current=temperature_2m,weather_code"
        "&timezone=Asia%2FKolkata"
    )
    data = _http_get_json(url, timeout=10.0, cache_ttl_s=300)
    curr = data.get("current") or {}
    code = curr.get("weather_code")
    return {
        "temp_c": round(float(curr["temperature_2m"]), 1) if curr.get("temperature_2m") is not None else None,
        "condition": _WMO_CODES.get(int(code), "Unknown") if code is not None else "Unknown",
        "source": "open-meteo-current",
    }


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _parse_overpass_elements(elements: List[Dict[str, Any]], ref_lat: float, ref_lon: float) -> List[Dict[str, Any]]:
    stations: List[Dict[str, Any]] = []
    seen = set()
    for el in elements:
        lat = el.get("lat") if el.get("lat") is not None else (el.get("center") or {}).get("lat")
        lon = el.get("lon") if el.get("lon") is not None else (el.get("center") or {}).get("lon")
        if lat is None or lon is None:
            continue
        tags = el.get("tags") or {}
        name = tags.get("name") or tags.get("brand") or tags.get("operator") or "Petrol Pump"
        key = (round(float(lat), 4), round(float(lon), 4))
        if key in seen:
            continue
        seen.add(key)
        stations.append({
            "name": name,
            "brand": tags.get("brand") or tags.get("operator") or "Fuel Station",
            "lat": round(float(lat), 6),
            "lon": round(float(lon), 6),
            "address": ", ".join(p for p in (tags.get("addr:street"), tags.get("addr:city")) if p) or None,
            "distance_km": round(_haversine_km(ref_lat, ref_lon, float(lat), float(lon)), 2),
            "open_24_7": tags.get("opening_hours") == "24/7",
        })
    stations.sort(key=lambda s: s["distance_km"])
    return stations[:40]


def fetch_nearby_stations(lat: float, lon: float, radius_m: int = 8000, *, resilient: bool = False) -> List[Dict[str, Any]]:
    radius_m = max(1000, min(30000, int(radius_m)))
    if resilient:
        geo_res = _fetch_geoapify_stations(lat, lon, radius_m)
        if geo_res is not None:
            return geo_res
    query = (
        f'[out:json][timeout:12];'
        f'(node["amenity"="fuel"](around:{radius_m},{lat:.5f},{lon:.5f});'
        f'way["amenity"="fuel"](around:{radius_m},{lat:.5f},{lon:.5f}););'
        f'out center tags 40;'
    )
    data = _fetch_overpass_with_mirrors(query, timeout=14.0, max_attempts=2, resilient=resilient)
    return _parse_overpass_elements(data.get("elements") or [], lat, lon)


def fetch_stations_on_route(coords: List[Tuple[float, float]], buffer_km: float = 1.5, timeout: float = 16.0, max_attempts: int = 2, *, resilient: bool = False) -> List[Dict[str, Any]]:
    """Find petrol stations inside the bounding box of a route and keep those near route points."""
    if not coords:
        return []
    if not math.isfinite(buffer_km) or buffer_km <= 0:
        buffer_km = 1.5
    buffer_km = max(0.5, min(10.0, buffer_km))
    lats = [c[0] for c in coords]
    lons = [c[1] for c in coords]
    pad = max(0.01, buffer_km / 111.0)
    s, n = min(lats) - pad, max(lats) + pad
    w, e = min(lons) - pad, max(lons) + pad
    # Keep bounding box reasonable for Overpass
    if (n - s) > 1.2 or (e - w) > 1.2:
        mid_lat = (s + n) / 2
        mid_lon = (w + e) / 2
        fallback = fetch_nearby_stations(mid_lat, mid_lon, radius_m=15000, resilient=resilient)
        for st in fallback:
            st["distance_from_route_km"] = st["distance_km"]
        return fallback
    query = (
        f'[out:json][timeout:15];'
        f'(node["amenity"="fuel"]({s:.5f},{w:.5f},{n:.5f},{e:.5f});'
        f'way["amenity"="fuel"]({s:.5f},{w:.5f},{n:.5f},{e:.5f}););'
        f'out center tags 60;'
    )
    data = _fetch_overpass_with_mirrors(query, timeout=timeout, max_attempts=max_attempts, resilient=resilient)
    mid_lat, mid_lon = sum(lats) / len(lats), sum(lons) / len(lons)
    raw = _parse_overpass_elements(data.get("elements") or [], mid_lat, mid_lon)
    # Filter by minimum distance to any sampled route vertex (or straight segment)
    sample = coords[:: max(1, len(coords) // 25)]
    if coords[-1] not in sample:
        sample.append(coords[-1])
    if len(sample) == 2:
        # Interpolate 10 points along start→end when only endpoints exist (Fuelio trips!)
        (lat1, lon1), (lat2, lon2) = sample
        sample = [(lat1 + (lat2 - lat1) * i / 10.0, lon1 + (lon2 - lon1) * i / 10.0) for i in range(11)]
    filtered = []
    for st in raw:
        d_route = min(_haversine_km(st["lat"], st["lon"], pt[0], pt[1]) for pt in sample)
        if d_route <= max(buffer_km, 2.5):
            st["distance_from_route_km"] = round(d_route, 2)
            filtered.append(st)
    filtered.sort(key=lambda s: s["distance_from_route_km"])
    return filtered[:30]


def fetch_osrm_road_route(coords: List[Tuple[float, float]], timeout: float = 10.0, max_attempts: int = 2) -> Dict[str, Any]:
    """
    Reconstruct road-following polyline between sparse start/end GPS points
    using free zero-key OSRM public router (honestly labeled as estimated road route).
    """
    if len(coords) < 2:
        return {"points": [[c[0], c[1]] for c in coords], "estimated": False}
    # Cap waypoints to keep URL short
    pts = coords if len(coords) <= 20 else [coords[int(i * (len(coords) - 1) / 19)] for i in range(20)]
    coord_str = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in pts)
    url = f"https://router.project-osrm.org/route/v1/driving/{coord_str}?overview=full&geometries=geojson"
    data = _http_get_json(url, timeout=timeout, max_attempts=max_attempts)
    routes = data.get("routes") or []
    if not routes:
        return {"points": [[c[0], c[1]] for c in coords], "estimated": False}
    geom = routes[0].get("geometry", {}).get("coordinates") or []
    # GeoJSON returns [lon, lat] -> convert to [lat, lon] for Leaflet
    latlons = [[round(float(p[1]), 6), round(float(p[0]), 6)] for p in geom if len(p) >= 2]
    return {
        "points": latlons if latlons else [[c[0], c[1]] for c in coords],
        "distance_km": round((routes[0].get("distance") or 0.0) / 1000.0, 2),
        "duration_min": round((routes[0].get("duration") or 0.0) / 60.0, 1),
        "estimated": True,
        "source": "osrm",
    }


def fetch_enhanced_road_route(coords: List[Tuple[float, float]], timeout: float = 10.0, max_attempts: int = 1) -> Dict[str, Any]:
    """Optional OpenRouteService / Mappls route provider with seamless fallback to OSRM."""
    ors_key = os.environ.get("ORS_API_KEY", "").strip()
    if ors_key and len(coords) >= 2:
        try:
            body = {"coordinates": [[lon, lat] for lat, lon in coords[:20]]}
            data = _http_post_json(
                "https://api.openrouteservice.org/v2/directions/driving-car/geojson",
                body,
                headers={"Authorization": ors_key},
                timeout=timeout,
            )
            feat = (data.get("features") or [None])[0]
            if feat:
                geom = (feat.get("geometry") or {}).get("coordinates") or []
                summ = (feat.get("properties") or {}).get("summary") or {}
                latlons = [[round(float(p[1]), 6), round(float(p[0]), 6)] for p in geom if len(p) >= 2]
                if latlons:
                    return {
                        "points": latlons,
                        "distance_km": round(float(summ.get("distance") or 0.0) / 1000.0, 2),
                        "duration_min": round(float(summ.get("duration") or 0.0) / 60.0, 1),
                        "estimated": True,
                        "source": "openrouteservice",
                    }
        except Exception:
            pass
    mappls_key = os.environ.get("MAPPLS_API_KEY", "").strip()
    if mappls_key and len(coords) == 2:
        try:
            (lat1, lon1), (lat2, lon2) = coords[0], coords[1]
            url = (
                f"https://apis.mappls.com/advancedmaps/v1/{urllib.parse.quote(mappls_key)}"
                f"/route_adv/driving/{lon1:.6f},{lat1:.6f};{lon2:.6f},{lat2:.6f}?geometries=geojson&overview=full"
            )
            data = _http_get_json(url, timeout=timeout, max_attempts=1)
            routes = data.get("routes") or []
            if routes:
                geom = (routes[0].get("geometry") or {}).get("coordinates") or []
                latlons = [[round(float(p[1]), 6), round(float(p[0]), 6)] for p in geom if len(p) >= 2]
                return {
                    "points": latlons if latlons else [[c[0], c[1]] for c in coords],
                    "distance_km": round(float(routes[0].get("distance") or 0.0) / 1000.0, 2),
                    "duration_min": round(float(routes[0].get("duration") or 0.0) / 60.0, 1),
                    "estimated": True,
                    "source": "mappls",
                }
        except Exception:
            pass
    return fetch_osrm_road_route(coords, timeout=timeout, max_attempts=max_attempts)


def fetch_toll_estimate(origin: Tuple[float, float], dest: Tuple[float, float], *, timeout: float = 8.0) -> Dict[str, Any]:
    """Optional TollGuru Indian FASTag/NHAI toll estimator (requires TOLLGURU_API_KEY)."""
    key = os.environ.get("TOLLGURU_API_KEY", "").strip()
    if not key:
        return {"available": False, "reason": "Set TOLLGURU_API_KEY for Indian FASTag toll estimates."}
    try:
        payload = {
            "from": {"lat": origin[0], "lng": origin[1]},
            "to": {"lat": dest[0], "lng": dest[1]},
            "vehicle": {"type": "2AxlesAuto"},
            "serviceProvider": "here",
            "country": "IND",
        }
        data = _http_post_json(
            "https://apis.tollguru.com/toll/v2/origin-destination-waypoints",
            payload,
            headers={"x-api-key": key},
            timeout=timeout,
        )
        route = ((data.get("routes") or [{}])[0]) or {}
        costs = route.get("costs") or {}
        tag_cost = costs.get("tag")
        cash_cost = costs.get("cash")
        if tag_cost is None and cash_cost is None:
            return {"available": False, "reason": "No toll data returned for this route."}
        return {
            "available": True,
            "fastag_inr": round(float(tag_cost), 2) if tag_cost is not None else None,
            "cash_inr": round(float(cash_cost), 2) if cash_cost is not None else None,
            "currency": route.get("summary", {}).get("currency") or "INR",
            "source": "tollguru",
        }
    except Exception:
        return {"available": False, "reason": "Toll estimate unavailable right now."}


def fetch_nominatim_reverse(lat: float, lon: float, *, resilient: bool = False) -> Optional[str]:
    """Reverse geocoding: optional Geoapify/LocationIQ primary when resilient=True, else Nominatim."""
    if resilient:
        geo_key = os.environ.get("GEOAPIFY_API_KEY", "").strip()
        if geo_key:
            try:
                url = f"https://api.geoapify.com/v1/geocode/reverse?lat={lat:.5f}&lon={lon:.5f}&apiKey={urllib.parse.quote(geo_key)}"
                data = _http_get_json(url, timeout=8.0, cache_ttl_s=86400, persistent_cache=True)
                feats = data.get("features") or []
                if feats:
                    props = feats[0].get("properties") or {}
                    parts = [p for p in (props.get("street") or props.get("suburb"), props.get("city") or props.get("county")) if p]
                    if parts:
                        return ", ".join(dict.fromkeys(parts))
            except Exception:
                pass
        liq_key = os.environ.get("LOCATIONIQ_API_KEY", "").strip()
        if liq_key:
            try:
                url = f"https://us1.locationiq.com/v1/reverse?key={urllib.parse.quote(liq_key)}&lat={lat:.5f}&lon={lon:.5f}&format=json"
                data = _http_get_json(url, timeout=8.0, cache_ttl_s=86400, persistent_cache=True)
                addr = data.get("address") or {}
                parts = [p for p in (addr.get("road") or addr.get("suburb"), addr.get("city") or addr.get("town") or addr.get("county")) if p]
                if parts:
                    return ", ".join(dict.fromkeys(parts))
            except Exception:
                pass
    url = (
        f"https://nominatim.openstreetmap.org/reverse?format=jsonv2"
        f"&lat={lat:.5f}&lon={lon:.5f}&zoom=18&addressdetails=1"
    )
    try:
        data = _http_get_json(url, timeout=8.0, cache_ttl_s=86400 if resilient else 0, persistent_cache=resilient)
        addr = data.get("address") or {}
        locality = (
            addr.get("road")
            or addr.get("neighbourhood")
            or addr.get("suburb")
            or addr.get("quarter")
            or addr.get("hamlet")
            or addr.get("residential")
            or addr.get("locality")
            or (data.get("name") if isinstance(data.get("name"), str) else None)
        )
        area = (
            addr.get("town")
            or addr.get("city")
            or addr.get("village")
            or addr.get("city_district")
            or addr.get("state_district")
            or addr.get("county")
        )
        parts = []
        for p in (locality, area):
            if p and p not in parts:
                parts.append(p)
        clean = ", ".join(parts)
        if clean:
            return clean
        parts_raw = [p.strip() for p in (data.get("display_name") or "").split(",") if p.strip()]
        return ", ".join(parts_raw[:2]) if parts_raw else None
    except Exception:
        return None


def fetch_nominatim_search(query: str, timeout: float = 8.0, max_attempts: int = 2, *, resilient: bool = False) -> Optional[Dict[str, Any]]:
    """Forward geocoding: optional Geoapify/LocationIQ primary when resilient=True, else Nominatim."""
    q = str(query or "").strip()
    if not q:
        return None
    if resilient:
        geo_key = os.environ.get("GEOAPIFY_API_KEY", "").strip()
        if geo_key:
            try:
                url = f"https://api.geoapify.com/v1/geocode/search?text={urllib.parse.quote(q)}&limit=1&apiKey={urllib.parse.quote(geo_key)}"
                data = _http_get_json(url, timeout=timeout, cache_ttl_s=86400, max_attempts=1, persistent_cache=True)
                feats = data.get("features") or []
                if feats:
                    props = feats[0].get("properties") or {}
                    if props.get("lat") is not None and props.get("lon") is not None:
                        return {
                            "name": str(props.get("city") or props.get("formatted") or q).split(",")[0].strip(),
                            "display_name": str(props.get("formatted") or q),
                            "lat": float(props["lat"]),
                            "lon": float(props["lon"]),
                            "provider": "geoapify",
                        }
            except Exception:
                pass
        liq_key = os.environ.get("LOCATIONIQ_API_KEY", "").strip()
        if liq_key:
            try:
                url = f"https://us1.locationiq.com/v1/search?key={urllib.parse.quote(liq_key)}&q={urllib.parse.quote(q)}&format=json&limit=1"
                rows = _http_get_json(url, timeout=timeout, cache_ttl_s=86400, max_attempts=1, persistent_cache=True)
                if isinstance(rows, list) and rows:
                    top = rows[0]
                    return {
                        "name": str(top.get("display_name") or q).split(",")[0].strip(),
                        "display_name": str(top.get("display_name") or q),
                        "lat": float(top["lat"]),
                        "lon": float(top["lon"]),
                        "provider": "locationiq",
                    }
            except Exception:
                pass
    url = (
        "https://nominatim.openstreetmap.org/search?format=jsonv2&limit=1&q="
        + urllib.parse.quote(q)
    )
    try:
        rows = _http_get_json(url, timeout=timeout, cache_ttl_s=86400, max_attempts=max_attempts, persistent_cache=resilient)
        if isinstance(rows, list) and rows:
            top = rows[0]
            return {
                "name": str(top.get("display_name") or q).split(",")[0].strip(),
                "display_name": str(top.get("display_name") or q),
                "lat": float(top["lat"]),
                "lon": float(top["lon"]),
            }
        return None
    except Exception:
        return None
