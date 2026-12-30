"""
Multi-section Fuelio CSV parser and Fuel Type mappings.
Handles ## Vehicle, ## Log, ## CostCategories, ## Costs, ## Category,
## TripLog, and ## FavStations with proper unit conversions.
"""

from __future__ import annotations

import csv
import io
import math
from typing import Any, Dict, List, Optional

FUEL_TYPE_MAP: Dict[str, str] = {
    "100": "Petrol",
    "101": "Petrol 91",
    "106": "Petrol 91",
    "108": "Petrol 93",
    "110": "Petrol 95",
    "111": "Petrol 98",
    "112": "Petrol 100",
    "120": "E10",
    "121": "95 E20",
    "122": "E85",
    "200": "Diesel",
    "201": "Diesel Premium",
    "300": "LPG",
    "400": "CNG",
    "500": "Electric",
}


def fuel_type_label(code: Any) -> str:
    c = str(code or "").strip()
    return FUEL_TYPE_MAP.get(c, c or "Petrol")


def _f(val: Any) -> Optional[float]:
    if val is None or str(val).strip() == "":
        return None
    try:
        v = float(str(val).strip())
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _i(val: Any) -> Optional[int]:
    fv = _f(val)
    return int(round(fv)) if fv is not None else None


def _extract_station_from_notes(notes: str) -> Optional[str]:
    """Best-effort station name extraction from Fuelio free-text notes."""
    if not notes:
        return None
    lines = [ln.replace("\u2060", "").strip() for ln in notes.splitlines() if ln.strip()]
    station_keywords = (
        "petrol", "hpcl", "iocl", "bpcl", "indianoil", "indian oil",
        "nayara", "kisan seva", "filling station", "fuel station", "shell", "bharat petroleum",
    )
    for ln in reversed(lines):
        low = ln.lower()
        if any(k in low for k in station_keywords):
            # Strip trailing "| Auto-cut" etc.
            clean = ln.split("|")[0].strip()
            return clean[:120]
    return None


def parse_fuelio_csv(csv_text: str) -> Dict[str, List[Dict[str, Any]]]:
    sections: Dict[str, List[str]] = {}
    current: Optional[str] = None

    # Normalize line endings and handle quoted multi-line CSV cells cleanly
    # by splitting section markers only when line starts with "## or ##.
    buf_lines: List[str] = []
    for raw_line in csv_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = raw_line.strip().lstrip("\ufeff")
        if stripped.startswith('"## ') or stripped.startswith("## "):
            if current is not None:
                sections[current] = buf_lines
            current = stripped.strip('"').replace("## ", "", 1).strip()
            if current in sections:
                raise ValueError("Repeated history section.")
            buf_lines = []
        elif current is not None:
            buf_lines.append(raw_line)
    if current is not None:
        sections[current] = buf_lines

    parsed: Dict[str, List[Dict[str, Any]]] = {
        "vehicles": [],
        "logs": [],
        "cost_categories": [],
        "costs": [],
        "trip_categories": [],
        "trips": [],
        "fav_stations": [],
    }

    def read_section(name: str) -> List[Dict[str, str]]:
        lines = sections.get(name)
        if not lines:
            return []
        text = "\n".join(lines).strip()
        if not text:
            return []
        reader = csv.DictReader(io.StringIO(text))
        return [{(k or "").strip(): (v or "").strip() for k, v in row.items()} for row in reader if row]

    for row in read_section("Vehicle"):
        name = row.get("Name") or "Venue"
        parsed["vehicles"].append({
            "name": name,
            "make": row.get("Make") or "Hyundai",
            "model": row.get("Model") or "HX8",
            "year": _i(row.get("Year")) or 2026,
            "plate": row.get("Plate") or "",
            "tank_capacity_l": _f(row.get("Tank1Capacity")) or 45.0,
            "fuel_type_default": fuel_type_label(row.get("Tank1Type") or "100"),
            "insurance": row.get("Insurance") or "",
            "description": row.get("Description") or "",
            "active": (_i(row.get("Active")) or 1) == 1,
        })

    for row in read_section("CostCategories"):
        cid = _i(row.get("CostTypeID"))
        if cid is None or not row.get("Name"):
            continue
        parsed["cost_categories"].append({
            "id": cid,
            "name": row["Name"],
            "priority": _i(row.get("priority")) or cid,
            "color": row.get("color") or "#64748b",
        })

    for row in read_section("Category"):
        cid = _i(row.get("IdCategory"))
        if cid is None or not row.get("Name"):
            continue
        parsed["trip_categories"].append({
            "id": cid,
            "name": row["Name"],
            "guid": row.get("guid") or None,
        })

    for index, row in enumerate(read_section("Log"), 1):
        if _f(row.get("Odo (km)")) is None:
            raise ValueError(f"Invalid odometer in fill {index}.")
        for field in ("Fuel (l)", "Price", "VolumePrice", "ExcludeDistance"):
            if row.get(field) and (_f(row[field]) is None or _f(row[field]) < 0):
                raise ValueError(f"Invalid amount in fill {index}.")
        date_str = row.get("Date") or ""
        if not date_str:
            raise ValueError(f"Missing date in fill {index}.")
        if len(date_str) == 16:
            date_str += ":00"
        notes = (row.get("Notes") or "").replace("\u2060", "").strip()
        fcode = row.get("FuelType") or "106"
        weather_raw = _f(row.get("Weather"))
        weather_temp = round(weather_raw, 1) if (weather_raw is not None and abs(weather_raw) > 0.01) else None
        full_val = _i(row.get("Full"))
        full_flag = 1 if full_val == 1 else (0 if full_val in (0, 2) else 1)
        liters = _f(row.get("Fuel (l)"))
        price = _f(row.get("Price"))
        vol_price = _f(row.get("VolumePrice"))
        parsed["logs"].append({
            "event_time": date_str,
            "odometer_km": round(_f(row.get("Odo (km)")) or 0.0, 1),
            "liters_actual": round(liters, 2) if liters is not None else None,
            "full_tank": full_flag,
            "missed_prev": 1 if (_i(row.get("Missed")) or 0) == 1 else 0,
            "cost_inr": round(price, 2) if price is not None else None,
            "price_per_l": round(vol_price, 2) if vol_price is not None else None,
            "fuel_type_code": str(fcode),
            "fuel_type": fuel_type_label(fcode),
            "lat": _f(row.get("latitude")),
            "lon": _f(row.get("longitude")),
            "city": row.get("City") or None,
            "station": _extract_station_from_notes(notes),
            "notes": notes or None,
            "weather_temp_c": weather_temp,
            "exclude_distance": round(_f(row.get("ExcludeDistance")) or 0.0, 1),
            "fuelio_uid": row.get("UniqueId") or row.get("guid") or None,
            "reported_kml": round(_f(row.get("km/l")), 2) if (_f(row.get("km/l")) or 0) > 0 else None,
        })

    for row in read_section("Costs"):
        title = row.get("CostTitle") or ""
        date_str = row.get("Date") or ""
        if not title or not date_str:
            continue
        if len(date_str) == 16:
            date_str += ":00"
        parsed["costs"].append({
            "title": title,
            "event_time": date_str,
            "odometer_km": _f(row.get("Odo")),
            "category_id": _i(row.get("CostTypeID")) or 1,
            "notes": (row.get("Notes") or "").strip() or None,
            "amount": round(_f(row.get("Cost")) or 0.0, 2),
            "is_income": (_i(row.get("isIncome")) or 0) == 1,
            "repeat_odo": _i(row.get("RepeatOdo")) or 0,
            "repeat_months": _i(row.get("RepeatMonths")) or 0,
            "remind_odo": _f(row.get("RemindOdo")),
            "remind_date": row.get("RemindDate") or None,
            "external_guid": row.get("guid") or row.get("UniqueId") or None,
        })

    for row in read_section("TripLog"):
        sdate = row.get("StartDate") or ""
        edate = row.get("EndDate") or sdate
        if not sdate:
            continue
        if len(sdate) == 16:
            sdate += ":00"
        if len(edate) == 16:
            edate += ":00"
        # Fuelio exports TripDist in meters, TripDuration in seconds, TripAvgSpeed/TripTopSpeed in m/s!
        dist_m = _f(row.get("TripDist")) or 0.0
        dur_s = _f(row.get("TripDuration")) or 0.0
        avg_ms = _f(row.get("TripAvgSpeed"))
        top_ms = _f(row.get("TripTopSpeed"))
        s_odo = _f(row.get("StartOdo"))
        e_odo = _f(row.get("EndOdo"))
        cat_raw = _i(row.get("TripCategory"))
        parsed["trips"].append({
            "title": row.get("title") or "Drive",
            "start_name": row.get("StartName") or None,
            "start_lat": _f(row.get("StartLat")),
            "start_lon": _f(row.get("StartLong")),
            "start_time": sdate,
            "start_odo_km": s_odo if (s_odo and s_odo > 0) else None,
            "end_name": row.get("EndName") or None,
            "end_lat": _f(row.get("EndLat")),
            "end_lon": _f(row.get("EndLong")),
            "end_time": edate,
            "end_odo_km": e_odo if (e_odo and e_odo > 0) else None,
            "trip_cost": round(_f(row.get("TripCost")) or 0.0, 2),
            "trip_cost_km": round(_f(row.get("TripCostKm")) or 0.0, 2),
            "category_id": cat_raw if (cat_raw and cat_raw > 0) else None,
            "notes": (row.get("TripNote") or "").strip() or None,
            "distance_km": round(dist_m / 1000.0, 2),
            "duration_min": round(dur_s / 60.0, 1),
            "avg_speed_kmh": round(avg_ms * 3.6, 1) if (avg_ms is not None and avg_ms >= 0) else None,
            "max_speed_kmh": round(top_ms * 3.6, 1) if (top_ms is not None and top_ms >= 0) else None,
            "external_guid": row.get("guid") or row.get("TripLogFile") or None,
        })

    for row in read_section("FavStations"):
        lat, lon = _f(row.get("Latitude")), _f(row.get("Longitude"))
        name = row.get("Name") or ""
        if not name or lat is None or lon is None:
            continue
        parsed["fav_stations"].append({
            "name": name,
            "lat": lat,
            "lon": lon,
            "description": row.get("Description") or None,
            "brand": None,
        })

    return parsed
