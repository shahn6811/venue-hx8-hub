"""
Zero-key external helpers for Fuelio Pro features:
- Weather lookup (Open-Meteo current + historical archive)
- Nearby & on-route petrol station lookup (OpenStreetMap Overpass API)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse
import urllib.request

from time_utils import IST
_EXT_CACHE: Dict[str, Tuple[float, Any]] = {}
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MB cap against oversized external responses

_WMO_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog", 51: "Light drizzle", 53: "Drizzle", 55: "Dense drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain", 71: "Light snow", 73: "Snow",
    80: "Rain showers", 81: "Heavy showers", 82: "Violent showers",
    95: "Thunderstorm", 96: "Thunderstorm w/ hail", 99: "Severe thunderstorm",
}


def _http_get_json(url: str, timeout: float = 10.0, cache_ttl_s: int = 0, max_attempts: int = 2) -> Dict[str, Any]:
    now = time.monotonic()
    if cache_ttl_s > 0:
        cached = _EXT_CACHE.get(url)
        if cached and cached[0] > now:
            return cached[1]
    last_exc: Optional[Exception] = None
    attempts = max(1, min(3, int(max_attempts)))
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "VenueHX8-TelemetryHub/3.1"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw_bytes) > _MAX_RESPONSE_BYTES:
                    raise ValueError("External API response exceeded 5 MB safety cap.")
                data = json.loads(raw_bytes.decode("utf-8"))
            if cache_ttl_s > 0:
                if len(_EXT_CACHE) >= 200:
                    expired = [k for k, (exp, _) in _EXT_CACHE.items() if exp <= now]
                    for k in expired:
                        _EXT_CACHE.pop(k, None)
                    if len(_EXT_CACHE) >= 200:
                        oldest_k = min(_EXT_CACHE, key=lambda k: _EXT_CACHE[k][0])
                        _EXT_CACHE.pop(oldest_k, None)
                _EXT_CACHE[url] = (now + cache_ttl_s, data)
            return data
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                time.sleep(0.5)
    raise last_exc  # type: ignore[misc]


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


def fetch_nearby_stations(lat: float, lon: float, radius_m: int = 8000) -> List[Dict[str, Any]]:
    radius_m = max(1000, min(30000, int(radius_m)))
    query = (
        f'[out:json][timeout:12];'
        f'(node["amenity"="fuel"](around:{radius_m},{lat:.5f},{lon:.5f});'
        f'way["amenity"="fuel"](around:{radius_m},{lat:.5f},{lon:.5f}););'
        f'out center tags 40;'
    )
    url = "https://overpass-api.de/api/interpreter?data=" + urllib.parse.quote(query)
    data = _http_get_json(url, timeout=14.0, cache_ttl_s=600)
    return _parse_overpass_elements(data.get("elements") or [], lat, lon)


def fetch_stations_on_route(coords: List[Tuple[float, float]], buffer_km: float = 1.5, timeout: float = 16.0, max_attempts: int = 2) -> List[Dict[str, Any]]:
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
        fallback = fetch_nearby_stations(mid_lat, mid_lon, radius_m=15000)
        for st in fallback:
            st["distance_from_route_km"] = st["distance_km"]
        return fallback
    query = (
        f'[out:json][timeout:15];'
        f'(node["amenity"="fuel"]({s:.5f},{w:.5f},{n:.5f},{e:.5f});'
        f'way["amenity"="fuel"]({s:.5f},{w:.5f},{n:.5f},{e:.5f}););'
        f'out center tags 60;'
    )
    url = "https://overpass-api.de/api/interpreter?data=" + urllib.parse.quote(query)
    data = _http_get_json(url, timeout=timeout, cache_ttl_s=600, max_attempts=max_attempts)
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


def fetch_nominatim_reverse(lat: float, lon: float) -> Optional[str]:
    """Polite OpenStreetMap Nominatim reverse geocoding (caller caches permanently in SQLite)."""
    url = (
        f"https://nominatim.openstreetmap.org/reverse?format=jsonv2"
        f"&lat={lat:.5f}&lon={lon:.5f}&zoom=18&addressdetails=1"
    )
    try:
        data = _http_get_json(url, timeout=8.0)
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


def fetch_nominatim_search(query: str, timeout: float = 8.0, max_attempts: int = 2) -> Optional[Dict[str, Any]]:
    """Polite OpenStreetMap Nominatim forward geocoding (city/address -> lat/lon, cached 24h)."""
    q = str(query or "").strip()
    if not q:
        return None
    url = (
        "https://nominatim.openstreetmap.org/search?format=jsonv2&limit=1&q="
        + urllib.parse.quote(q)
    )
    try:
        rows = _http_get_json(url, timeout=timeout, cache_ttl_s=86400, max_attempts=max_attempts)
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
