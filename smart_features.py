"""
Smart practical ownership helpers for Venue HX8 Hub (zero external pip deps,
zero extra 12V car wakes):
- Fuel receipt & UPI SMS/text parser
- FASTag / toll SMS auto-logger parser
- Pre-trip "Can I Make It?" & fuel calculator
- Road-trip cost split generator
- Valet / Service Center Guard evaluator
- Printable 1-page HTML Service Visit Brief
"""

from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import html
import json
import math
import os
import re
from typing import Any, Dict, List, Optional
import urllib.error
import urllib.parse
import urllib.request

from ai_assistant import active_model_list, discover_gemini_models
from time_utils import IST, parse_dt

_BRAND_PATTERNS = [
    (r"\b(?:xp\s*95|xp95|iocl|indian\s*oil|indianoil)\b", "IndianOil", "95 E20"),
    (r"\b(?:hp\s*pay|hpcl|hindustan\s*petrol|power\s*95|power99)\b", "HPCL", "Petrol 95"),
    (r"\b(?:bpcl|bharat\s*petrol|speed\s*97|speed)\b", "BPCL", "Petrol 95"),
    (r"\b(?:shell|v-power|vpower)\b", "Shell", "Petrol 95"),
    (r"\b(?:jio[\s-]?bp|jiobp)\b", "Jio-bp", "Petrol 91"),
    (r"\b(?:nayara|essar)\b", "Nayara", "Petrol 91"),
    (r"\b(?:cng|mgl|igl)\b", "CNG Station", "CNG"),
]


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lon1)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    a = min(1.0, max(0.0, a))
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _extract_amount(text: str) -> Optional[float]:
    patterns = [
        r"(?:total|amount|paid|debited)\s*[:\-]?\s*(?:\u20b9|rs\.?|inr)?\s*([0-9][0-9,]*\.?[0-9]{0,2})",
        r"(?:₹|rs\.?|inr|amt\.?|amount|total|paid|debited(?:\s+by)?)\s*[:\-]?\s*([0-9][0-9,]*\.?[0-9]{0,2})",
        r"([0-9][0-9,]*\.[0-9]{2})\s*(?:rs\.?|inr|₹)",
    ]
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            try:
                val = float(m.group(1).replace(",", ""))
                if 1.0 <= val <= 200000.0:
                    return round(val, 2)
            except ValueError:
                continue
    return None


def _extract_date_str(text: str) -> Optional[str]:
    m_iso = re.search(r"\b(20\d{2})[-/](0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])\b", text)
    if m_iso:
        y, mo, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m_dmy = re.search(r"\b(0?[1-9]|[12]\d|3[01])[-/](0?[1-9]|1[0-2])[-/](20\d{2}|\d{2})\b", text)
    if m_dmy:
        d, mo, y = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
        if y < 100:
            y += 2000
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def parse_receipt_text(raw_text: str) -> Dict[str, Any]:
    """Extract fill-up fields from pasted receipt OCR text or UPI/SMS payment text."""
    text = str(raw_text or "").strip()
    if not text:
        return {"ok": False, "error": "Paste receipt or UPI SMS text first."}

    cost = _extract_amount(text)
    liters = None
    price = None

    m_vol = re.search(
        r"(?:vol(?:ume)?|qty|quantity|lit(?:er|re)s?|fuel)?\s*[:\-]?\s*([0-9]{1,3}\.[0-9]{1,3}|[0-9]{1,3})\s*(?:l|ltr|ltrs|lit|liter|liters|litre|litres)\b",
        text,
        flags=re.IGNORECASE,
    )
    if m_vol:
        v = float(m_vol.group(1))
        if 0.5 <= v <= 150.0:
            liters = round(v, 2)

    m_rate = re.search(
        r"(?:rate|price|@/l|per\s*l(?:tr)?)\s*[:\-]?\s*(?:₹|rs\.?|inr)?\s*([0-9]{2,3}(?:\.[0-9]{1,2})?)",
        text,
        flags=re.IGNORECASE,
    )
    if m_rate:
        p = float(m_rate.group(1))
        if 30.0 <= p <= 250.0:
            price = round(p, 2)
    else:
        m_slash = re.search(r"(?:₹|rs\.?|inr)?\s*([0-9]{2,3}(?:\.[0-9]{1,2})?)\s*/\s*l(?:tr)?\b", text, flags=re.IGNORECASE)
        if m_slash:
            p = float(m_slash.group(1))
            if 30.0 <= p <= 250.0:
                price = round(p, 2)

    if cost and price and liters and abs(cost - price * liters) > .01 + .005 * (price + liters):
        price = None
    if cost and liters and not price:
        price = round(cost / liters, 2)
    elif cost and price and not liters and price > 0:
        liters = round(cost / price, 2)
    elif liters and price and not cost:
        cost = round(liters * price, 2)

    station = ""
    fuel_type = ""
    low = text.lower()
    if "diesel" in low or "hsd" in low:
        fuel_type = "Diesel"
    elif re.search(r"\b(?:e20|xp\s*95)\b", low):
        fuel_type = "95 E20"
    elif re.search(r"(?<![₹.\d#])\b98\b(?!\s*(?:rs|inr|l\b|/\s*l)|\.\d)", low):
        fuel_type = "Petrol 98"
    elif re.search(r"(?<![₹.\d#])\b95\b(?!\s*(?:rs|inr|l\b|/\s*l)|\.\d)", low) or re.search(r"\bpower\b", low):
        fuel_type = "Petrol 95"
    elif re.search(r"(?<![₹.\d#])\b91\b(?!\s*(?:rs|inr|l\b|/\s*l)|\.\d)", low):
        fuel_type = "Petrol 91"
    elif "cng" in low:
        fuel_type = "CNG"

    for pat, brand, default_grade in _BRAND_PATTERNS:
        if re.search(pat, text, flags=re.IGNORECASE):
            station = brand
            if not fuel_type:
                fuel_type = default_grade
            break

    day = _extract_date_str(text)
    m_time = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
    event_time = None
    if day and m_time:
        try:
            datetime.strptime(day, "%Y-%m-%d")
            event_time = f"{day} {int(m_time.group(1)):02d}:{m_time.group(2)}:00"
        except ValueError:
            pass

    hits = sum(1 for x in (cost, liters, price, station, fuel_type, event_time) if x)
    return {
        "ok": True,
        "parsed": {
            "cost_inr": cost,
            "liters_actual": liters,
            "price_per_l": price,
            "fuel_type": fuel_type or None,
            "station": station or None,
            "event_time": event_time,
        },
        "fields_found": hits,
        "confidence": "high" if (cost and liters) else ("medium" if cost else "low"),
        "source": "regex_parser",
    }


def _opt_float(val: Any, lo: float, hi: float) -> Optional[float]:
    if val in (None, ""):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < lo or num > hi:
        return None
    return round(num, 2)


def ocr_receipt_image(image_bytes: bytes, mime_type: str = "image/jpeg") -> Dict[str, Any]:
    """
    Extract fuel bill fields from a photo using optional GEMINI_API_KEY (current Flash
    models with automatic ListModels discovery on 404) or OCR_SPACE_API_KEY fallback.
    Pure stdlib urllib, zero new pip deps. Never auto-saves.
    """
    if not image_bytes or len(image_bytes) > 5 * 1024 * 1024:
        return {"ok": False, "error": "Upload an image under 5 MB.", "status_code": 400}
    if mime_type not in ("image/jpeg", "image/png", "image/webp"):
        return {"ok": False, "error": "Unsupported image format. Use JPEG, PNG, or WebP.", "status_code": 400}

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if gemini_key:
        prompt = (
            "Extract fuel fill-up receipt fields from this image as strict JSON with keys: "
            "cost_inr (number|null), liters_actual (number|null), price_per_l (number|null), "
            "odometer_km (number|null), station (string|null), fuel_type (string|null, e.g. "
            "'Petrol 91', 'Petrol 95', '95 E20', 'Diesel', 'CNG'), event_time (string|null in "
            "'YYYY-MM-DD HH:MM:SS'). Use null when unreadable. Never invent values."
        )
        body = {
            "contents": [{
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(image_bytes).decode("ascii")}},
                ]
            }],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0},
        }
        models = list(active_model_list())
        tried_discovery = False
        idx = 0
        while idx < len(models):
            model = models[idx]
            try:
                req = urllib.request.Request(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json", "x-goog-api-key": gemini_key},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=20.0) as resp:
                    raw = json.loads(resp.read(2 * 1024 * 1024).decode("utf-8"))
                text = raw["candidates"][0]["content"]["parts"][0]["text"]
                parsed_raw = json.loads(text)
                if not isinstance(parsed_raw, dict):
                    raise ValueError("Non-object JSON from OCR model")
                parsed = {
                    "cost_inr": _opt_float(parsed_raw.get("cost_inr"), 1.0, 200000.0),
                    "liters_actual": _opt_float(parsed_raw.get("liters_actual"), 0.5, 150.0),
                    "price_per_l": _opt_float(parsed_raw.get("price_per_l"), 30.0, 250.0),
                    "odometer_km": _opt_float(parsed_raw.get("odometer_km"), 0.0, 2000000.0),
                    "station": (str(parsed_raw.get("station")).strip()[:80] or None) if parsed_raw.get("station") else None,
                    "fuel_type": (str(parsed_raw.get("fuel_type")).strip()[:30] or None) if parsed_raw.get("fuel_type") else None,
                    "event_time": (str(parsed_raw.get("event_time")).strip()[:19] or None) if parsed_raw.get("event_time") else None,
                }
                if parsed["cost_inr"] and parsed["liters_actual"] and not parsed["price_per_l"]:
                    parsed["price_per_l"] = round(parsed["cost_inr"] / parsed["liters_actual"], 2)
                hits = sum(1 for v in parsed.values() if v is not None)
                return {
                    "ok": True,
                    "parsed": parsed,
                    "fields_found": hits,
                    "confidence": "high" if (parsed["cost_inr"] and parsed["liters_actual"]) else ("medium" if parsed["cost_inr"] else "low"),
                    "source": model,
                    "auto_saved": False,
                }
            except urllib.error.HTTPError as exc:
                if exc.code in (404, 429, 503):
                    if idx + 1 < len(models):
                        idx += 1
                        continue
                    if exc.code == 404 and not tried_discovery:
                        tried_discovery = True
                        extra = [m for m in discover_gemini_models(gemini_key) if m not in models]
                        if extra:
                            models.extend(extra)
                            idx += 1
                            continue
                break
            except Exception:
                break

    ocr_key = os.environ.get("OCR_SPACE_API_KEY", "").strip()
    if ocr_key:
        try:
            payload = urllib.parse.urlencode({
                "base64Image": f"data:{mime_type};base64,{base64.b64encode(image_bytes).decode('ascii')}",
                "language": "eng",
                "isOverlayRequired": "false",
            }).encode("utf-8")
            req = urllib.request.Request(
                "https://api.ocr.space/parse/image",
                data=payload,
                headers={"apikey": ocr_key, "Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                raw = json.loads(resp.read(2 * 1024 * 1024).decode("utf-8"))
            txt = "\n".join(str(r.get("ParsedText") or "") for r in (raw.get("ParsedResults") or []))
            res = parse_receipt_text(txt)
            if res.get("ok"):
                res["source"] = "ocr_space"
                res["auto_saved"] = False
                return res
        except Exception:
            return {"ok": False, "error": "OCR provider failed right now. Please enter fields manually.", "status_code": 502}

    return {
        "ok": False,
        "error": "Set GEMINI_API_KEY (or OCR_SPACE_API_KEY) on the server to enable receipt photo OCR.",
        "status_code": 503,
    }


def parse_fastag_sms(raw_text: str) -> Dict[str, Any]:
    """Parse Indian FASTag toll debit SMS/email alerts into cost entry fields."""
    text = re.sub(r"\s+", " ", str(raw_text or "")).strip()
    if not text:
        return {"ok": False, "is_debit": False, "error": "Empty SMS/text payload."}

    low = text.lower()
    is_fastag = any(k in low for k in ("fastag", "toll", "plaza", "nhai", "etc", "ihmcl"))
    is_non_debit_event = any(k in low for k in ("refund", "reversed", "reversal", "declined", "failed", "unsuccessful"))
    is_credit = any(k in low for k in ("recharged", "credited", "topup", "top-up"))
    is_debit = any(k in low for k in ("debited", "deducted", "paid", "spent", "crossed", "toll fee", "used at"))
    if not is_fastag or is_non_debit_event or (is_credit and not is_debit) or not is_debit:
        return {"ok": True, "is_debit": False, "reason": "Not a FASTag toll debit message."}

    amount = _extract_amount(text)
    if amount is None:
        return {"ok": True, "is_debit": False, "reason": "Could not detect toll ₹ amount."}

    plaza = ""
    for pat in (
        r"(?:at|plaza\s*[:\-]?|for)\s+([A-Za-z0-9][A-Za-z0-9\s\-&/().]{2,48}?)(?:\s+(?:on|dated|bal(?:ance)?|avl|ref|txn|dt|for|with)\b|[.,;]|$)",
    ):
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            candidate = m.group(1).strip(" -.,:")
            if len(candidate) >= 3 and candidate.lower() not in ("your", "rs", "inr", "fastag"):
                plaza = candidate
                break
    if not plaza:
        plaza = "FASTag Toll Plaza"

    m_ref = re.search(r"(?:txn|ref|utr|id)\s*[:#\-]?\s*([A-Za-z0-9]{6,24})", text, flags=re.IGNORECASE)
    txn_ref = m_ref.group(1).lower() if m_ref else ""
    day = _extract_date_str(text) or datetime.now(IST).strftime("%Y-%m-%d")
    m_time = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
    hhmm = f"{int(m_time.group(1)):02d}:{int(m_time.group(2)):02d}" if m_time else datetime.now(IST).strftime("%H:%M")
    event_time = f"{day} {hhmm}:00"
    dedupe_key = f"{day}:{hhmm}:{amount}:{plaza.lower()}:{txn_ref}"
    raw_hash = hashlib.sha256(dedupe_key.encode("utf-8")).hexdigest()[:16]

    return {
        "ok": True,
        "is_debit": True,
        "amount": amount,
        "plaza": plaza,
        "title": f"FASTag: {plaza}" if not plaza.lower().startswith("fastag") else plaza,
        "event_time": event_time,
        "raw_hash": raw_hash,
        # Never derive retry identity from the server receipt clock.
        "event_id": hashlib.sha256((("txn:" + txn_ref) if txn_ref else " ".join(text.lower().split())).encode()).hexdigest(),
    }


def compute_trip_plan(
    *,
    distance_km: float,
    round_trip: bool,
    current_fuel_l: Optional[float],
    tank_capacity_l: float,
    real_avg_kml: Optional[float],
    last_price_l: Optional[float],
    buffer_pct: float = 15.0,
) -> Dict[str, Any]:
    dist = max(0.0, float(distance_km or 0.0))
    total_km = round(dist * (2.0 if round_trip else 1.0), 1)
    avg = float(real_avg_kml) if (real_avg_kml and real_avg_kml > 0) else 10.0
    price = float(last_price_l) if (last_price_l and last_price_l > 0) else 102.0
    tank = max(20.0, float(tank_capacity_l or 45.0))
    curr_l = float(current_fuel_l) if current_fuel_l is not None else round(tank * 0.5, 1)

    liters_needed = round(total_km / avg, 2) if avg > 0 else 0.0
    est_cost = round(liters_needed * price, 2)
    remaining_l = round(curr_l - liters_needed, 2)
    remaining_pct = round(max(0.0, (remaining_l / tank) * 100.0), 1)
    reserve_l = tank * (max(5.0, min(35.0, buffer_pct)) / 100.0)
    buffer_km = round((curr_l - liters_needed) * avg, 0)
    extra_needed_l = round(max(0.0, (liters_needed + reserve_l) - curr_l), 1)

    if remaining_l < 0:
        verdict = "must_refuel"
        verdict_label = f"Must refuel (~{extra_needed_l} L needed)"
    elif remaining_l < reserve_l:
        verdict = "top_up"
        verdict_label = f"Top up recommended (+{extra_needed_l} L for {int(buffer_pct)}% buffer)"
    else:
        verdict = "go"
        verdict_label = f"Good to go ({round(remaining_pct)}% left at arrival)"

    return {
        "one_way_km": round(dist, 1),
        "total_km": total_km,
        "round_trip": bool(round_trip),
        "avg_kml_used": round(avg, 2),
        "avg_is_real": bool(real_avg_kml and real_avg_kml > 0),
        "price_per_l_used": round(price, 2),
        "current_fuel_l": round(curr_l, 1),
        "tank_capacity_l": tank,
        "liters_needed": liters_needed,
        "est_cost_inr": est_cost,
        "arrival_fuel_l": max(0.0, remaining_l),
        "arrival_fuel_pct": remaining_pct,
        "buffer_km": int(buffer_km),
        "extra_liters_needed": extra_needed_l,
        "verdict": verdict,
        "verdict_label": verdict_label,
    }


def compute_trip_split(
    *,
    title: str,
    people: int,
    start_date: str,
    end_date: str,
    distance_km: float,
    extra_tolls_inr: float,
    fuel_mode: str,
    refuels: List[Dict[str, Any]],
    costs: List[Dict[str, Any]],
    fuel_cost_per_km: Optional[float],
    avg_kml: Optional[float],
    last_price_l: Optional[float],
) -> Dict[str, Any]:
    n_people = max(1, min(20, int(people or 1)))
    s_day = (start_date or "")[:10]
    e_day = (end_date or "")[:10]

    def _in_range(ts: Optional[str]) -> bool:
        d = str(ts or "")[:10]
        if not d:
            return False
        if s_day and d < s_day:
            return False
        if e_day and d > e_day:
            return False
        return True

    matched_refuels = [r for r in refuels if _in_range(r.get("event_time"))] if (s_day or e_day) else []
    matched_costs = [c for c in costs if not c.get("is_income") and _in_range(c.get("event_time"))] if (s_day or e_day) else []

    if fuel_mode == "actual_refuels" and matched_refuels:
        fuel_total = round(sum(float(r.get("effective_cost_inr") or r.get("cost_inr") or 0) for r in matched_refuels), 2)
    elif distance_km > 0:
        cpk = float(fuel_cost_per_km) if fuel_cost_per_km else (
            (float(last_price_l) / float(avg_kml)) if (last_price_l and avg_kml and avg_kml > 0) else 10.5
        )
        fuel_total = round(float(distance_km) * cpk, 2)
    else:
        fuel_total = round(sum(float(r.get("effective_cost_inr") or r.get("cost_inr") or 0) for r in matched_refuels), 2)

    logged_other = round(sum(float(c.get("amount") or 0) for c in matched_costs), 2)
    manual_tolls = round(max(0.0, float(extra_tolls_inr or 0)), 2)
    total = round(fuel_total + logged_other + manual_tolls, 2)
    per_person = round(total / n_people, 2)

    trip_name = (title or "Road Trip").strip()
    date_lbl = f"{s_day} to {e_day}" if (s_day and e_day and s_day != e_day) else (s_day or e_day or "Custom")
    share_lines = [
        f"Venue HX8 Trip Split — {trip_name}",
        f"Dates: {date_lbl}" + (f" ({distance_km:.0f} km)" if distance_km > 0 else ""),
        f"• Fuel: ₹{fuel_total:,.2f}",
    ]
    if logged_other > 0:
        share_lines.append(f"• Logged Tolls/Costs: ₹{logged_other:,.2f}")
    if manual_tolls > 0:
        share_lines.append(f"• Extra Tolls/Parking: ₹{manual_tolls:,.2f}")
    share_lines.extend([
        f"Total: ₹{total:,.2f}",
        f"Split ({n_people} people): ₹{per_person:,.2f} / person",
    ])
    return {
        "title": trip_name,
        "people": n_people,
        "start_date": s_day,
        "end_date": e_day,
        "fuel_inr": fuel_total,
        "logged_costs_inr": logged_other,
        "extra_tolls_inr": manual_tolls,
        "total_inr": total,
        "per_person_inr": per_person,
        "matched_refuels_count": len(matched_refuels),
        "matched_costs_count": len(matched_costs),
        "share_text": "\n".join(share_lines),
    }


def fresh_observation(stamp, now=None):
    dt = parse_dt(stamp)
    return bool(dt and -300 <= ((now or datetime.now(IST)) - dt).total_seconds() <= 1800)


def can_anchor(latest, now=None):
    return bool(latest and latest.get("activity") in ("parked", "sleeping")
                and latest.get("lat") is not None and latest.get("lon") is not None
                and fresh_observation(latest.get("vehicle_time"), now)
                and fresh_observation(latest.get("location_time"), now))


def evaluate_valet_rules(
    valet_cfg: Optional[Dict[str, Any]],
    latest: Optional[Dict[str, Any]],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Evaluate Valet / Service Center Guard rules off cached snapshots (0 extra wakes)."""
    cfg = dict(valet_cfg or {})
    if not cfg.get("enabled") or not latest:
        return {"cfg": cfg, "violations": []}

    cur_now = now or datetime.now(IST)
    violations: List[Dict[str, str]] = []
    max_spd = float(cfg.get("max_speed_kmh") or 60.0)
    rad_m = float(cfg.get("radius_m") or 500.0)
    started = parse_dt(cfg.get("started_at"))

    def usable(stamp):
        return fresh_observation(stamp, cur_now) and (not started or parse_dt(stamp) >= started)

    vt, gt = latest.get("vehicle_time"), latest.get("location_time")
    gps = usable(gt) and latest.get("lat") is not None and latest.get("lon") is not None
    if cfg.get("anchor_lat") is None or cfg.get("anchor_lon") is None:
        if gps and can_anchor(latest, cur_now):
            cfg.update(anchor_lat=latest["lat"], anchor_lon=latest["lon"], outside=False)
        else:
            cfg["gps_state"] = "Awaiting parked GPS"
    if cfg.get("anchor_lat") is not None and cfg.get("anchor_lon") is not None:
        cfg["gps_state"] = "Monitoring" if gps else "Waiting for fresh GPS"
        if gps and gt > (cfg.get("checked_fix") or ""):
            dist = _haversine_m(cfg["anchor_lat"], cfg["anchor_lon"], latest["lat"], latest["lon"])
            if dist > rad_m and not cfg.get("outside"):
                violations.append(dict(key="valet_geofence", title=f"Valet geofence exit ({dist:.0f} m)",
                                       body=f"Outside the {rad_m:.0f} m boundary at {gt} IST.",
                                       priority="critical", time=gt))
            cfg.update(outside=dist > rad_m, checked_fix=gt, last_distance_m=round(dist))

    spd = latest.get("wheel_speed_kmh") if usable(vt) else None
    stamp = vt
    if spd is None and gps:
        spd, stamp = latest.get("gps_speed_kmh"), gt
    if spd is not None and 0 <= spd <= 350 and stamp > (cfg.get("checked_speed") or ""):
        cfg["max_seen_speed"] = max(spd, cfg.get("max_seen_speed") or 0)
        if spd > max_spd and not cfg.get("speeding"):
            violations.append(dict(key="valet_speed", title=f"Valet speed limit exceeded ({spd:.0f} km/h)",
                                   body=f"Above {max_spd:.0f} km/h at {stamp} IST.",
                                   priority="critical", time=stamp))
        cfg.update(speeding=spd > max_spd, checked_speed=stamp)

    start_odo = cfg.get("anchor_odo_km")
    curr_odo = latest.get("odometer_km")
    if start_odo is not None and curr_odo is not None and float(curr_odo) >= float(start_odo):
        cfg["distance_driven_km"] = round(float(curr_odo) - float(start_odo), 1)

    if usable(vt) and (parse_dt(vt).hour >= 22 or parse_dt(vt).hour < 7) and latest.get("activity") == "driving":
        violations.append({
            "key": "valet_afterhours",
            "title": "Valet After-Hours Movement",
            "body": f"Vehicle detected driving at {parse_dt(vt).strftime('%H:%M')} while Valet Guard is ON.",
            "priority": "critical",
        })

    if violations:
        existing = list(cfg.get("alerts") or [])
        seen_ts = {(a.get("key"), a.get("time")) for a in existing}
        violations = [v for v in violations if (v["key"], v.get("time", vt)) not in seen_ts]
        for v in violations:
            existing.insert(0, {"key": v["key"], "title": v["title"], "body": v["body"], "time": v.get("time", vt)})
        cfg["alerts"] = existing[:15]

    return {"cfg": cfg, "violations": violations}


def build_service_brief(dash: Dict[str, Any]) -> Dict[str, Any]:
    latest = dash.get("latest") or {}
    f = dash.get("fuelio") or {}
    st = f.get("stats") or {}
    sm = dash.get("smart") or {}
    bf = sm.get("battery_forecast") or {}
    ch = sm.get("city_highway_split") or {}
    dr = sm.get("efficiency_drift") or {}
    tyres = dash.get("tyre_logs") or []
    reminders = f.get("reminders") or []
    alerts = (dash.get("analytics") or {}).get("alerts") or []
    veh = (f.get("vehicles") or [{}])[0]

    lines = [
        f"Service Visit Brief — {veh.get('make', 'Hyundai')} {veh.get('name', 'Venue HX8')}",
        f"Generated: {datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')}",
        f"Odometer: {latest.get('odometer_km', '—')} km · Fuel: {latest.get('fuel_pct_smoothed') or latest.get('fuel_pct') or '—'}% · 12V: {latest.get('battery_12v_pct', '—')}%",
        f"Avg Economy (True Tank): {st.get('weighted_avg_kml', '—')} km/L (Best {st.get('best_kml', '—')}, Worst {st.get('worst_kml', '—')})",
    ]
    if dr and dr.get("delta_pct") is not None:
        lines.append(f"Recent 3-Cycle Trend: {dr.get('recent_3_avg_kml')} km/L ({dr.get('delta_pct'):+}%, {dr.get('speed_context', 'mixed')})")
    if ch.get("modes"):
        lines.append("Driving Mix: " + ", ".join(f"{m['label']} {m['pct']}%" for m in ch["modes"]))
    if bf.get("drop_pct_per_day") is not None:
        lines.append(f"12V Parked Drain: -{bf['drop_pct_per_day']}%/day ({bf.get('health_status')})")
    if tyres:
        t0 = tyres[0]
        lines.append(f"Last Tyre Log ({str(t0.get('event_time',''))[:10]}): {t0.get('event_type')} · {t0.get('fl_psi')}/{t0.get('fr_psi')}/{t0.get('rl_psi')}/{t0.get('rr_psi')} PSI")
    due = [r for r in reminders if not r.get("completed") and r.get("status") in ("overdue", "due_soon")]
    if due:
        lines.append("Due / Overdue: " + "; ".join(f"{r.get('title')} ({r.get('status')})" for r in due[:6]))
    if alerts:
        lines.append("Active Warnings: " + "; ".join(a.get("title", "") for a in alerts[:5]))

    return {
        "generated_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"),
        "vehicle": f"{veh.get('make', 'Hyundai')} {veh.get('name', 'Venue HX8')}".strip(),
        "plate": veh.get("plate") or "",
        "odometer_km": latest.get("odometer_km"),
        "battery_12v_pct": latest.get("battery_12v_pct"),
        "battery_forecast": bf,
        "weighted_avg_kml": st.get("weighted_avg_kml"),
        "best_kml": st.get("best_kml"),
        "worst_kml": st.get("worst_kml"),
        "tco_per_km": st.get("tco_per_km"),
        "efficiency_drift": dr,
        "city_highway_split": ch,
        "last_tyre": tyres[0] if tyres else None,
        "tyre_logs": tyres[:5],
        "due_reminders": due[:10],
        "active_alerts": alerts,
        "recent_costs": (f.get("costs") or [])[:8],
        "share_text": "\n".join(lines),
    }


def render_service_brief_html(brief: Dict[str, Any]) -> str:
    e = html.escape
    alerts_html = "".join(
        f"<li><strong>{e(str(a.get('title','')))}</strong>: {e(str(a.get('detail','')))}</li>"
        for a in (brief.get("active_alerts") or [])
    ) or "<li>No active vehicle warnings.</li>"
    due_html = "".join(
        f"<tr><td>{e(str(r.get('title','')))}</td><td>{e(str(r.get('category','')))}</td><td>{e(str(r.get('status','').upper()))}</td><td>{e(str(r.get('due_date') or r.get('due_odo_km') or '—'))}</td></tr>"
        for r in (brief.get("due_reminders") or [])
    ) or "<tr><td colspan='4'>All scheduled reminders up to date.</td></tr>"
    tyre_rows = []
    for t in (brief.get("tyre_logs") or []):
        psi_str = f"{t.get('fl_psi')}/{t.get('fr_psi')}/{t.get('rl_psi')}/{t.get('rr_psi')} PSI"
        tyre_rows.append(
            f"<tr><td>{e(str(t.get('event_time',''))[:10])}</td><td>{e(str(t.get('event_type','')))}</td>"
            f"<td>{e(str(t.get('odometer_km') or '—'))}</td><td>{e(psi_str)}</td></tr>"
        )
    tyre_html = "".join(tyre_rows) or "<tr><td colspan='4'>No tyre logs recorded.</td></tr>"
    cost_html = "".join(
        f"<tr><td>{e(str(c.get('event_time',''))[:10])}</td><td>{e(str(c.get('title','')))}</td><td>{e(str(c.get('category_name') or c.get('category') or ''))}</td><td style='text-align:right'>₹{float(c.get('amount') or 0):,.2f}</td></tr>"
        for c in (brief.get("recent_costs") or [])
    ) or "<tr><td colspan='4'>No recent service/cost records.</td></tr>"

    bf = brief.get("battery_forecast") or {}
    drain_txt = f"-{bf['drop_pct_per_day']}%/day ({bf.get('health_status','')})" if bf.get("drop_pct_per_day") is not None else "Insufficient parked span"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Service Visit Brief — {e(brief['vehicle'])}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; color: #0f172a; max-width: 820px; margin: 24px auto; padding: 0 20px; line-height: 1.45; }}
  .hdr {{ display:flex; justify-content:space-between; align-items:flex-end; border-bottom:2px solid #0f172a; padding-bottom:10px; margin-bottom:18px; }}
  .grid {{ display:grid; grid-template-columns:repeat(4,1fr); gap:10px; margin-bottom:18px; }}
  .box {{ border:1px solid #cbd5e1; border-radius:8px; padding:10px; }}
  .lbl {{ font-size:10px; text-transform:uppercase; letter-spacing:.06em; color:#64748b; font-weight:700; }}
  .val {{ font-size:18px; font-weight:800; margin-top:2px; font-variant-numeric:tabular-nums; }}
  h2 {{ font-size:13px; text-transform:uppercase; letter-spacing:.06em; color:#334155; margin:18px 0 6px; border-bottom:1px solid #e2e8f0; padding-bottom:4px; }}
  table {{ width:100%; border-collapse:collapse; font-size:12.5px; }}
  th, td {{ border-bottom:1px solid #e2e8f0; padding:6px 8px; text-align:left; }}
  th {{ color:#475569; font-weight:700; font-size:11px; text-transform:uppercase; }}
  .print-btn {{ background:#4f46e5; color:#fff; border:0; border-radius:6px; padding:8px 14px; font-weight:700; cursor:pointer; }}
  @media print {{ .no-print {{ display:none; }} body {{ margin:0; max-width:none; }} }}
</style>
</head>
<body>
  <div class="hdr">
    <div>
      <div style="font-size:11px;color:#4f46e5;font-weight:700;text-transform:uppercase;letter-spacing:.08em">Hyundai Service Visit Brief</div>
      <h1 style="margin:2px 0 0;font-size:22px">{e(brief['vehicle'])}</h1>
      <div style="font-size:12px;color:#64748b">Generated {e(brief['generated_at'])}</div>
    </div>
    <button class="print-btn no-print" onclick="window.print()">Print / Save PDF</button>
  </div>
  <div class="grid">
    <div class="box"><div class="lbl">Odometer</div><div class="val">{e(str(brief.get('odometer_km') or '—'))} km</div></div>
    <div class="box"><div class="lbl">True Tank Avg</div><div class="val">{e(str(brief.get('weighted_avg_kml') or '—'))} km/L</div></div>
    <div class="box"><div class="lbl">12V Battery</div><div class="val">{e(str(brief.get('battery_12v_pct') or '—'))}%</div></div>
    <div class="box"><div class="lbl">Parked Drain</div><div class="val" style="font-size:13px">{e(drain_txt)}</div></div>
  </div>
  <h2>Active Warnings &amp; Observations</h2>
  <ul style="font-size:13px;margin:4px 0 0;padding-left:18px">{alerts_html}</ul>
  <h2>Due / Overdue Reminders</h2>
  <table><thead><tr><th>Item</th><th>Category</th><th>Status</th><th>Due</th></tr></thead><tbody>{due_html}</tbody></table>
  <h2>Recent Tyre Logs</h2>
  <table><thead><tr><th>Date</th><th>Event</th><th>Odo (km)</th><th>Pressure</th></tr></thead><tbody>{tyre_html}</tbody></table>
  <h2>Recent Costs &amp; Services</h2>
  <table><thead><tr><th>Date</th><th>Title</th><th>Category</th><th style="text-align:right">Amount</th></tr></thead><tbody>{cost_html}</tbody></table>
  <p style="font-size:10.5px;color:#94a3b8;margin-top:20px">Source: Venue HX8 Hub (cloud-cached Bluelink telemetry + verified fuel logs). License plate omitted for privacy.</p>
</body>
</html>"""
