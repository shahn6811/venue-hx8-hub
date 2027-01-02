"""
India Connected-Car Intelligence Suite for Venue HX8 Hub.

100% Free (₹0 / $0), zero paid APIs, zero DB schema migrations, zero automatic
Wake Car calls. All 16 capabilities compute purely from cached Bluelink
snapshots, fuel logs, trips, costs, tyres, documents, and app_meta JSON.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
import math
from typing import Any, Callable, Dict, List, Optional

from time_utils import IST, parse_dt as _parse_dt


def _f(val: Any) -> Optional[float]:
    try:
        if val in (None, ""):
            return None
        num = float(val)
        return num if math.isfinite(num) else None
    except (ValueError, TypeError):
        return None


def _is_toll_cost(cost: Dict[str, Any]) -> bool:
    if cost.get("is_income"):
        return False
    cat = str(cost.get("category_name") or cost.get("category") or "").lower()
    title = str(cost.get("title") or "").lower()
    if "recharge" in title or "topup" in title or "top-up" in title or "top up" in title:
        return False
    return ("toll" in cat) or ("fastag" in title) or ("toll" in title)


def _is_fastag_recharge(cost: Dict[str, Any]) -> bool:
    if cost.get("is_income"):
        return False
    title = str(cost.get("title") or "").lower()
    return "fastag" in title and any(k in title for k in ("recharge", "topup", "top-up", "top up", "wallet", "load"))


def _is_wash_cost(cost: Dict[str, Any]) -> bool:
    if cost.get("is_income"):
        return False
    hay = f"{cost.get('category_name') or cost.get('category') or ''} {cost.get('title') or ''}".lower()
    return any(k in hay for k in ("wash", "detail", "ceramic", "ppf", "polish", "underbody"))


def _is_service_cost(cost: Dict[str, Any]) -> bool:
    if cost.get("is_income"):
        return False
    hay = f"{cost.get('category_name') or cost.get('category') or ''} {cost.get('title') or ''}".lower()
    return any(k in hay for k in ("service", "maint", "repair", "asc", "hyundai", "oil", "brake", "clutch", "filter"))


def _speed_bucket(avg_kmh: Optional[float]) -> str:
    if avg_kmh is None or avg_kmh <= 0:
        return "unknown"
    if avg_kmh < 25:
        return "city"
    if avg_kmh < 48:
        return "mixed"
    return "highway"


def compute_toll_trip_match(trips: List[Dict[str, Any]], costs: List[Dict[str, Any]]) -> Dict[str, Any]:
    tolls = [c for c in costs if _is_toll_cost(c)]
    parsed_trips = []
    for t in trips:
        st = _parse_dt(t.get("start_time"))
        en = _parse_dt(t.get("end_time")) or st
        if st and en:
            if en < st:
                en = st
            parsed_trips.append((t, st - timedelta(minutes=10), en + timedelta(minutes=15)))

    trip_tolls: Dict[str, Dict[str, Any]] = {}
    unmatched = 0
    total_matched = 0.0

    for c in tolls:
        ct = _parse_dt(c.get("event_time"))
        amt = _f(c.get("amount")) or 0.0
        if not ct or amt <= 0:
            continue
        hit_uid = None
        for t, win_start, win_end in parsed_trips:
            if win_start <= ct <= win_end:
                hit_uid = str(t.get("uid") or f"{t.get('source', 'bluelink')}:{t.get('id')}")
                break
        if hit_uid:
            slot = trip_tolls.setdefault(hit_uid, {"total_inr": 0.0, "count": 0, "items": []})
            slot["total_inr"] = round(slot["total_inr"] + amt, 2)
            slot["count"] += 1
            slot["items"].append({
                "id": c.get("id"),
                "title": str(c.get("title") or "Toll"),
                "amount": round(amt, 2),
                "event_time": str(c.get("event_time") or ""),
            })
            total_matched += amt
        else:
            unmatched += 1

    return {
        "trip_tolls": trip_tolls,
        "unmatched_count": unmatched,
        "total_tolls_logged": len(tolls),
        "total_matched_inr": round(total_matched, 2),
    }


def compute_e20_breakeven(grades: List[Dict[str, Any]], avg_km_per_day: Optional[float]) -> Optional[Dict[str, Any]]:
    usable = [g for g in (grades or []) if _f(g.get("avg_price_l")) and _f(g.get("avg_kml"))]
    if len(usable) < 2:
        return None
    by_price = sorted(usable, key=lambda g: float(g["avg_price_l"]))
    base = by_price[0]
    prem = by_price[-1]
    bp = float(base["avg_price_l"])
    pp = float(prem["avg_price_l"])
    bk = float(base["avg_kml"])
    pk = float(prem["avg_kml"])
    if bp <= 0 or bk <= 0 or pp <= bp:
        return None
    req_gain_pct = round(((pp / bp) - 1.0) * 100.0, 2)
    actual_gain_pct = round(((pk / bk) - 1.0) * 100.0, 2)
    base_cpk = bp / bk
    prem_cpk = pp / pk
    delta_cpk = round(prem_cpk - base_cpk, 2)  # positive => premium costs more/km
    km_month = max(0.0, float(avg_km_per_day or 30.0)) * 30.0
    monthly_delta = round(delta_cpk * km_month, 0)
    if abs(delta_cpk) <= 0.15:
        verdict = "Roughly cost-neutral — pick whichever runs smoother."
        status = "tie"
    elif delta_cpk < 0:
        verdict = f"{prem['fuel_type']} actually saves ~₹{abs(int(monthly_delta)):,}/mo vs {base['fuel_type']}."
        status = "premium_wins"
    else:
        verdict = f"{base['fuel_type']} is cheaper by ~₹{int(monthly_delta):,}/mo (needs +{req_gain_pct}% km/L to break even)."
        status = "base_wins"
    return {
        "base_grade": str(base.get("fuel_type") or "Regular"),
        "premium_grade": str(prem.get("fuel_type") or "Premium"),
        "base_price_l": round(bp, 2),
        "premium_price_l": round(pp, 2),
        "base_kml": round(bk, 2),
        "premium_kml": round(pk, 2),
        "base_cpk": round(base_cpk, 2),
        "premium_cpk": round(prem_cpk, 2),
        "req_gain_pct": req_gain_pct,
        "actual_gain_pct": actual_gain_pct,
        "delta_cpk": delta_cpk,
        "monthly_delta_inr": int(monthly_delta),
        "monthly_km_basis": round(km_month, 0),
        "status": status,
        "verdict": verdict,
    }


def compute_wash_care(
    latest: Optional[Dict[str, Any]],
    costs: List[Dict[str, Any]],
    trips: List[Dict[str, Any]],
    snapshots: List[Dict[str, Any]],
    dust_threshold: float,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    now_dt = now or datetime.now(IST)
    washes = [c for c in costs if _is_wash_cost(c)]
    washes.sort(key=lambda c: str(c.get("event_time") or ""), reverse=True)
    last_wash = washes[0] if washes else None
    cur_odo = _f((latest or {}).get("odometer_km"))
    last_wash_dt = _parse_dt(last_wash.get("event_time")) if last_wash else None
    last_wash_odo = _f(last_wash.get("odometer_km")) if last_wash else None

    km_since = round(max(0.0, cur_odo - last_wash_odo), 0) if (cur_odo is not None and last_wash_odo is not None) else None
    days_since = max(0, (now_dt - last_wash_dt).days) if last_wash_dt else None

    trips_since = 0
    hwy_since = 0
    if last_wash_dt:
        for t in trips:
            td = _parse_dt(t.get("start_time"))
            if td and td >= last_wash_dt:
                trips_since += 1
                if (_f(t.get("distance_km")) or 0) >= 50:
                    hwy_since += 1

    dust_spikes = 0
    for s in snapshots:
        sd = _parse_dt(s.get("vehicle_time") or s.get("fetched_at"))
        if last_wash_dt and sd and sd < last_wash_dt:
            continue
        pm = _f(s.get("fine_dust_pm"))
        if pm is not None and pm > dust_threshold:
            dust_spikes += 1

    if not last_wash:
        urgency = "info"
        msg = "Log a Wash / Detailing cost entry to start tracking care intervals."
    elif (days_since is not None and days_since >= 21) or (km_since is not None and km_since >= 800) or hwy_since >= 2:
        urgency = "warn"
        msg = "Due for a quick wash — grime, brake dust, or highway bugs may be building up."
    else:
        urgency = "ok"
        msg = "Paint & underbody look fresh."
    return {
        "last_wash_title": str(last_wash.get("title") or "Wash") if last_wash else None,
        "last_wash_date": str(last_wash.get("event_time") or "")[:10] if last_wash else None,
        "last_wash_odo": last_wash_odo,
        "km_since": km_since,
        "days_since": days_since,
        "trips_since": trips_since,
        "highway_trips_since": hwy_since,
        "dust_spikes_since": dust_spikes,
        "urgency": urgency,
        "message": msg,
    }


def compute_seasonal_coach(
    tyres: List[Dict[str, Any]],
    latest: Optional[Dict[str, Any]],
    battery_forecast: Optional[Dict[str, Any]],
    dust_threshold: float,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    now_dt = now or datetime.now(IST)
    m = now_dt.month
    if m in (3, 4, 5):
        season = "Summer Heat"
        headline = "High tarmac temps raise tyre PSI & accelerate 12V discharge."
        tips = [
            {"kind": "tyres", "severity": "info", "text": "Check tyres cold in the morning — 45°C roads add +3–4 PSI hot."},
            {"kind": "battery", "severity": "info", "text": "Park in shade when possible; heat accelerates 12V plate aging."},
            {"kind": "coolant", "severity": "ok", "text": "Top up washer fluid & inspect AC cabin filter before highway trips."},
        ]
    elif m in (6, 7, 8, 9):
        season = "Monsoon"
        headline = "Wet grip, aquaplaning tread margin & brake drying matter most."
        tips = [
            {"kind": "tyres", "severity": "warn", "text": "Keep tread ≥ 3.0 mm during monsoon (wet braking degrades sharply below 3 mm)."},
            {"kind": "brakes", "severity": "info", "text": "Gently drag brakes after deep puddles to dry rotors; check wiper blades."},
            {"kind": "body", "severity": "info", "text": "Rinse underbody & wheel arches after muddy runs to slow rusting."},
        ]
    elif m in (10, 11, 12, 1):
        season = "Winter / Smog"
        headline = "Cool mornings, fog visibility & peak AQI stress cabin filters."
        tips = [
            {"kind": "tyres", "severity": "info", "text": "Cold air drops pressure ~1 PSI per 5°C — verify 33/33/32/32 PSI."},
            {"kind": "aqi", "severity": "warn", "text": "Use cabin recirculation in heavy smog; inspect PM2.5 filter every 5,000 km."},
            {"kind": "lights", "severity": "ok", "text": "Keep fog lamps & demister ready for early-morning highway runs."},
        ]
    else:
        season = "Transition"
        headline = "Mild conditions — ideal window for alignment, PUC & detailing."
        tips = [
            {"kind": "care", "severity": "ok", "text": "Good time for wheel alignment/balancing before peak summer travel."},
        ]

    # Condition on real sensor/log readings (zero Wake Car)
    latest_tyre = tyres[0] if tyres else {}
    treads = [_f(latest_tyre.get(k)) for k in ("fl_tread_mm", "fr_tread_mm", "rl_tread_mm", "rr_tread_mm")]
    min_tread = min([x for x in treads if x is not None], default=None)
    if min_tread is not None and m in (6, 7, 8, 9) and min_tread < 3.0:
        tips.insert(0, {"kind": "tyres", "severity": "danger", "text": f"Logged tread min is {min_tread:.1f} mm — monsoon aquaplaning risk!"})

    drop = _f((battery_forecast or {}).get("drop_pct_per_day"))
    if drop is not None and drop > 1.8:
        tips.insert(0, {"kind": "battery", "severity": "warn", "text": f"12V self-discharge is {drop:.1f}%/day — avoid prolonged multi-week parking without a drive."})

    pm = _f((latest or {}).get("fine_dust_pm"))
    if pm is not None and pm > dust_threshold:
        tips.insert(0, {"kind": "aqi", "severity": "warn", "text": f"Last cached cabin PM2.5 was {pm:.0f} (above {dust_threshold:.0f}) — check air purifier / filter."})

    return {
        "season": season,
        "month": m,
        "headline": headline,
        "tips": tips[:5],
    }


def compute_highway_corridors(
    trips: List[Dict[str, Any]],
    trip_tolls: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    labels: Dict[str, str] = {}
    for t in trips:
        dist = _f(t.get("distance_km")) or 0.0
        if dist < 5.0:
            continue
        slat, slon = _f(t.get("start_lat")), _f(t.get("start_lon"))
        elat, elon = _f(t.get("end_lat")), _f(t.get("end_lon"))
        if None in (slat, slon, elat, elon):
            continue
        # Round to ~1.5 km grid cells (0.015 deg) for zero-API grouping
        a = f"{round(slat / 0.015) * 0.015:.3f},{round(slon / 0.015) * 0.015:.3f}"
        b = f"{round(elat / 0.015) * 0.015:.3f},{round(elon / 0.015) * 0.015:.3f}"
        key = " ↔ ".join(sorted([a, b]))
        buckets[key].append(t)
        if key not in labels:
            s_lbl = str(t.get("start_label") or t.get("label") or t.get("title") or "Start").strip()[:28]
            labels[key] = s_lbl

    rows = []
    for key, grp in buckets.items():
        if len(grp) < 2:
            continue
        dists = [_f(x.get("distance_km")) or 0.0 for x in grp]
        durs = [_f(x.get("duration_min")) for x in grp if _f(x.get("duration_min"))]
        kmls = [_f(x.get("trip_avg_kml")) for x in grp if (_f(x.get("trip_avg_kml")) or 0) > 0]
        fuel_inrs = [_f(x.get("trip_cost")) or 0.0 for x in grp]
        toll_inrs = [
            float((trip_tolls.get(str(x.get("uid") or f"{x.get('source', 'bluelink')}:{x.get('id')}")) or {}).get("total_inr") or 0.0)
            for x in grp
        ]
        avg_fuel = sum(fuel_inrs) / len(grp)
        avg_toll = sum(toll_inrs) / len(grp)
        rows.append({
            "key": key,
            "label": labels.get(key) or "Repeat Corridor",
            "trips": len(grp),
            "avg_km": round(sum(dists) / len(grp), 1),
            "avg_min": round(sum(durs) / len(durs), 0) if durs else None,
            "avg_kml": round(sum(kmls) / len(kmls), 2) if kmls else None,
            "best_kml": round(max(kmls), 2) if kmls else None,
            "avg_fuel_inr": round(avg_fuel, 0),
            "avg_toll_inr": round(avg_toll, 0),
            "avg_total_inr": round(avg_fuel + avg_toll, 0),
        })
    rows.sort(key=lambda r: (-r["trips"], -r["avg_km"]))
    # Disambiguate duplicate corridor labels (e.g., two different "Evening drive" clusters).
    top = rows[:10]
    counts: Dict[str, int] = defaultdict(int)
    for r in top:
        counts[r["label"]] += 1
    for r in top:
        if counts[r["label"]] > 1:
            r["label"] = f"{r['label']} · {r['avg_km']:.1f} km"
    return top


def compute_asc_audit(costs: List[Dict[str, Any]], asc_meta: Dict[str, Any]) -> Dict[str, Any]:
    meta = asc_meta if isinstance(asc_meta, dict) else {}
    visits = []
    flagged = 0
    total_inr = 0.0
    variances = []
    for c in costs:
        if not _is_service_cost(c):
            continue
        cid = str(c.get("id"))
        m = meta.get(cid) if isinstance(meta.get(cid), dict) else {}
        amt = _f(c.get("amount")) or 0.0
        est = _f(m.get("estimate_inr"))
        total_inr += amt
        var_pct = round(((amt - est) / est) * 100.0, 1) if (est and est > 0) else None
        is_flagged = bool(var_pct is not None and var_pct > 10.0)
        if is_flagged:
            flagged += 1
        if var_pct is not None:
            variances.append(var_pct)
        visits.append({
            "cost_id": c.get("id"),
            "event_time": str(c.get("event_time") or "")[:10],
            "title": str(c.get("title") or "Service"),
            "amount_inr": round(amt, 2),
            "odometer_km": _f(c.get("odometer_km")),
            "asc_name": str(m.get("asc_name") or ""),
            "estimate_inr": round(est, 2) if est is not None else None,
            "variance_pct": var_pct,
            "warranty_covered": bool(m.get("warranty_covered")),
            "flagged": is_flagged,
        })
    visits.sort(key=lambda v: v["event_time"], reverse=True)
    return {
        "visits": visits[:20],
        "flagged_count": flagged,
        "total_service_inr": round(total_inr, 2),
        "avg_variance_pct": round(sum(variances) / len(variances), 1) if variances else None,
    }


def compute_fastag_wallet(
    costs: List[Dict[str, Any]],
    trips: List[Dict[str, Any]],
    trip_tolls: Dict[str, Dict[str, Any]],
    anchor: Dict[str, Any],
    low_threshold_inr: float,
) -> Dict[str, Any]:
    anc = anchor if isinstance(anchor, dict) else {}
    anc_bal = _f(anc.get("balance_inr"))
    anc_dt = _parse_dt(anc.get("at")) if anc.get("at") else None

    recharges = 0.0
    tolls = 0.0
    for c in costs:
        ct = _parse_dt(c.get("event_time"))
        if anc_dt and ct and ct < anc_dt:
            continue
        amt = _f(c.get("amount")) or 0.0
        if _is_fastag_recharge(c):
            recharges += amt
        elif _is_toll_cost(c):
            tolls += amt

    est_bal = round((anc_bal if anc_bal is not None else 0.0) + recharges - tolls, 2)
    hwy_km = 0.0
    hwy_toll = 0.0
    for t in trips:
        dist = _f(t.get("distance_km")) or 0.0
        uid = str(t.get("uid") or f"{t.get('source', 'bluelink')}:{t.get('id')}")
        tl = float((trip_tolls.get(uid) or {}).get("total_inr") or 0.0)
        if dist >= 30 and tl > 0:
            hwy_km += dist
            hwy_toll += tl
    toll_per_km = round(hwy_toll / hwy_km, 2) if hwy_km > 0 else None

    status = "low" if est_bal < low_threshold_inr else ("watch" if est_bal < low_threshold_inr * 1.5 else "ok")
    if anc_bal is None and recharges == 0 and tolls == 0:
        status = "unset"
    return {
        "est_balance_inr": est_bal,
        "total_recharges_inr": round(recharges, 2),
        "total_tolls_inr": round(tolls, 2),
        "anchor_balance_inr": anc_bal,
        "anchor_at": str(anc.get("at") or "") if anc_bal is not None else None,
        "low_threshold_inr": round(low_threshold_inr, 0),
        "avg_toll_per_highway_km": toll_per_km,
        "status": status,
    }


def compute_pump_blackbox(refuels: List[Dict[str, Any]], trips: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    asc = sorted(refuels, key=lambda r: str(r.get("event_time") or ""))
    # Build per-speed-bucket baseline across pure full-tank cycles
    cycles = []
    prev_full = None
    for r in asc:
        is_full = bool(r.get("full_tank"))
        missed = bool(r.get("missed_prev"))
        kml = _f(r.get("computed_kml"))
        cur_dt = _parse_dt(r.get("event_time"))
        if is_full and prev_full and not missed and kml and kml > 0:
            prev_dt = _parse_dt(prev_full.get("event_time"))
            speeds = []
            if prev_dt and cur_dt:
                for t in trips:
                    td = _parse_dt(t.get("start_time"))
                    sp = _f(t.get("avg_speed_kmh"))
                    if td and sp and prev_dt <= td <= cur_dt:
                        speeds.append(sp)
            avg_spd = sum(speeds) / len(speeds) if speeds else None
            cycles.append({
                "station": str(prev_full.get("station") or "Unknown station"),
                "fuel_type": str(prev_full.get("fuel_type") or "Petrol"),
                "date": str(r.get("event_time") or "")[:10],
                "kml": kml,
                "avg_speed_kmh": round(avg_spd, 1) if avg_spd is not None else None,
                "bucket": _speed_bucket(avg_spd),
            })
        if is_full:
            prev_full = r

    if not cycles:
        return []
    bucket_vals: Dict[str, List[float]] = defaultdict(list)
    overall_vals = [c["kml"] for c in cycles]
    for c in cycles:
        bucket_vals[c["bucket"]].append(c["kml"])
    overall_avg = sum(overall_vals) / len(overall_vals)

    out = []
    for c in reversed(cycles[-12:]):
        b_list = bucket_vals[c["bucket"]]
        if c["bucket"] != "unknown" and len(b_list) >= 2:
            expected = sum(b_list) / len(b_list)
            conf = "traffic-adjusted"
        else:
            expected = overall_avg
            conf = "overall baseline"
        delta_pct = round(((c["kml"] - expected) / expected) * 100.0, 1) if expected > 0 else 0.0
        if delta_pct <= -12.0:
            verdict = "suspect_drop"
        elif delta_pct >= 8.0:
            verdict = "strong"
        else:
            verdict = "normal"
        out.append({
            **c,
            "expected_kml": round(expected, 2),
            "delta_pct": delta_pct,
            "verdict": verdict,
            "confidence": conf,
        })
    return out


def compute_resale_dossier(
    refuels: List[Dict[str, Any]],
    costs: List[Dict[str, Any]],
    tyres: List[Dict[str, Any]],
    docs: List[Dict[str, Any]],
    bunk_tags: Dict[str, Any],
) -> Dict[str, Any]:
    odo_rows = sorted(
        [(str(r.get("event_time") or ""), _f(r.get("odometer_km"))) for r in refuels if _f(r.get("odometer_km")) is not None],
        key=lambda x: x[0],
    )
    monotonic = True
    max_jump = 0.0
    for i in range(1, len(odo_rows)):
        prev_o, cur_o = odo_rows[i - 1][1], odo_rows[i][1]
        if prev_o is not None and cur_o is not None:
            if cur_o < prev_o - 1.0:
                monotonic = False
            max_jump = max(max_jump, cur_o - prev_o)

    tyre_dates = sorted([_parse_dt(t.get("event_time")) for t in tyres if _parse_dt(t.get("event_time"))])
    avg_tyre_days = None
    if len(tyre_dates) >= 2:
        gaps = [(tyre_dates[i] - tyre_dates[i - 1]).days for i in range(1, len(tyre_dates))]
        avg_tyre_days = round(sum(gaps) / len(gaps), 0)

    service_cnt = sum(1 for c in costs if _is_service_cost(c))
    valid_docs = sum(1 for d in docs if d.get("status") in ("valid", "ok"))
    exp_docs = sum(1 for d in docs if d.get("status") == "expired")
    soon_docs = sum(1 for d in docs if d.get("status") == "expiring_soon")
    trusted_cnt = sum(1 for v in (bunk_tags or {}).values() if isinstance(v, dict) and v.get("tag") in ("trusted", "coco"))
    return {
        "odo_monotonic": monotonic,
        "odo_points_checked": len(odo_rows),
        "max_odo_jump_km": round(max_jump, 1),
        "tyre_check_count": len(tyres),
        "avg_days_between_tyre_checks": avg_tyre_days,
        "service_count": service_cnt,
        "doc_valid_count": valid_docs,
        "doc_expired_count": exp_docs,
        "doc_expiring_count": soon_docs,
        "trusted_bunks_count": trusted_cnt,
    }


def compute_arai_cab_gauge(
    f_stats: Dict[str, Any],
    city_hwy: Optional[Dict[str, Any]],
    avg_km_per_day: Optional[float],
    baselines: Dict[str, Any],
) -> Dict[str, Any]:
    bl = baselines if isinstance(baselines, dict) else {}
    arai = _f(bl.get("arai_kml")) or 18.3  # Venue HX8 1.0T petrol nominal reference (user-editable)
    cab_rate = _f(bl.get("cab_rate_per_km")) or 18.0
    real_avg = _f(f_stats.get("weighted_avg_kml"))
    tco_cpk = _f(f_stats.get("tco_per_km"))
    modes = (city_hwy or {}).get("modes") or []
    hwy_mode = next((m for m in modes if m.get("key") == "highway"), None)
    real_hwy = _f(hwy_mode.get("avg_kml")) if hwy_mode else None
    pct_arai = round((real_avg / arai) * 100.0, 1) if (real_avg and arai > 0) else None
    pct_hwy_arai = round((real_hwy / arai) * 100.0, 1) if (real_hwy and arai > 0) else None
    savings_cpk = round(cab_rate - tco_cpk, 2) if tco_cpk is not None else None
    km_month = max(0.0, float(avg_km_per_day or 30.0)) * 30.0
    monthly_delta = round(savings_cpk * km_month, 0) if savings_cpk is not None else None
    return {
        "arai_kml": round(arai, 1),
        "cab_rate_per_km": round(cab_rate, 1),
        "real_avg_kml": real_avg,
        "real_hwy_kml": real_hwy,
        "pct_of_arai": pct_arai,
        "pct_hwy_of_arai": pct_hwy_arai,
        "real_tco_per_km": tco_cpk,
        "savings_per_km_vs_cab": savings_cpk,
        "monthly_delta_vs_cab_inr": int(monthly_delta) if monthly_delta is not None else None,
        "monthly_km_basis": round(km_month, 0),
    }


def compute_driving_streaks(
    trips: List[Dict[str, Any]],
    refuels: List[Dict[str, Any]],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    now_dt = now or datetime.now(IST)
    cutoff = now_dt - timedelta(days=183)

    longest = None
    night_run = None
    for t in trips:
        dist = _f(t.get("distance_km")) or 0.0
        if dist > 0 and (longest is None or dist > longest["distance_km"]):
            longest = {"title": str(t.get("title") or "Trip"), "distance_km": round(dist, 1), "date": str(t.get("start_time") or "")[:10]}
        st = _parse_dt(t.get("start_time"))
        if st and (st.hour >= 22 or st.hour < 5) and dist >= 10:
            if night_run is None or dist > night_run["distance_km"]:
                night_run = {"title": str(t.get("title") or "Night Drive"), "distance_km": round(dist, 1), "date": str(t.get("start_time") or "")[:10]}

    best_tank = None
    pump_counts: Dict[str, int] = defaultdict(int)
    prices_6m: List[float] = []
    for r in refuels:
        kml = _f(r.get("computed_kml"))
        if kml and kml > 0 and (best_tank is None or kml > best_tank["kml"]):
            best_tank = {"kml": round(kml, 2), "station": str(r.get("station") or "—"), "date": str(r.get("event_time") or "")[:10]}
        st_name = str(r.get("station") or "").strip()
        if st_name:
            pump_counts[st_name] += 1
        rd = _parse_dt(r.get("event_time"))
        pr = _f(r.get("price_per_l"))
        if pr and pr > 0 and (rd is None or rd >= cutoff):
            prices_6m.append(pr)

    top_pump = None
    if pump_counts:
        name, cnt = max(pump_counts.items(), key=lambda kv: kv[1])
        top_pump = {"name": name, "visits": cnt}

    price_win = None
    if prices_6m:
        price_win = {
            "min_l": round(min(prices_6m), 2),
            "max_l": round(max(prices_6m), 2),
            "spread_l": round(max(prices_6m) - min(prices_6m), 2),
            "samples": len(prices_6m),
        }

    return {
        "longest_trip": longest,
        "best_tank": best_tank,
        "quietest_night_run": night_run,
        "top_pump": top_pump,
        "price_window_6m": price_win,
    }


def compute_india_insights(
    payload: Dict[str, Any],
    get_meta: Callable[[str, Any], Any],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    f = payload.get("fuelio") or {}
    sm = payload.get("smart") or {}
    settings = payload.get("settings") or {}
    latest = payload.get("latest") if sm.get("is_bluelink_vehicle") is not False else None

    trips = f.get("trips") or []
    costs = f.get("costs") or []
    refuels = f.get("refuels") or []
    tyres = payload.get("tyre_logs") or []
    docs = payload.get("documents") or []
    snaps = payload.get("snapshots") or []

    bunk_tags = get_meta("bunk_tags", {})
    if not isinstance(bunk_tags, dict):
        bunk_tags = {}
    asc_meta = get_meta("asc_meta", {})
    if not isinstance(asc_meta, dict):
        asc_meta = {}
    fastag_anchor = get_meta("fastag_anchor", {})
    if not isinstance(fastag_anchor, dict):
        fastag_anchor = {}
    baselines = get_meta("india_baselines", {})
    if not isinstance(baselines, dict):
        baselines = {}

    toll_match = compute_toll_trip_match(trips, costs)
    low_bal = _f(baselines.get("fastag_low_inr"))
    if low_bal is None:
        low_bal = 500.0
    dust_th = _f(settings.get("high_dust_alert")) or 100.0

    return {
        "toll_match": toll_match,
        "e20_breakeven": compute_e20_breakeven(sm.get("grade_comparison") or [], _f(sm.get("avg_km_per_day"))),
        "bunk_tags": bunk_tags,
        "wash_care": compute_wash_care(latest, costs, trips, snaps, dust_th, now=now),
        "seasonal_coach": compute_seasonal_coach(tyres, latest, sm.get("battery_forecast"), dust_th, now=now),
        "corridors": compute_highway_corridors(trips, toll_match["trip_tolls"]),
        "asc_audit": compute_asc_audit(costs, asc_meta),
        "fastag_wallet": compute_fastag_wallet(costs, trips, toll_match["trip_tolls"], fastag_anchor, low_bal),
        "pump_blackbox": compute_pump_blackbox(refuels, trips),
        "resale_dossier": compute_resale_dossier(refuels, costs, tyres, docs, bunk_tags),
        "arai_cab": compute_arai_cab_gauge(f.get("stats") or {}, sm.get("city_highway_split"), _f(sm.get("avg_km_per_day")), baselines),
        "streaks": compute_driving_streaks(trips, refuels, now=now),
        "baselines": {
            "arai_kml": _f(baselines.get("arai_kml")) or 18.3,
            "cab_rate_per_km": _f(baselines.get("cab_rate_per_km")) or 18.0,
            "fastag_low_inr": round(low_bal, 0),
        },
    }
