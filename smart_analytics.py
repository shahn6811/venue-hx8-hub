"""
Smart Intelligence, Forecasting, Data-Truth Audit & TeslaMate/Drivvo/Fuelly-style
analytics computed purely from real Venue HX8 Bluelink snapshots + real fuel log records.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import math
from typing import Any, Dict, List, Optional

from telemetry_store import same_parking_session
from time_utils import FMT, IST, parse_dt as _parse_dt


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    a = min(1.0, max(0.0, a))
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def match_geofence(lat: Optional[float], lon: Optional[float], geofences: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if lat is None or lon is None:
        return None
    best = None
    best_dist = float("inf")
    for g in geofences:
        if g.get("lat") is None or g.get("lon") is None:
            continue
        d = _haversine_m(lat, lon, g["lat"], g["lon"])
        rad = float(g.get("radius_m") or 200)
        if d <= rad and d < best_dist:
            best = {**g, "distance_m": round(d)}
            best_dist = d
    return best


def compute_driving_score(trip: Dict[str, Any], baseline_kml: Optional[float]) -> Optional[int]:
    """0-100 smoothness/efficiency score based purely on real trip metrics."""
    dist = trip.get("distance_km")
    if dist is not None and float(dist) < 1.0:
        return None
    score = 80
    has_signal = False
    max_spd = trip.get("max_speed_kmh")
    avg_spd = trip.get("avg_speed_kmh")
    kml = trip.get("trip_avg_kml")
    dust = trip.get("max_fine_dust")

    if max_spd is not None:
        has_signal = True
        if max_spd > 110:
            score -= 18
        elif max_spd > 90:
            score -= 8
        elif 40 <= max_spd <= 85:
            score += 6
    if avg_spd is not None and avg_spd > 0:
        has_signal = True
        if 25 <= avg_spd <= 60:
            score += 5
        elif avg_spd < 10:
            score -= 6  # heavy stop-and-go
    if kml is not None and kml > 0 and baseline_kml and baseline_kml > 0:
        has_signal = True
        ratio = kml / baseline_kml
        if ratio >= 1.15:
            score += 12
        elif ratio >= 1.0:
            score += 6
        elif ratio < 0.8:
            score -= 10
    if dust is not None and dust >= 100:
        score -= 4
    if not has_signal:
        return None
    return max(0, min(100, int(round(score))))


def compute_smart_insights(
    dash: Dict[str, Any],
    geofences: List[Dict[str, Any]],
    monthly_budget_inr: float = 0.0,
    reimburse_rate_per_km: float = 12.0,
) -> Dict[str, Any]:
    now = datetime.now(IST)
    latest = dash.get("latest")
    snaps = dash.get("snapshots") or []
    fuelio = dash.get("fuelio") or {}
    f_stats = fuelio.get("stats") or {}
    refuels = fuelio.get("refuels") or []
    trips = fuelio.get("trips") or []
    maint = (dash.get("analytics") or {}).get("maintenance") or []
    events = dash.get("events") or []
    vehicles = fuelio.get("vehicles") or []
    active_vid = dash.get("active_vehicle_id")
    primary_vid = (vehicles[0] or {}).get("id") if vehicles else 1
    is_bluelink_vehicle = active_vid is None or active_vid == primary_vid
    active_veh = next((v for v in vehicles if v.get("id") == active_vid), None) or (vehicles[0] if vehicles else None)
    tank_l = float(
        (active_veh or {}).get("tank_capacity_l")
        or (dash.get("settings") or {}).get("tank_capacity_l")
        or 45.0
    )
    real_avg_kml = f_stats.get("weighted_avg_kml")

    # 1. Average km/day usage velocity (from real fuel log + Bluelink odometer history)
    odo_points = []
    for r in refuels:
        dt = _parse_dt(r.get("event_time"))
        if dt and r.get("odometer_km"):
            odo_points.append((dt, float(r["odometer_km"])))
    if latest and is_bluelink_vehicle and latest.get("odometer_km"):
        dt = _parse_dt(latest.get("vehicle_time"))
        if dt:
            odo_points.append((dt, float(latest["odometer_km"])))
    odo_points.sort(key=lambda x: x[0])

    avg_km_per_day = None
    velocity_basis_days = None
    velocity_confidence = "none"
    if len(odo_points) >= 2:
        span_days = (odo_points[-1][0] - odo_points[0][0]).total_seconds() / 86400.0
        span_km = odo_points[-1][1] - odo_points[0][1]
        if span_days >= 3.0 and span_km > 0:
            avg_km_per_day = round(span_km / span_days, 1)
            velocity_basis_days = int(round(span_days))
            velocity_confidence = "high" if span_days >= 21.0 else ("medium" if span_days >= 7.0 else "low")

    # 2. Honest Real-World Range vs Hyundai MID Optimistic DTE (primary Bluelink vehicle only)
    dte_mid = latest.get("range_km") if (latest and is_bluelink_vehicle) else None
    fuel_pct = None
    if latest and is_bluelink_vehicle:
        fuel_pct = latest.get("fuel_pct_smoothed")
        if fuel_pct is None:
            fuel_pct = latest.get("fuel_pct")
    rem_l = round((fuel_pct / 100.0) * tank_l, 1) if fuel_pct is not None else None
    dte_real = round(rem_l * real_avg_kml) if (rem_l is not None and real_avg_kml) else None
    dte_delta = (dte_real - dte_mid) if (dte_real is not None and dte_mid is not None) else None

    reserve_l = round(0.15 * tank_l, 1)
    km_to_reserve = (
        round(max(0.0, (rem_l - reserve_l) * real_avg_kml))
        if (rem_l is not None and real_avg_kml)
        else None
    )
    # Date estimates require recent evidence, independent of the lifetime
    # velocity used by other reports.
    recent = [(dt, km) for dt, km in odo_points if now - timedelta(days=90) <= dt <= now]
    vehicle_dt = _parse_dt(latest.get("vehicle_time")) if latest else None
    veh_reading_recent = vehicle_dt and now - timedelta(days=1) <= vehicle_dt <= now
    recent_rate = None
    if len(recent) >= 3 and recent[-1][0] >= now - timedelta(days=7):
        days = (recent[-1][0] - recent[0][0]).total_seconds() / 86400
        if days >= 7 and all(b[1] >= a[1] for a, b in zip(recent, recent[1:])):
            recent_rate = (recent[-1][1] - recent[0][1]) / days
    days_to_refuel = (
        round(km_to_reserve / recent_rate, 1)
        if km_to_reserve is not None and recent_rate and recent_rate > 0 and veh_reading_recent
        else None
    )
    pred_refuel_date = (
        (now + timedelta(days=days_to_refuel)).strftime("%Y-%m-%d")
        if days_to_refuel is not None
        else None
    )

    # 3. Service Due Date Predictions
    service_forecasts = []
    for m in maint:
        rem = m.get("remaining_km")
        est_date = None
        est_days = None
        if rem is not None and avg_km_per_day and avg_km_per_day > 0:
            if rem <= 0:
                est_days = 0
                est_date = "Now"
            else:
                est_days = int(round(rem / avg_km_per_day))
                est_date = (now + timedelta(days=est_days)).strftime("%Y-%m-%d")
        service_forecasts.append({
            **m,
            "est_days_left": est_days,
            "est_due_date": est_date,
        })

    # 4. Fuel Grade Intelligence (Petrol 91 vs Petrol 95 vs 95 E20 — HUGE for India!)
    grade_buckets: Dict[str, Dict[str, Any]] = {}
    for r in refuels:
        g = r.get("fuel_type") or "Petrol"
        b = grade_buckets.setdefault(g, {
            "fuel_type": g, "fills": 0, "liters": 0.0, "spend": 0.0,
            "prices": [], "cycle_km": 0.0, "cycle_l": 0.0, "cycle_spend": 0.0, "eff_count": 0,
        })
        b["fills"] += 1
        b["liters"] += r.get("liters_actual") or 0.0
        b["spend"] += r.get("effective_cost_inr") or 0.0
        if r.get("price_per_l"):
            b["prices"].append(r["price_per_l"])
        if r.get("computed_kml") and r.get("cycle_distance_km") and r.get("cycle_liters"):
            b["cycle_km"] += r["cycle_distance_km"]
            b["cycle_l"] += r["cycle_liters"]
            b["cycle_spend"] += float(r.get("cycle_cost_inr") if r.get("cycle_cost_inr") is not None else (r.get("effective_cost_inr") or 0.0))
            b["eff_count"] += 1

    grade_comparison = []
    for g, b in grade_buckets.items():
        avg_price = round(sum(b["prices"]) / len(b["prices"]), 2) if b["prices"] else None
        avg_kml = round(b["cycle_km"] / b["cycle_l"], 2) if b["cycle_l"] > 0 else None
        cost_per_km = (
            round(b["cycle_spend"] / b["cycle_km"], 2)
            if (b["cycle_km"] > 0 and b["cycle_spend"] > 0)
            else (round(avg_price / avg_kml, 2) if (avg_price is not None and avg_kml and avg_kml > 0) else None)
        )
        grade_comparison.append({
            "fuel_type": g,
            "fills": b["fills"],
            "total_liters": round(b["liters"], 2),
            "total_spend": round(b["spend"], 2),
            "avg_price_l": avg_price,
            "avg_kml": avg_kml,
            "cost_per_km": cost_per_km,
            "cycles_measured": b["eff_count"],
        })
    grade_comparison.sort(key=lambda x: (x["cost_per_km"] if x["cost_per_km"] is not None else 999))
    measured_costs = [g["cost_per_km"] for g in grade_comparison if g["cost_per_km"] is not None and g["cycles_measured"] >= 2]
    min_measured = min(measured_costs) if measured_costs else None
    for g in grade_comparison:
        if g["cost_per_km"] is None or g["cycles_measured"] < 2:
            g["sample_status"] = "insufficient"
        elif min_measured is not None and abs(g["cost_per_km"] - min_measured) <= max(0.35, min_measured * 0.03):
            # Treat <= 3% or <= ₹0.35/km spread as noise tie rather than false winner
            tied_count = sum(1 for c in measured_costs if abs(c - min_measured) <= max(0.35, min_measured * 0.03))
            g["sample_status"] = "tie" if tied_count > 1 else "winner"
        else:
            g["sample_status"] = "higher"

    # 5. Station Ranking (lowest ₹/L + best mileage)
    station_ranking = sorted(
        [s for s in (fuelio.get("visited_stations") or []) if s.get("last_price_l")],
        key=lambda s: (s["last_price_l"], -(s.get("avg_kml") or 0)),
    )[:10]

    # 6. Efficiency Drift (context-aware: tag city vs mixed vs highway speed!)
    eff_refuels = sorted(
        [r for r in refuels if r.get("computed_kml")],
        key=lambda r: _parse_dt(r.get("event_time")) or datetime.min.replace(tzinfo=IST),
        reverse=True,
    )
    timed_trips_desc = sorted(
        [t for t in trips if t.get("status") != "recovered" and t.get("avg_speed_kmh")],
        key=lambda t: _parse_dt(t.get("start_time")) or datetime.min.replace(tzinfo=IST),
        reverse=True,
    )
    timed_spds = [float(t["avg_speed_kmh"]) for t in timed_trips_desc]
    recent_avg_spd = round(sum(timed_spds[:6]) / len(timed_spds[:6]), 1) if timed_spds else None
    spd_ctx = "city" if (recent_avg_spd is not None and recent_avg_spd < 25) else ("highway" if (recent_avg_spd is not None and recent_avg_spd >= 48) else "mixed")
    eff_drift = None
    if len(eff_refuels) >= 3 and real_avg_kml:
        top3 = eff_refuels[:3]
        top3_km = sum(float(r.get("cycle_distance_km") or 0.0) for r in top3)
        top3_l = sum(float(r.get("cycle_liters") or 0.0) for r in top3)
        recent3 = round(top3_km / top3_l, 2) if (top3_km > 0 and top3_l > 0) else round(sum(float(r["computed_kml"]) for r in top3) / 3.0, 2)
        prior = eff_refuels[3:]
        baseline_includes_recent = len(prior) == 0
        if prior:
            p_km = sum(float(r.get("cycle_distance_km") or 0.0) for r in prior)
            p_l = sum(float(r.get("cycle_liters") or 0.0) for r in prior)
            baseline_kml = round(p_km / p_l, 2) if (p_km > 0 and p_l > 0) else round(sum(float(r["computed_kml"]) for r in prior) / len(prior), 2)
        else:
            baseline_kml = real_avg_kml
        diff_pct = round(((recent3 - baseline_kml) / baseline_kml) * 100.0, 1) if baseline_kml > 0 else 0.0
        if diff_pct >= 3:
            drift_status = "improving"
        elif diff_pct <= -3:
            drift_status = "city_traffic_drag" if spd_ctx == "city" else "declining"
        else:
            drift_status = "steady"
        eff_drift = {
            "recent_3_avg_kml": recent3,
            "baseline_kml": baseline_kml,
            "baseline_includes_recent": baseline_includes_recent,
            "delta_pct": diff_pct,
            "status": drift_status,
            "avg_speed_kmh": recent_avg_spd,
            "speed_context": spd_ctx,
        }

    latest_odo = latest.get("odometer_km") if (latest and is_bluelink_vehicle) else None
    all_trip_km = float(f_stats.get("all_trips_dist_km") or 0.0)
    tracked_coverage_pct = round(min(100.0, (all_trip_km / latest_odo) * 100.0), 1) if (latest_odo and latest_odo > 0) else None

    # 7. Driving Pattern Heatmap (Hour of day 0..23 & Day of week Mon..Sun)
    by_hour = [{"hour": h, "trips": 0, "distance_km": 0.0} for h in range(24)]
    dow_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    by_dow = [{"day": d, "trips": 0, "distance_km": 0.0} for d in dow_names]
    scored_trips = []
    work_km = 0.0
    work_count = 0

    for t in trips:
        dt = _parse_dt(t.get("start_time"))
        dist = float(t.get("distance_km") or 0.0)
        if dt:
            by_hour[dt.hour]["trips"] += 1
            by_hour[dt.hour]["distance_km"] = round(by_hour[dt.hour]["distance_km"] + dist, 1)
            by_dow[dt.weekday()]["trips"] += 1
            by_dow[dt.weekday()]["distance_km"] = round(by_dow[dt.weekday()]["distance_km"] + dist, 1)
        sc = compute_driving_score(t, real_avg_kml)
        if sc is not None:
            scored_trips.append(sc)
        if (t.get("category_name") or "").lower() == "work":
            work_km += dist
            work_count += 1

    avg_drive_score = round(sum(scored_trips) / len(scored_trips)) if scored_trips else None

    # 8. Last Parked Location + Geofence Tag ("Find My Venue" — primary Bluelink vehicle only)
    curr_lat = latest.get("lat") if (latest and is_bluelink_vehicle) else None
    curr_lon = latest.get("lon") if (latest and is_bluelink_vehicle) else None
    matched_gf = match_geofence(curr_lat, curr_lon, geofences)
    loc_age_min = None
    if latest and is_bluelink_vehicle and latest.get("location_time"):
        ldt = _parse_dt(latest["location_time"])
        if ldt:
            loc_age_min = round(max(0.0, (now - ldt).total_seconds() / 60.0), 1)
    veh_age_min = None
    if latest and is_bluelink_vehicle and latest.get("vehicle_time"):
        vdt = _parse_dt(latest["vehicle_time"])
        if vdt:
            veh_age_min = round(max(0.0, (now - vdt).total_seconds() / 60.0), 1)

    is_currently_parked = bool(latest and is_bluelink_vehicle and latest.get("activity") in ("parked", "sleeping"))
    parked_since = None
    parked_duration_min = None
    if is_currently_parked:
        ordered_snaps = sorted(
            [s for s in snaps if _parse_dt(s.get("vehicle_time"))],
            key=lambda s: _parse_dt(s.get("vehicle_time")),
        )
        if ordered_snaps:
            first = len(ordered_snaps) - 1
            while first and same_parking_session(ordered_snaps[first - 1], ordered_snaps[first]):
                first -= 1
            parked_since = ordered_snaps[first]["vehicle_time"]
        if parked_since:
            pdt = _parse_dt(parked_since)
            if pdt:
                parked_duration_min = round(max(0.0, (now - pdt).total_seconds() / 60.0), 1)

    parking_info = None
    if curr_lat is not None and curr_lon is not None:
        parking_info = {
            "lat": curr_lat,
            "lon": curr_lon,
            "location_source": latest.get("location_source", "unknown"),
            "location_time": latest.get("location_time"),
            "location_age_min": loc_age_min,
            "geofence": matched_gf["name"] if matched_gf else None,
            "away_from_saved": bool(geofences) and matched_gf is None,
            "locked": latest.get("all_locked"),
            "doors_ok": latest.get("doors_ok"),
            "google_maps_url": f"https://www.google.com/maps?q={curr_lat},{curr_lon}",
            "is_parked": is_currently_parked,
            "parked_since": parked_since,
            "parked_duration_min": parked_duration_min,
        }

    # 9. Data Fetch Health & Battery Safety Audit (proves real vs estimated + 0 wakeups on cached!)
    cached_count = sum(1 for s in snaps if s.get("source") == "cached")
    force_count = sum(1 for s in snaps if s.get("source") == "force")
    wake_events_24h = 0
    cutoff_24h = now - timedelta(hours=24)
    for ev in events:
        if ev.get("event_type") == "force_refresh":
            edt = _parse_dt(ev.get("event_time"))
            if edt and edt >= cutoff_24h:
                wake_events_24h += 1

    audit = dash.get("poller") or {}
    wake_events_24h = audit.get("wake_attempts_24h", wake_events_24h)
    force_count = audit.get("wake_attempts_total", force_count)
    gps_lag_min = None
    if latest and is_bluelink_vehicle and latest.get("vehicle_time") and latest.get("location_time"):
        vt, lt = _parse_dt(latest["vehicle_time"]), _parse_dt(latest["location_time"])
        if vt and lt:
            gps_lag_min = round(max(0.0, (vt - lt).total_seconds() / 60.0), 1)

    # Check if there are mergeable micro-stop Bluelink trips (< 6 min gap)
    bl_trips = sorted(
        [t for t in trips if t.get("source") == "bluelink" and t.get("status") != "recovered" and t.get("start_time") and t.get("end_time")],
        key=lambda x: x["start_time"],
    )
    merge_suggestions = []
    curr_merge_gap = float((dash.get("settings") or {}).get("merge_stop_gap_min") or 0.0)
    for a, b in (zip(bl_trips, bl_trips[1:]) if curr_merge_gap < 6.0 else []):
        ta, tb = _parse_dt(a["end_time"]), _parse_dt(b["start_time"])
        if ta and tb:
            gap_m = (tb - ta).total_seconds() / 60.0
            if 0 <= gap_m <= 6.0:
                merge_suggestions.append({
                    "a_id": a["id"], "b_id": b["id"],
                    "gap_min": round(gap_m, 1),
                    "a_time": a["start_time"], "b_time": b["start_time"],
                    "combined_km": round((a["distance_km"] or 0) + (b["distance_km"] or 0), 1),
                })

    # 10. Monthly Budget & Projected Month-End Spend + Work Deduction
    # Only extrapolate recurring fuel spend linearly; count lump-sum other_cost once.
    this_ym = now.strftime("%Y-%m")
    this_mo_row = next((m for m in (fuelio.get("trends") or {}).get("monthly", []) if m["month"] == this_ym), None)
    fuel_this_mo = float(this_mo_row["fuel_spend"]) if this_mo_row else 0.0
    other_this_mo = float(this_mo_row["other_cost"]) if this_mo_row else 0.0
    spent_this_mo = round(fuel_this_mo + other_this_mo, 2)
    day_of_mo = max(1, now.day)
    days_in_mo = calendar.monthrange(now.year, now.month)[1]
    projected_fuel = (fuel_this_mo / day_of_mo) * days_in_mo if fuel_this_mo > 0 else 0.0
    early_month = day_of_mo < 5
    est_cpk = f_stats.get("est_cost_per_km")
    if early_month and avg_km_per_day and est_cpk:
        projected_mo_spend = round(spent_this_mo + max(0, days_in_mo - day_of_mo) * avg_km_per_day * float(est_cpk), 2)
    elif early_month and spent_this_mo > 0:
        projected_mo_spend = None
    else:
        projected_mo_spend = round(projected_fuel + other_this_mo, 2) if spent_this_mo > 0 else 0.0
    budget_pct = round((spent_this_mo / monthly_budget_inr) * 100.0, 1) if monthly_budget_inr > 0 else None

    # 11. 12V Battery Self-Discharge Forecast (parked segments >= 6h, 0 extra wakes)
    low_12v_thresh = int((dash.get("settings") or {}).get("low_12v_alert_pct") or 75)
    drain_rates: List[float] = []
    total_parked_hours = 0.0
    curr_batt = latest.get("battery_12v_pct") if (latest and is_bluelink_vehicle) else None
    if is_bluelink_vehicle:
        sorted_snaps = sorted(
            [s for s in snaps if _parse_dt(s.get("vehicle_time"))],
            key=lambda s: _parse_dt(s.get("vehicle_time")),
        )
        seg_start = None
        prev_s = None

        def _flush_seg(start_s, end_s):
            nonlocal total_parked_hours
            if start_s is None or end_s is None or end_s is start_s or start_s.get("battery_12v_pct") is None or end_s.get("battery_12v_pct") is None:
                return
            t0, t1 = _parse_dt(start_s.get("vehicle_time")), _parse_dt(end_s.get("vehicle_time"))
            hours = (t1 - t0).total_seconds() / 3600.0 if (t0 and t1) else 0.0
            drop = float(start_s["battery_12v_pct"]) - float(end_s["battery_12v_pct"])
            if hours >= 6.0 and 0.0 <= drop <= 35.0:
                drain_rates.append((drop / hours) * 24.0)
                total_parked_hours += hours

        for s in sorted_snaps:
            parked = s.get("sleep_mode") == 1 or s.get("activity") in ("parked", "sleeping")
            if parked:
                if seg_start is not None and prev_s is not None:
                    if not same_parking_session(prev_s, s):
                        _flush_seg(seg_start, prev_s)
                        seg_start = s
                        prev_s = s
                        continue
                if seg_start is None:
                    seg_start = s
                prev_s = s
            else:
                _flush_seg(seg_start, prev_s)
                seg_start = None
                prev_s = None
        _flush_seg(seg_start, prev_s)

    avg_drop_day = round(sum(drain_rates) / len(drain_rates), 2) if drain_rates else None
    batt_conf = "none" if not drain_rates else ("high" if (len(drain_rates) >= 3 and total_parked_hours >= 24.0) else ("medium" if (len(drain_rates) >= 2 or total_parked_hours >= 18.0) else "low"))
    days_to_warn = None
    if avg_drop_day is not None and avg_drop_day > 0.1 and curr_batt is not None:
        days_to_warn = round(max(0.0, (float(curr_batt) - low_12v_thresh) / avg_drop_day), 1)
    if not is_bluelink_vehicle:
        batt_health = "Primary Bluelink vehicle only"
    elif curr_batt is not None and curr_batt <= low_12v_thresh:
        batt_health = "Low charge"
    elif avg_drop_day is None:
        batt_health = "Need ≥6h parked span"
    elif avg_drop_day <= 1.2:
        batt_health = "Healthy"
    elif avg_drop_day <= 2.8 or batt_conf == "low":
        batt_health = "Elevated drain" if avg_drop_day <= 2.8 else "Elevated (low sample)"
    else:
        batt_health = "Check battery / dashcam"

    # 12. City vs Mixed vs Highway Auto-Tagging (from timed trips)
    mode_buckets = {
        "city": {"key": "city", "label": "City (<25 km/h)", "min_kmh": None, "max_kmh": 25, "trips": 0, "distance_km": 0.0, "eff_km": 0.0, "eff_l": 0.0},
        "mixed": {"key": "mixed", "label": "Mixed (25–48)", "min_kmh": 25, "max_kmh": 48, "trips": 0, "distance_km": 0.0, "eff_km": 0.0, "eff_l": 0.0},
        "highway": {"key": "highway", "label": "Highway (≥48)", "min_kmh": 48, "max_kmh": None, "trips": 0, "distance_km": 0.0, "eff_km": 0.0, "eff_l": 0.0},
    }
    mode_total_km = 0.0
    for t in trips:
        sp = t.get("avg_speed_kmh")
        dist = float(t.get("distance_km") or 0.0)
        if sp is None or sp <= 0 or dist <= 0:
            continue
        k = "city" if sp < 25 else ("highway" if sp >= 48 else "mixed")
        b = mode_buckets[k]
        b["trips"] += 1
        b["distance_km"] += dist
        mode_total_km += dist
        if t.get("trip_avg_kml") and float(t["trip_avg_kml"]) > 0:
            b["eff_km"] += dist
            b["eff_l"] += dist / float(t["trip_avg_kml"])
    modes_list = []
    for k in ("city", "mixed", "highway"):
        b = mode_buckets[k]
        modes_list.append({
            "key": k,
            "label": b["label"],
            "min_kmh": b["min_kmh"],
            "max_kmh": b["max_kmh"],
            "trips": b["trips"],
            "distance_km": round(b["distance_km"], 1),
            "pct": round((b["distance_km"] / mode_total_km) * 100.0, 1) if mode_total_km > 0 else 0.0,
            "avg_kml": round(b["eff_km"] / b["eff_l"], 2) if b["eff_l"] > 0 else None,
        })

    return {
        "is_bluelink_vehicle": is_bluelink_vehicle,
        "avg_km_per_day": avg_km_per_day,
        "velocity_basis_days": velocity_basis_days,
        "velocity_confidence": velocity_confidence,
        "tracked_coverage_pct": tracked_coverage_pct,
        "battery_forecast": {
            "current_pct": curr_batt,
            "warning_threshold_pct": low_12v_thresh,
            "drop_pct_per_day": avg_drop_day,
            "days_to_warning": days_to_warn,
            "segments_analyzed": len(drain_rates),
            "total_parked_hours": round(total_parked_hours, 1),
            "confidence": batt_conf,
            "health_status": batt_health,
        },
        "city_highway_split": {
            "total_classified_km": round(mode_total_km, 1),
            "modes": modes_list,
        },
        "range_comparison": {
            "mid_dte_km": dte_mid,
            "real_world_dte_km": dte_real,
            "delta_km": dte_delta,
            "remaining_liters_est": rem_l,
            "km_to_reserve": km_to_reserve,
            "days_to_refuel": days_to_refuel,
            "predicted_refuel_date": pred_refuel_date,
        },
        "service_forecasts": service_forecasts,
        "grade_comparison": grade_comparison,
        "station_ranking": station_ranking,
        "efficiency_drift": eff_drift,
        "driving_score_avg": avg_drive_score,
        "driving_score_trips": len(scored_trips),
        "heatmap": {
            "by_hour": by_hour,
            "by_day": by_dow,
            "peak_hour": max(by_hour, key=lambda x: x["trips"])["hour"] if any(x["trips"] > 0 for x in by_hour) else None,
            "peak_day": max(by_dow, key=lambda x: x["trips"])["day"] if any(x["trips"] > 0 for x in by_dow) else None,
        },
        "parking": parking_info,
        "budget": {
            "month": this_ym,
            "spent_inr": spent_this_mo,
            "projected_inr": projected_mo_spend,
            "budget_inr": monthly_budget_inr,
            "used_pct": budget_pct,
            "early_month": early_month,
        },
        "work_deduction": {
            "work_trips": work_count,
            "work_km": round(work_km, 2),
            "rate_per_km": reimburse_rate_per_km,
            "deduction_inr": round(work_km * reimburse_rate_per_km, 2),
        },
        "merge_suggestions": merge_suggestions,
        "fetch_audit": {
            "cached_polls": cached_count,
            "modem_wake_calls_total": force_count,
            "modem_wake_calls_24h": wake_events_24h,
            "battery_drain_risk": (
                "Safe · 0 wakes (24h)"
                if wake_events_24h == 0
                else (
                    f"Normal · {wake_events_24h} {'wake' if wake_events_24h == 1 else 'wakes'} (24h)"
                    if wake_events_24h <= 2
                    else f"Watch · {wake_events_24h} wakes (24h)"
                )
            ),
            "vehicle_data_age_min": veh_age_min,
            "location_age_min": loc_age_min,
            "gps_lag_vs_vehicle_min": gps_lag_min,
            "truth_matrix": [
                {"metric": "Odometer, Fuel %, DTE, MID Avg, 12V %, Doors, Windows, HVAC, Fine Dust, Wheel Speed", "source": "LIVE", "detail": "Real Hyundai Bluelink India CCU telemetry (cached cloud push; no car wake-up)."},
                {"metric": "GPS Coordinates & Speed", "source": "LIVE (LAGGED)", "detail": "Real GPS, but Hyundai CCU often only refreshes location on park/key-off (may lag while driving)."},
                {"metric": f"{int(f_stats.get('fill_count') or len(refuels))} Fill-Ups, {sum(1 for t in trips if t.get('source') != 'bluelink')} Imported/Manual Trips, Prices & Notes", "source": "REAL IMPORT", "detail": "Stored verbatim from your imported CSV backup and manual entries."},
                {"metric": "Remaining Liters, Real-World DTE, Trip Cost ₹", "source": "EST", "detail": f"Derived from smoothed Tank % × {tank_l:g} L and weighted tank avg {f'{real_avg_kml:.2f} km/L' if real_avg_kml else 'pending 2 full fills'}."},
                {"metric": "Weather & Nearby / On-Route Pumps", "source": "EXT", "detail": "Free Open-Meteo & OpenStreetMap Overpass APIs (no API key)."},
                {"metric": "Exact Tire PSI, RPM, Coolant Temp, 12V Voltage", "source": "N/A", "detail": "Not exposed by Venue HX8 CCU (Tire Pressure reports 255 placeholder; needs OBD-II)."},
                {"metric": "Hyundai /tripinfo History", "source": "N/A", "detail": "Empty from Hyundai India servers; tracker captures drives via scheduled cloud polling (or Phone Live GPS)."},
            ],
        },
    }
