"""
Print-ready HTML/PDF Report Center for Venue HX8 Hub ($0, zero external PDF libs,
works natively with browser Print -> Save PDF on desktop, iOS & Android).

Reports included:
- sellers: Full resale history (plate optional/masked by default)
- custom: Date-range & section-selectable report
- tco: Cost of Ownership + optional Purchase Price / Resale Value depreciation
- trips: Column-selectable Trip Log Report (reimbursement / tax ready)
- annual: Month-by-month Annual Summary
- efficiency: Fuel Efficiency trends, best/worst fills & inline SVG chart
- maintenance: Chronological service/tyre log with totals & upcoming reminders
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import html
from typing import Any, Dict, List, Optional

from time_utils import IST

REPORT_CATALOG = [
    {"id": "sellers", "title": "Seller's Report", "desc": "Full vehicle history ideal for selling your car (plate hidden by default).", "format": "PDF"},
    {"id": "custom", "title": "Custom Report", "desc": "Pick date range and sections (refuels, costs, trips, tyres, reminders).", "format": "PDF"},
    {"id": "tco", "title": "Cost of Ownership", "desc": "Total fuel + costs, optional depreciation & true ₹/km efficiency.", "format": "PDF"},
    {"id": "trips_csv", "title": "Trip Log (CSV)", "desc": "All recorded trips as a spreadsheet (.csv).", "format": "CSV"},
    {"id": "trips", "title": "Trip Log Report", "desc": "Pick columns for print-ready reimbursement or tax logs.", "format": "PDF"},
    {"id": "annual", "title": "Annual Summary", "desc": "Year at a glance with month-by-month breakdown table.", "format": "PDF"},
    {"id": "efficiency", "title": "Fuel Efficiency", "desc": "Consumption trend chart with best & worst fill-ups.", "format": "PDF"},
    {"id": "maintenance", "title": "Maintenance History", "desc": "Chronological service & tyre log with totals and due items.", "format": "PDF"},
]


def _in_range(ts: Any, start: str, end: str) -> bool:
    d = str(ts or "")[:10]
    if not d:
        return not start and not end
    if start and d < start:
        return False
    if end and d > end:
        return False
    return True


def _inr(val: Any) -> str:
    try:
        return f"₹{float(val or 0):,.2f}"
    except (ValueError, TypeError):
        return "₹0.00"


def _page_shell(title: str, subtitle: str, body_html: str, veh_label: str) -> str:
    e = html.escape
    gen = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{e(title)} — {e(veh_label)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; color: #0f172a; max-width: 900px; margin: 24px auto; padding: 0 20px 40px; line-height: 1.45; }}
  .hdr {{ display:flex; justify-content:space-between; align-items:flex-end; border-bottom:2px solid #0f172a; padding-bottom:12px; margin-bottom:18px; gap:12px; flex-wrap:wrap; }}
  .eyebrow {{ font-size:10.5px; text-transform:uppercase; letter-spacing:.09em; color:#4f46e5; font-weight:700; }}
  h1 {{ margin:2px 0 0; font-size:22px; }}
  h2 {{ font-size:12.5px; text-transform:uppercase; letter-spacing:.06em; color:#334155; margin:20px 0 8px; border-bottom:1px solid #e2e8f0; padding-bottom:4px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(150px, 1fr)); gap:10px; margin-bottom:14px; }}
  .box {{ border:1px solid #cbd5e1; border-radius:8px; padding:10px 12px; }}
  .lbl {{ font-size:10px; text-transform:uppercase; letter-spacing:.06em; color:#64748b; font-weight:700; }}
  .val {{ font-size:17px; font-weight:800; margin-top:2px; font-variant-numeric:tabular-nums; }}
  table {{ width:100%; border-collapse:collapse; font-size:12px; font-variant-numeric:tabular-nums; }}
  th, td {{ border-bottom:1px solid #e2e8f0; padding:6px 8px; text-align:left; vertical-align:top; }}
  th {{ color:#475569; font-weight:700; font-size:10.5px; text-transform:uppercase; background:#f8fafc; }}
  .num {{ text-align:right; }}
  .pill {{ display:inline-block; padding:2px 7px; border-radius:999px; font-size:10px; font-weight:700; background:#eef2ff; color:#4338ca; }}
  .ok {{ background:#ecfdf5; color:#047857; }}
  .warn {{ background:#fffbeb; color:#b45309; }}
  .btn {{ background:#4f46e5; color:#fff; border:0; border-radius:7px; padding:8px 14px; font-weight:700; cursor:pointer; font-size:12px; }}
  .foot {{ font-size:10.5px; color:#94a3b8; margin-top:26px; border-top:1px solid #e2e8f0; padding-top:8px; }}
  @media print {{ .no-print {{ display:none; }} body {{ margin:0; max-width:none; padding:12px; }} }}
</style>
</head>
<body>
  <div class="hdr">
    <div>
      <div class="eyebrow">Venue HX8 Hub · Report Center</div>
      <h1>{e(title)}</h1>
      <div style="font-size:12px;color:#64748b">{e(veh_label)} · {e(subtitle)} · Generated {e(gen)}</div>
    </div>
    <button class="btn no-print" onclick="window.print()">Print / Save PDF</button>
  </div>
  {body_html}
  <div class="foot">Source: Venue HX8 Hub (verified fuel log records + cloud-cached Hyundai Bluelink telemetry). Zero estimated numbers are disguised as sensor values.</div>
</body>
</html>"""


def _svg_eff_chart(refuels: List[Dict[str, Any]]) -> str:
    pts = [r for r in reversed(refuels) if r.get("computed_kml")]
    if len(pts) < 2:
        return "<p style='color:#64748b;font-size:12px'>Need at least 2 measured full-tank cycles to plot efficiency trend.</p>"
    w, h, pad = 760, 170, 28
    vals = [float(p["computed_kml"]) for p in pts]
    min_v, max_v = min(vals), max(vals)
    span = max(max_v - min_v, 0.5)
    coords = []
    for i, v in enumerate(vals):
        x = pad + (i / (len(vals) - 1)) * (w - pad * 2)
        y = pad + (1 - (v - min_v) / span) * (h - pad * 2)
        coords.append((x, y, v, str(pts[i].get("event_time", ""))[:10]))
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y, _, _ in coords)
    label_step = max(1, (len(coords) + 15) // 16)
    dots = "".join(
        f"<circle cx='{x:.1f}' cy='{y:.1f}' r='3.5' fill='#4f46e5' />"
        + (
            f"<text x='{x:.1f}' y='{y - 8:.1f}' text-anchor='middle' font-size='9' fill='#334155'>{v:.1f}</text>"
            if (i % label_step == 0 or i == len(coords) - 1) else ""
        )
        for i, (x, y, v, _) in enumerate(coords)
    )
    return (
        f"<svg viewBox='0 0 {w} {h}' style='width:100%;max-height:190px;border:1px solid #e2e8f0;border-radius:8px;background:#fafbff'>"
        f"<polyline fill='none' stroke='#4f46e5' stroke-width='2.2' points='{poly}' />{dots}</svg>"
    )


def render_report_html(
    kind: str,
    dash: Dict[str, Any],
    *,
    start: str = "",
    end: str = "",
    sections: Optional[List[str]] = None,
    columns: Optional[List[str]] = None,
    ownership_val: Optional[Dict[str, Any]] = None,
    include_plate: bool = False,
    year: str = "",
    vehicle_id: Optional[int] = None,
) -> str:
    e = html.escape
    f = dash.get("fuelio") or {}
    st = f.get("stats") or {}
    is_bluelink = (dash.get("smart") or {}).get("is_bluelink_vehicle") is not False
    latest = (dash.get("latest") or {}) if is_bluelink else {}
    vehicles = f.get("vehicles") or [{}]
    target_vid = vehicle_id if vehicle_id is not None else dash.get("active_vehicle_id")
    veh = next((v for v in vehicles if v.get("id") == target_vid), None) or vehicles[0]
    veh_label = f"{veh.get('make', 'Hyundai')} {veh.get('name', 'Venue HX8')}".strip()
    if include_plate and veh.get("plate"):
        veh_label += f" ({veh['plate']})"

    refuels = [r for r in (f.get("refuels") or []) if _in_range(r.get("event_time"), start, end)]
    costs = [c for c in (f.get("costs") or []) if _in_range(c.get("event_time"), start, end)]
    trips = [t for t in (f.get("trips") or []) if _in_range(t.get("start_time"), start, end)]
    tyres = [t for t in (dash.get("tyre_logs") or []) if _in_range(t.get("event_time"), start, end)]
    reminders = f.get("reminders") or []
    docs = dash.get("documents") or []
    range_sub = f"{start or 'Start'} → {end or 'Present'}"

    def _refuel_table(rows: List[Dict[str, Any]]) -> str:
        r_trs = []
        for r in rows:
            kml_s = f"{float(r['computed_kml']):.2f}" if r.get("computed_kml") else "—"
            r_trs.append(
                f"<tr><td>{e(str(r.get('event_time',''))[:10])}</td>"
                f"<td class='num'>{float(r.get('odometer_km') or 0):,.1f}</td>"
                f"<td class='num'>{float(r.get('liters_actual') or 0):.2f} L</td>"
                f"<td class='num'>{_inr(r.get('effective_cost_inr') or r.get('cost_inr'))}</td>"
                f"<td>{e(str(r.get('fuel_type') or ''))}</td>"
                f"<td class='num'>{kml_s}</td>"
                f"<td>{e(str(r.get('station') or ''))}</td></tr>"
            )
        trs = "".join(r_trs) or "<tr><td colspan='7'>No fill-ups in selected range.</td></tr>"
        return f"<table><thead><tr><th>Date</th><th class='num'>Odo km</th><th class='num'>Volume</th><th class='num'>Cost</th><th>Grade</th><th class='num'>km/L</th><th>Station</th></tr></thead><tbody>{trs}</tbody></table>"

    def _cost_table(rows: List[Dict[str, Any]]) -> str:
        c_trs = []
        for c in rows:
            odo_s = f"{float(c['odometer_km']):,.0f}" if c.get("odometer_km") else "—"
            c_trs.append(
                f"<tr><td>{e(str(c.get('event_time',''))[:10])}</td>"
                f"<td>{e(str(c.get('title') or ''))}</td>"
                f"<td>{e(str(c.get('category_name') or c.get('category') or 'Expense'))}</td>"
                f"<td class='num'>{odo_s}</td>"
                f"<td class='num'>{'+' if c.get('is_income') else ''}{_inr(c.get('amount'))}</td></tr>"
            )
        trs = "".join(c_trs) or "<tr><td colspan='5'>No cost entries in selected range.</td></tr>"
        return f"<table><thead><tr><th>Date</th><th>Title</th><th>Category</th><th class='num'>Odo</th><th class='num'>Amount</th></tr></thead><tbody>{trs}</tbody></table>"

    def _tyre_table(rows: List[Dict[str, Any]]) -> str:
        trs = []
        for t in rows:
            vals = [t.get("fl_psi"), t.get("fr_psi"), t.get("rl_psi"), t.get("rr_psi")]
            psi = "/".join(str(v) if v is not None else "—" for v in vals) + " PSI"
            if t.get("spare_psi") is not None:
                psi += f" (Spare {t['spare_psi']})"
            trs.append(f"<tr><td>{e(str(t.get('event_time',''))[:10])}</td><td>{e(str(t.get('event_type','')))}</td><td class='num'>{e(str(t.get('odometer_km') if t.get('odometer_km') is not None else '—'))}</td><td>{e(psi)}</td><td>{e(str(t.get('notes') or ''))}</td></tr>")
        body = "".join(trs) or "<tr><td colspan='5'>No tyre logs recorded.</td></tr>"
        return f"<table><thead><tr><th>Date</th><th>Event</th><th class='num'>Odo</th><th>Pressures</th><th>Notes</th></tr></thead><tbody>{body}</tbody></table>"

    if kind == "sellers":
        doc_rows = "".join(
            f"<tr><td>{e(str(d.get('doc_type','')).upper())}</td><td>{e(str(d.get('title','')))}</td><td>{e(str(d.get('expiry_date') or '—'))}</td><td><span class='pill {'ok' if d.get('status') in ('valid', 'ok') else 'warn'}'>{e(str(d.get('status') or 'saved').upper())}</span></td></tr>"
            for d in docs
        ) or "<tr><td colspan='4'>No documents attached yet.</td></tr>"
        dossier = (dash.get("india") or {}).get("resale_dossier") if (dash.get("feature_flags") or {}).get("resale_dossier") else None
        dossier_html = ""
        if isinstance(dossier, dict):
            odo_pill = "<span class='pill ok'>VERIFIED MONOTONIC</span>" if dossier.get("odo_monotonic") else "<span class='pill warn'>CHECK JUMP</span>"
            tyre_avg = f"{int(dossier['avg_days_between_tyre_checks'])}d avg gap" if dossier.get("avg_days_between_tyre_checks") is not None else "—"
            dossier_html = f"""
        <h2>Verified Ownership Continuity &amp; Buyer Dossier</h2>
        <div class="grid">
          <div class="box"><div class="lbl">Odometer Integrity</div><div class="val" style="font-size:13px">{odo_pill}</div><div style="font-size:11px;color:#64748b;margin-top:4px">{dossier.get('odo_points_checked', 0)} readings · max jump {dossier.get('max_odo_jump_km', 0)} km</div></div>
          <div class="box"><div class="lbl">Tyre Care Cadence</div><div class="val">{dossier.get('tyre_check_count', 0)} checks</div><div style="font-size:11px;color:#64748b;margin-top:2px">{e(tyre_avg)}</div></div>
          <div class="box"><div class="lbl">Compliance Status</div><div class="val">{dossier.get('doc_valid_count', 0)} valid</div><div style="font-size:11px;color:#64748b;margin-top:2px">{dossier.get('doc_expiring_count', 0)} soon · {dossier.get('doc_expired_count', 0)} expired</div></div>
          <div class="box"><div class="lbl">ASC Visits Logged</div><div class="val">{dossier.get('service_count', 0)}</div><div style="font-size:11px;color:#64748b;margin-top:2px">{dossier.get('trusted_bunks_count', 0)} trusted/COCO pumps</div></div>
        </div>"""
        body = f"""
        <div class="grid">
          <div class="box"><div class="lbl">Current Odometer</div><div class="val">{float(latest.get('odometer_km') or 0):,.1f} km</div></div>
          <div class="box"><div class="lbl">Verified Fill-Ups</div><div class="val">{st.get('fill_count', len(refuels))}</div></div>
          <div class="box"><div class="lbl">True Avg Economy</div><div class="val">{st.get('weighted_avg_kml') or '—'} km/L</div></div>
          <div class="box"><div class="lbl">12V Battery</div><div class="val">{f"{latest['battery_12v_pct']}%" if latest.get('battery_12v_pct') is not None else '—'}</div></div>
        </div>
        <p style="font-size:12.5px;color:#334155">Verified ownership history compiled directly from timestamped fuel receipts, odometer logs, maintenance records, and Hyundai Bluelink telemetry. License plate {'included' if include_plate else 'omitted for privacy'}.</p>
        {dossier_html}
        <h2>Glovebox &amp; Compliance Documents</h2>
        <table><thead><tr><th>Type</th><th>Document</th><th>Expiry</th><th>Status</th></tr></thead><tbody>{doc_rows}</tbody></table>
        <h2>Service &amp; Maintenance Records</h2>{_cost_table([c for c in costs if not c.get('is_income')])}
        <h2>Tyre Checks &amp; Rotations</h2>{_tyre_table(tyres)}
        <h2>Verified Fill-Up History{f" (Latest 40 of {len(refuels)})" if len(refuels) > 40 else ""}</h2>{_refuel_table(refuels[:40])}"""
        return _page_shell("Seller's Vehicle History Report", range_sub, body, veh_label)

    if kind == "tco":
        ov = ownership_val or {}
        purchase = float(ov.get("purchase_price_inr") or 0)
        resale = float(ov.get("current_value_inr") or 0)
        depr = max(0.0, purchase - resale) if (purchase > 0 and resale > 0) else 0.0
        is_filtered = bool(start or end)
        if is_filtered:
            fuel_s = round(sum(float(r.get("effective_cost_inr") or r.get("cost_inr") or 0) for r in refuels), 2)
            other_s = round(sum(float(c.get("amount") or 0) for c in costs if not c.get("is_income")), 2)
            inc_s = round(sum(float(c.get("amount") or 0) for c in costs if c.get("is_income")), 2)
            odos = [float(x["odometer_km"]) for x in (*refuels, *costs, *trips) if x.get("odometer_km") not in (None, "") and float(x["odometer_km"]) > 0]
            odo_span = max(0.0, max(odos) - min(odos)) if len(odos) >= 2 else sum(float(t.get("distance_km") or 0) for t in trips)
        else:
            fuel_s = float(st.get("total_fuel_spend") or 0)
            other_s = float(st.get("total_other_expense") or 0)
            inc_s = float(st.get("total_income") or 0)
            odo_span = float(st.get("odo_span_km") or 0)
        running_net = fuel_s + other_s - inc_s
        all_in_depr = running_net + depr
        cpk_run = f"{running_net / odo_span:.2f}" if odo_span > 0 else "—"
        cpk_depr = f"{all_in_depr / odo_span:.2f}" if odo_span > 0 else "—"
        scope_note = "Filtered period" if is_filtered else "All-time totals"
        cat_totals: Dict[str, float] = defaultdict(float)
        for c in costs:
            if not c.get("is_income"):
                cat_totals[str(c.get("category_name") or c.get("category") or "Other")] += float(c.get("amount") or 0)
        cat_rows = "".join(
            f"<tr><td>{e(k)}</td><td class='num'>{_inr(v)}</td></tr>"
            for k, v in sorted(cat_totals.items(), key=lambda kv: -kv[1])
        ) or "<tr><td colspan='2'>No non-fuel expenses logged.</td></tr>"
        depr_note = (
            f"Purchase {_inr(purchase)} − Est. Current Value {_inr(resale)} = <strong>{_inr(depr)}</strong> depreciation."
            if (purchase > 0 and resale > 0)
            else "Enter Purchase Price & Est. Current Value in Report Center to include depreciation (never guessed)."
        )
        body = f"""
        <div class="grid">
          <div class="box"><div class="lbl">Fuel Spend</div><div class="val">{_inr(fuel_s)}</div></div>
          <div class="box"><div class="lbl">Other Costs</div><div class="val">{_inr(other_s)}</div></div>
          <div class="box"><div class="lbl">Running ₹/km</div><div class="val">₹{cpk_run}/km</div></div>
          <div class="box"><div class="lbl">With Depreciation</div><div class="val">₹{cpk_depr}/km</div></div>
        </div>
        <div class="box" style="margin-bottom:14px"><div class="lbl">Depreciation Summary ({e(scope_note)})</div><div style="font-size:13px;margin-top:4px">{depr_note}</div><div style="font-size:11.5px;color:#64748b;margin-top:3px">Net Total (incl. depreciation minus {_inr(inc_s)} income): <strong>{_inr(all_in_depr)}</strong> over {odo_span:,.0f} km tracked</div></div>
        <h2>Expense Breakdown by Category</h2>
        <table><thead><tr><th>Category</th><th class='num'>Total</th></tr></thead><tbody><tr><td>Fuel</td><td class='num'>{_inr(fuel_s)}</td></tr>{cat_rows}</tbody></table>
        <h2>Cost Entries</h2>{_cost_table(costs)}"""
        return _page_shell("Cost of Ownership & Depreciation", range_sub, body, veh_label)

    if kind == "trips":
        valid_cols = {"date", "title", "distance", "duration", "speed", "cost", "category"}
        req_cols = [c for c in (columns or []) if c in valid_cols]
        col_set = set(req_cols or ["date", "title", "distance", "duration", "speed", "cost", "category"])
        headers = []
        if "date" in col_set: headers.append("<th>Date</th>")
        if "title" in col_set: headers.append("<th>Trip / Route</th>")
        if "category" in col_set: headers.append("<th>Category</th>")
        if "distance" in col_set: headers.append("<th class='num'>Dist km</th>")
        if "duration" in col_set: headers.append("<th class='num'>Duration</th>")
        if "speed" in col_set: headers.append("<th class='num'>Avg km/h</th>")
        if "cost" in col_set: headers.append("<th class='num'>Est. Cost</th>")
        rows_html = []
        tot_km = 0.0
        tot_cost = 0.0
        for t in trips:
            tot_km += float(t.get("distance_km") or 0)
            tot_cost += float(t.get("cost_inr") or t.get("trip_cost") or 0)
            cells = []
            if "date" in col_set: cells.append(f"<td>{e(str(t.get('start_time',''))[:16])}</td>")
            if "title" in col_set:
                lbl = t.get("title") or (f"{t.get('start_name')} → {t.get('end_name')}" if t.get("start_name") and t.get("end_name") else t.get("source"))
                cells.append(f"<td>{e(str(lbl or 'Trip'))}</td>")
            if "category" in col_set: cells.append(f"<td>{e(str(t.get('category_name') or t.get('category') or '—'))}</td>")
            if "distance" in col_set: cells.append(f"<td class='num'>{float(t.get('distance_km') or 0):.1f}</td>")
            if "duration" in col_set:
                dur_s = f"{round(float(t['duration_min']))} min" if t.get("duration_min") else "—"
                cells.append(f"<td class='num'>{dur_s}</td>")
            if "speed" in col_set:
                spd_s = f"{float(t['avg_speed_kmh']):.1f}" if t.get("avg_speed_kmh") else "—"
                cells.append(f"<td class='num'>{spd_s}</td>")
            if "cost" in col_set: cells.append(f"<td class='num'>{_inr(t.get('cost_inr') or t.get('trip_cost'))}</td>")
            rows_html.append("<tr>" + "".join(cells) + "</tr>")
        t_body = "".join(rows_html) or f"<tr><td colspan='{max(1, len(headers))}'>No trips in selected range.</td></tr>"
        body = f"""
        <div class="grid">
          <div class="box"><div class="lbl">Trips</div><div class="val">{len(trips)}</div></div>
          <div class="box"><div class="lbl">Total Distance</div><div class="val">{tot_km:,.1f} km</div></div>
          <div class="box"><div class="lbl">Total Est. Cost</div><div class="val">{_inr(tot_cost)}</div></div>
        </div>
        <h2>Detailed Trip Log</h2>
        <table><thead><tr>{''.join(headers)}</tr></thead><tbody>{t_body}</tbody></table>"""
        return _page_shell("Trip Log Report (Tax & Reimbursement)", range_sub, body, veh_label)

    if kind == "annual":
        target_yr = (year or str((f.get("year_in_review") or {}).get("year") or datetime.now(IST).year))[:4]
        monthly = [m for m in ((f.get("trends") or {}).get("monthly") or []) if str(m.get("month", "")).startswith(target_yr)]
        tot_f = sum(float(m.get("fuel_spend") or 0) for m in monthly)
        tot_l = sum(float(m.get("fuel_liters") or 0) for m in monthly)
        tot_o = sum(float(m.get("other_cost") or 0) for m in monthly)
        tot_t = sum(int(m.get("trip_count") or 0) for m in monthly)
        tot_d = sum(float(m.get("trip_dist_km") or 0) for m in monthly)
        trs = "".join(
            f"<tr><td>{e(m['month'])}</td><td class='num'>{float(m.get('fuel_liters') or 0):.1f} L</td>"
            f"<td class='num'>{_inr(m.get('fuel_spend'))}</td><td class='num'>{_inr(m.get('other_cost'))}</td>"
            f"<td class='num'>{int(m.get('trip_count') or 0)}</td><td class='num'>{float(m.get('trip_dist_km') or 0):,.1f} km</td></tr>"
            for m in monthly
        ) or f"<tr><td colspan='6'>No monthly data for {e(target_yr)}.</td></tr>"
        body = f"""
        <div class="grid">
          <div class="box"><div class="lbl">Fuel Volume</div><div class="val">{tot_l:,.1f} L</div></div>
          <div class="box"><div class="lbl">Fuel Spend</div><div class="val">{_inr(tot_f)}</div></div>
          <div class="box"><div class="lbl">Other Costs</div><div class="val">{_inr(tot_o)}</div></div>
          <div class="box"><div class="lbl">Trip Distance</div><div class="val">{tot_d:,.1f} km ({tot_t})</div></div>
        </div>
        <h2>Month-by-Month Breakdown ({e(target_yr)})</h2>
        <table><thead><tr><th>Month</th><th class='num'>Fuel L</th><th class='num'>Fuel ₹</th><th class='num'>Other ₹</th><th class='num'>Trips</th><th class='num'>Distance</th></tr></thead><tbody>{trs}</tbody></table>"""
        return _page_shell(f"Annual Summary — {target_yr}", f"Calendar Year {target_yr}", body, veh_label)

    if kind == "efficiency":
        ranked = sorted([r for r in refuels if r.get("computed_kml")], key=lambda x: float(x["computed_kml"]), reverse=True)
        best = ranked[0] if ranked else None
        worst = ranked[-1] if ranked else None
        best_s = f"{best['computed_kml']:.2f} km/L" if best else "—"
        worst_s = f"{worst['computed_kml']:.2f} km/L" if worst else "—"
        cpk_s = f"₹{st['fuel_cost_per_km']:.2f}/km" if st.get("fuel_cost_per_km") else "—"
        body = f"""
        <div class="grid">
          <div class="box"><div class="lbl">Weighted Avg</div><div class="val">{st.get('weighted_avg_kml') or '—'} km/L</div></div>
          <div class="box"><div class="lbl">Best Fill</div><div class="val">{best_s}</div></div>
          <div class="box"><div class="lbl">Worst Fill</div><div class="val">{worst_s}</div></div>
          <div class="box"><div class="lbl">Fuel Cost/km</div><div class="val">{cpk_s}</div></div>
        </div>
        <h2>Consumption Trend (Full-to-Full Cycles)</h2>
        {_svg_eff_chart(refuels)}
        <h2>All Fill-Ups &amp; Computed Economy</h2>
        {_refuel_table(refuels)}"""
        return _page_shell("Fuel Efficiency Report", range_sub, body, veh_label)

    if kind == "maintenance":
        exp = [c for c in costs if not c.get("is_income")]
        total_maint = sum(float(c.get("amount") or 0) for c in exp)
        rem_rows = "".join(
            f"<tr><td>{e(str(r.get('title','')))}</td><td>{e(str(r.get('category','')))}</td>"
            f"<td>{e(str(r.get('due_date') or r.get('due_odo_km') or '—'))}</td>"
            f"<td><span class='pill {'warn' if r.get('status') in ('overdue','due_soon') else 'ok'}'>{e(str(r.get('status') or 'ok').upper())}</span></td></tr>"
            for r in reminders if not r.get("completed")
        ) or "<tr><td colspan='4'>No active reminders.</td></tr>"
        body = f"""
        <div class="grid">
          <div class="box"><div class="lbl">Service / Cost Records</div><div class="val">{len(exp)}</div></div>
          <div class="box"><div class="lbl">Total Logged Spend</div><div class="val">{_inr(total_maint)}</div></div>
          <div class="box"><div class="lbl">Tyre Logs</div><div class="val">{len(tyres)}</div></div>
          <div class="box"><div class="lbl">Current Odometer</div><div class="val">{float(latest.get('odometer_km') or 0):,.1f} km</div></div>
        </div>
        <h2>Chronological Service &amp; Expense Log</h2>{_cost_table(exp)}
        <h2>Tyre Service &amp; PSI History</h2>{_tyre_table(tyres)}
        <h2>Upcoming Reminders</h2>
        <table><thead><tr><th>Item</th><th>Category</th><th>Due</th><th>Status</th></tr></thead><tbody>{rem_rows}</tbody></table>"""
        return _page_shell("Maintenance History Report", range_sub, body, veh_label)

    # Custom Report
    sec_set = set(sections or ["refuels", "costs", "trips", "tyres", "reminders"])
    parts = []
    if "refuels" in sec_set:
        parts.append(f"<h2>Fill-Ups ({len(refuels)})</h2>{_refuel_table(refuels)}")
    if "costs" in sec_set:
        parts.append(f"<h2>Costs &amp; Income ({len(costs)})</h2>{_cost_table(costs)}")
    if "trips" in sec_set:
        trs = "".join(
            f"<tr><td>{e(str(t.get('start_time',''))[:16])}</td><td>{e(str(t.get('title') or t.get('source')))}</td><td class='num'>{float(t.get('distance_km') or 0):.1f} km</td><td class='num'>{_inr(t.get('cost_inr') or t.get('trip_cost'))}</td></tr>"
            for t in trips
        ) or "<tr><td colspan='4'>No trips in range.</td></tr>"
        parts.append(f"<h2>Trips ({len(trips)})</h2><table><thead><tr><th>Date</th><th>Title</th><th class='num'>Distance</th><th class='num'>Est. Cost</th></tr></thead><tbody>{trs}</tbody></table>")
    if "tyres" in sec_set:
        parts.append(f"<h2>Tyre Logs ({len(tyres)})</h2>{_tyre_table(tyres)}")
    if "reminders" in sec_set:
        r_trs = "".join(f"<tr><td>{e(str(r.get('title','')))}</td><td>{e(str(r.get('category','')))}</td><td>{e(str(r.get('due_date') or r.get('due_odo_km') or '—'))}</td></tr>" for r in reminders if not r.get("completed")) or "<tr><td colspan='3'>No active reminders.</td></tr>"
        parts.append(f"<h2>Active Reminders</h2><table><thead><tr><th>Title</th><th>Category</th><th>Due</th></tr></thead><tbody>{r_trs}</tbody></table>")
    return _page_shell("Custom Vehicle Report", range_sub, "".join(parts) or "<p>No sections selected.</p>", veh_label)
