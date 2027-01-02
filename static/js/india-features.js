import { $, esc, fmtCostPerDist, fmtDist, fmtDur, fmtEcon, fmtINR, fmtPricePerVol, state } from "./core.js";
import { isPrivacyMode, maskStation, maskText } from "./demo-mode.js";
import { closeOverlay, confirmDialog, openOverlay, promptDialog } from "./ui-shell.js";

const CHECKLIST_KEY = "venue_asc_checklist";
const BUNK_TAG_LABELS = {
  trusted: ["Trusted", "badge-ok"],
  coco: ["COCO", "badge-ok"],
  pit_stop: ["Pit Stop", "badge-accent"],
  avoid: ["Avoid", "badge-danger"],
};

const ASC_PRE_ITEMS = [
  "Walkaround photos (4 corners) + current odometer",
  "Disconnect dashcam / remove valuables & FASTag balance note",
  "Confirm only Hyundai scheduled jobs (skip optional add-ons)",
  "Record written estimate ₹ & promised delivery time",
];
const ASC_PICKUP_ITEMS = [
  "Match odometer delta (no unexplained test joyride)",
  "Inspect invoice vs quote (parts/labor/GST)",
  "Check old replaced parts, washer fluid & cabin filter",
  "Verify tyre PSI, locks, tools, jack & warning lamps",
];

function readChecklist() {
  try {
    const j = JSON.parse(localStorage.getItem(CHECKLIST_KEY) || "{}");
    return j && typeof j === "object" ? j : {};
  } catch { return {}; }
}

function writeChecklist(obj) {
  try { localStorage.setItem(CHECKLIST_KEY, JSON.stringify(obj)); } catch {}
}

function hasFlag(data, key) {
  return Boolean(data?.feature_flags?.[key]);
}

function renderWashCare(data) {
  const host = $("inWashCareBody");
  if (!host) return;
  const wc = data?.india?.wash_care;
  if (!wc) { host.textContent = "No wash data yet."; return; }
  const badgeCls = wc.urgency === "warn" ? "badge-warn" : wc.urgency === "ok" ? "badge-ok" : "badge-accent";
  const parts = [];
  if (wc.days_since != null) parts.push(`${wc.days_since}d ago`);
  if (wc.km_since != null) parts.push(fmtDist(wc.km_since, 0));
  if (wc.highway_trips_since) parts.push(`${wc.highway_trips_since} hwy trip${wc.highway_trips_since === 1 ? "" : "s"}`);
  if (wc.dust_spikes_since) parts.push(`${wc.dust_spikes_since} PM2.5 spike${wc.dust_spikes_since === 1 ? "" : "s"}`);
  host.innerHTML = `
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="text-sm font-semibold text-primary">${wc.last_wash_date ? esc(parts.join(" · ")) : "No Wash Logged"}</div>
      <span class="badge ${badgeCls}">${wc.urgency === "warn" ? "Due" : wc.urgency === "ok" ? "Fresh" : "Track"}</span>
    </div>
    <div class="text-xs text-muted mt-1">${esc(wc.message)}${wc.last_wash_date ? ` (Last: ${esc(wc.last_wash_date)})` : ""}</div>`;
}

function renderSeasonalCoach(data) {
  const host = $("inSeasonalBody");
  if (!host) return;
  const sc = data?.india?.seasonal_coach;
  if (!sc) return;
  if ($("inSeasonalBadge")) $("inSeasonalBadge").textContent = sc.season || "Season";
  host.innerHTML = `
    <div class="text-xs text-secondary font-medium mb-2">${esc(sc.headline || "")}</div>
    <div class="space-y-1.5">
      ${(sc.tips || []).map((t) => {
        const cls = t.severity === "danger" ? "badge-danger" : t.severity === "warn" ? "badge-warn" : t.severity === "ok" ? "badge-ok" : "badge-accent";
        return `<div class="flex items-start gap-2 text-xs"><span class="badge ${cls} uppercase shrink-0">${esc(t.kind || "tip")}</span><span class="text-primary">${esc(t.text)}</span></div>`;
      }).join("")}
    </div>`;
}

function renderE20Breakeven(data) {
  const host = $("inE20Body");
  if (!host) return;
  const eb = data?.india?.e20_breakeven;
  if (!eb) {
    host.innerHTML = `<div class="text-xs text-muted">Log at least 2 distinct fuel grades (e.g., Petrol 91 / E20 and XP95) with full-tank cycles to calculate exact break-even.</div>`;
    return;
  }
  const bCls = eb.status === "premium_wins" ? "badge-ok" : eb.status === "base_wins" ? "badge-accent" : "";
  host.innerHTML = `
    <div class="flex flex-wrap items-center justify-between gap-2">
      <strong class="text-xs text-primary">${esc(eb.base_grade)} (${fmtPricePerVol(eb.base_price_l)}) vs ${esc(eb.premium_grade)} (${fmtPricePerVol(eb.premium_price_l)})</strong>
      <span class="badge ${bCls}">${eb.status === "premium_wins" ? "Premium Wins" : eb.status === "base_wins" ? "Regular Wins" : "Tie"}</span>
    </div>
    <div class="text-xs text-secondary mt-1.5">${esc(eb.verdict)}</div>
    <div class="grid grid-cols-2 sm:grid-cols-4 gap-2 mt-2.5 text-xs tabular-nums">
      <div class="card-subtle p-2"><div class="micro-label">Need Gain</div><strong class="text-primary">+${eb.req_gain_pct}%</strong></div>
      <div class="card-subtle p-2"><div class="micro-label">Actual Gain</div><strong class="${eb.actual_gain_pct >= eb.req_gain_pct ? "text-ok" : "text-warn"}">${eb.actual_gain_pct >= 0 ? "+" : ""}${eb.actual_gain_pct}%</strong></div>
      <div class="card-subtle p-2"><div class="micro-label">${esc(eb.base_grade)}</div><strong class="text-primary">${esc(fmtCostPerDist(eb.base_cpk))}</strong></div>
      <div class="card-subtle p-2"><div class="micro-label">${esc(eb.premium_grade)}</div><strong class="text-primary">${esc(fmtCostPerDist(eb.premium_cpk))}</strong></div>
    </div>`;
}

function renderPumpBlackbox(data) {
  const host = $("inPumpBlackboxBody");
  if (!host) return;
  const priv = isPrivacyMode();
  const rows = data?.india?.pump_blackbox || [];
  if (!rows.length) {
    host.innerHTML = `<div class="text-xs text-muted">Need measured full-to-full cycles to run traffic-adjusted pump quality checks.</div>`;
    return;
  }
  host.innerHTML = `<div class="overflow-x-auto"><table class="data-table data-table-compact"><thead><tr><th>Date</th><th>Station</th><th class="num">Burned</th><th class="num">Expected</th><th>Context</th><th>Verdict</th></tr></thead><tbody>${
    rows.slice(0, 8).map((r) => {
      const bCls = r.verdict === "suspect_drop" ? "badge-danger" : r.verdict === "strong" ? "badge-ok" : "";
      const vLbl = r.verdict === "suspect_drop" ? "Check bunk" : r.verdict === "strong" ? "Strong" : "Normal";
      return `<tr>
        <td class="whitespace-nowrap tabular-nums">${esc(r.date)}</td>
        <td class="font-medium text-primary">${esc(priv ? maskStation(r.station) : r.station)}</td>
        <td class="num tabular-nums">${fmtEcon(r.kml)}</td>
        <td class="num tabular-nums text-muted">${fmtEcon(r.expected_kml)}</td>
        <td class="text-[11px] text-muted">${esc(r.bucket)} (${esc(r.confidence)})</td>
        <td><span class="badge ${bCls}">${vLbl} ${r.delta_pct >= 0 ? "+" : ""}${r.delta_pct}%</span></td>
      </tr>`;
    }).join("")
  }</tbody></table></div>`;
}

function renderAraiCabGauge(data) {
  const host = $("inAraiCabBody");
  if (!host) return;
  const ac = data?.india?.arai_cab;
  if (!ac) return;
  if ($("inAraiInput") && document.activeElement !== $("inAraiInput")) $("inAraiInput").value = ac.arai_kml;
  if ($("inCabRateInput") && document.activeElement !== $("inCabRateInput")) $("inCabRateInput").value = ac.cab_rate_per_km;
  const deltaTxt = ac.monthly_delta_vs_cab_inr != null
    ? (ac.monthly_delta_vs_cab_inr >= 0 ? `Saves ~${fmtINR(ac.monthly_delta_vs_cab_inr)}/mo vs cabs` : `Costs ~${fmtINR(Math.abs(ac.monthly_delta_vs_cab_inr))}/mo more than cabs`)
    : "Log costs to compare vs cabs";
  host.innerHTML = `
    <div class="grid grid-cols-2 sm:grid-cols-4 gap-2 text-xs tabular-nums">
      <div class="card-subtle p-2.5"><div class="micro-label">Real / ARAI</div><strong class="text-primary">${ac.pct_of_arai != null ? `${ac.pct_of_arai}%` : "—"}</strong><div class="text-[10.5px] text-muted">${ac.real_avg_kml != null ? fmtEcon(ac.real_avg_kml) : "—"} vs ${ac.arai_kml}</div></div>
      <div class="card-subtle p-2.5"><div class="micro-label">Highway / ARAI</div><strong class="text-ok">${ac.pct_hwy_of_arai != null ? `${ac.pct_hwy_of_arai}%` : "—"}</strong><div class="text-[10.5px] text-muted">${ac.real_hwy_kml != null ? fmtEcon(ac.real_hwy_kml) : "—"}</div></div>
      <div class="card-subtle p-2.5"><div class="micro-label">Your All-In</div><strong class="text-primary">${ac.real_tco_per_km != null ? esc(fmtCostPerDist(ac.real_tco_per_km)) : "—"}</strong><div class="text-[10.5px] text-muted">vs ${esc(fmtCostPerDist(ac.cab_rate_per_km))} cab</div></div>
      <div class="card-subtle p-2.5"><div class="micro-label">Monthly Verdict</div><strong class="${(ac.monthly_delta_vs_cab_inr ?? 0) >= 0 ? "text-ok" : "text-warn"}">${esc(deltaTxt)}</strong></div>
    </div>`;
}

function renderCorridors(data) {
  const host = $("inCorridorsBody");
  if (!host) return;
  const priv = isPrivacyMode();
  const rows = data?.india?.corridors || [];
  if (!rows.length) {
    host.innerHTML = `<div class="text-xs text-muted">Repeat a GPS route ≥ 5 km twice to auto-cluster corridor mileage, duration &amp; Fuel + Toll cost.</div>`;
    return;
  }
  const isImp = state.unit === "imperial";
  host.innerHTML = `<div class="overflow-x-auto"><table class="data-table data-table-compact"><thead><tr><th>Corridor</th><th class="num">Trips</th><th class="num">${isImp ? "Avg mi" : "Avg km"}</th><th class="num">Avg Time</th><th class="num">${isImp ? "Avg mpg" : "Avg km/L"}</th><th class="num">Fuel + Toll</th></tr></thead><tbody>${
    rows.map((r) => `<tr>
      <td class="font-medium text-primary">${esc(priv ? "Repeat Corridor" : r.label)}</td>
      <td class="num tabular-nums">${r.trips}×</td>
      <td class="num tabular-nums whitespace-nowrap">${fmtDist(r.avg_km, 1)}</td>
      <td class="num tabular-nums whitespace-nowrap">${r.avg_min != null ? fmtDur(r.avg_min) : "—"}</td>
      <td class="num tabular-nums whitespace-nowrap">${r.avg_kml != null ? fmtEcon(r.avg_kml) : "—"}</td>
      <td class="num tabular-nums whitespace-nowrap font-semibold text-primary">${fmtINR(r.avg_total_inr)}${r.avg_toll_inr > 0 ? ` <span class="text-[10px] text-muted">(${fmtINR(r.avg_toll_inr)} toll)</span>` : ""}</td>
    </tr>`).join("")
  }</tbody></table></div>`;
}

function renderFastagWallet(data) {
  const host = $("inFastagWalletBody");
  if (!host) return;
  const fw = data?.india?.fastag_wallet;
  if (!fw) return;
  const bCls = fw.status === "low" ? "badge-danger" : fw.status === "watch" ? "badge-warn" : fw.status === "ok" ? "badge-ok" : "";
  const lbl = fw.status === "low" ? "Low Balance" : fw.status === "watch" ? "Top Up Soon" : fw.status === "ok" ? "Healthy" : "Unset";
  host.innerHTML = `
    <div class="flex flex-wrap items-baseline justify-between gap-2">
      <div class="hero-num text-[24px] ${fw.status === "low" ? "text-danger" : "text-primary"}">${fmtINR(fw.est_balance_inr)}</div>
      <span class="badge ${bCls}">${lbl}</span>
    </div>
    <div class="text-xs text-muted mt-1 tabular-nums">Recharges: ${fmtINR(fw.total_recharges_inr)} · Tolls: ${fmtINR(fw.total_tolls_inr)}${fw.avg_toll_per_highway_km != null ? ` · Avg ₹${fw.avg_toll_per_highway_km}/hwy km` : ""}</div>
    ${fw.anchor_at ? `<div class="text-[10.5px] text-muted mt-0.5 tabular-nums">Anchored at ${fmtINR(fw.anchor_balance_inr)} on ${esc(fw.anchor_at.slice(0, 10))}</div>` : ""}`;
}

function renderAscAudit(data) {
  const host = $("inAscAuditBody");
  if (!host) return;
  const priv = isPrivacyMode();
  const aa = data?.india?.asc_audit;
  if (!aa || !(aa.visits || []).length) {
    host.innerHTML = `<div class="text-xs text-muted">Log a Service / Repair cost entry to track ASC quote vs final invoice variance.</div>`;
    return;
  }
  host.innerHTML = `
    <div class="flex flex-wrap gap-2 text-xs mb-2 tabular-nums">
      <span class="badge">${aa.visits.length} visit(s)</span>
      <span class="badge">Total ${fmtINR(aa.total_service_inr)}</span>
      ${aa.flagged_count ? `<span class="badge badge-warn">${aa.flagged_count} &gt;10% over quote</span>` : ""}
    </div>
    <div class="space-y-2">${aa.visits.slice(0, 8).map((v) => `
      <div class="smart-item-row flex-wrap">
        <div class="min-w-0">
          <div class="font-medium text-primary truncate">${esc(priv ? maskText(v.title) : v.title)}${v.warranty_covered ? ' <span class="badge badge-ok">Warranty/SOT</span>' : ""}${v.flagged ? ' <span class="badge badge-warn">Over quote</span>' : ""}</div>
          <div class="text-[11px] text-muted tabular-nums">${esc(v.event_time)}${v.asc_name && !priv ? ` · ${esc(v.asc_name)}` : ""}${v.estimate_inr != null ? ` · Quote ${fmtINR(v.estimate_inr)} (${v.variance_pct >= 0 ? "+" : ""}${v.variance_pct}%)` : ""}</div>
        </div>
        <div class="flex items-center gap-2 shrink-0">
          <strong class="tabular-nums text-primary text-xs">${fmtINR(v.amount_inr)}</strong>
          ${priv ? "" : `<button type="button" class="btn btn-sm btn-ghost" data-in-asc-edit="${v.cost_id}">Quote</button>`}
        </div>
      </div>`).join("")}</div>`;
}

function renderBunkTags(data) {
  const host = $("inBunkTagsList");
  const sel = $("inBunkStationSelect");
  if (!host) return;
  const priv = isPrivacyMode();
  const visited = data?.fuelio?.visited_stations || [];
  const favs = data?.fuelio?.fav_stations || [];
  const names = Array.from(new Set([...visited, ...favs].map((s) => String(s.name || "").trim()).filter(Boolean)));
  if (sel) {
    sel.innerHTML = names.length
      ? names.map((n) => `<option value="${esc(n)}">${esc(priv ? maskStation(n) : n)}</option>`).join("")
      : `<option value="">No stations yet</option>`;
  }
  const tags = data?.india?.bunk_tags || {};
  const entries = Object.values(tags).filter((x) => x && x.station);
  if (!entries.length) {
    host.innerHTML = `<div class="text-xs text-muted">No stations tagged yet. Pick a pump above to mark it Trusted, COCO, Pit Stop, or Avoid.</div>`;
    return;
  }
  host.innerHTML = entries.map((x) => {
    const [lbl, cls] = BUNK_TAG_LABELS[x.tag] || [x.tag, ""];
    return `<div class="smart-item-row">
      <div class="min-w-0">
        <div class="font-medium text-primary truncate">${esc(priv ? maskStation(x.station) : x.station)} <span class="badge ${cls}">${esc(lbl)}</span></div>
        ${x.note && !priv ? `<div class="text-[11px] text-muted truncate">${esc(x.note)}</div>` : ""}
      </div>
      <button type="button" class="btn btn-sm btn-ghost btn-ghost-danger shrink-0" data-in-bunk-clear="${esc(x.station)}">Clear</button>
    </div>`;
  }).join("");
}

function renderChecklist() {
  const host = $("inChecklistBody");
  if (!host) return;
  const saved = readChecklist();
  const groupHtml = (prefix, title, items) => `
    <div class="space-y-1.5">
      <div class="micro-label">${title}</div>
      ${items.map((txt, idx) => {
        const key = `${prefix}_${idx}`;
        const checked = Boolean(saved[key]);
        return `<label class="flex items-start gap-2 text-xs cursor-pointer py-1"><input type="checkbox" data-in-chk="${key}" ${checked ? "checked" : ""} class="mt-0.5 rpt-accent-check" /><span class="${checked ? "line-through text-muted" : "text-primary"}">${esc(txt)}</span></label>`;
      }).join("")}
    </div>`;
  host.innerHTML = `<div class="grid grid-cols-1 md:grid-cols-2 gap-4">${groupHtml("pre", "Before Handing Keys to ASC", ASC_PRE_ITEMS)}${groupHtml("post", "Before Paying & Pickup", ASC_PICKUP_ITEMS)}</div>`;
}

function renderStreaks(data) {
  const host = $("inStreaksBody");
  if (!host) return;
  const priv = isPrivacyMode();
  const st = data?.india?.streaks;
  if (!st) return;
  const tiles = [
    ["Longest Drive", st.longest_trip ? fmtDist(st.longest_trip.distance_km, 1) : "—", st.longest_trip ? (priv ? st.longest_trip.date : `${st.longest_trip.title} · ${st.longest_trip.date}`) : "No trips"],
    ["Best Full Tank", st.best_tank ? fmtEcon(st.best_tank.kml) : "—", st.best_tank ? `${priv ? maskStation(st.best_tank.station) : st.best_tank.station} · ${st.best_tank.date}` : "No full cycles"],
    ["Night Run (22–05h)", st.quietest_night_run ? fmtDist(st.quietest_night_run.distance_km, 1) : "—", st.quietest_night_run ? st.quietest_night_run.date : "No night trips ≥10km"],
    ["Top Visited Pump", st.top_pump ? `${st.top_pump.visits}×` : "—", st.top_pump ? (priv ? maskStation(st.top_pump.name) : st.top_pump.name) : "No station logs"],
    ["6-Mo Fuel Price", st.price_window_6m ? `₹${st.price_window_6m.min_l}–₹${st.price_window_6m.max_l}` : "—", st.price_window_6m ? `Spread ₹${st.price_window_6m.spread_l}/L (${st.price_window_6m.samples} fills)` : "No priced fills"],
  ];
  host.innerHTML = `<div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-2.5 text-xs tabular-nums">${
    tiles.map(([lbl, val, sub]) => `<div class="card-subtle p-3"><div class="micro-label">${esc(lbl)}</div><strong class="text-primary text-sm block mt-1">${esc(val)}</strong><div class="text-[10.5px] text-muted truncate mt-0.5">${esc(sub)}</div></div>`).join("")
  }</div>`;
}

export function renderIndiaTripExtras(tripDetail, data) {
  const host = $("inTripTollBadge");
  const pcBtn = $("inPostcardBtn");
  if (pcBtn) pcBtn.classList.toggle("hidden", !(tripDetail && hasFlag(data, "trip_postcard")));
  if (!host) return;
  if (!tripDetail || !hasFlag(data, "toll_trip_match")) {
    host.classList.add("hidden");
    host.innerHTML = "";
    return;
  }
  const uid = `${tripDetail.source || "bluelink"}:${tripDetail.id}`;
  const slot = data?.india?.toll_match?.trip_tolls?.[uid];
  if (!slot) {
    host.classList.add("hidden");
    host.innerHTML = "";
    return;
  }
  const fuel = Number(tripDetail.trip_cost || 0);
  const total = fuel + Number(slot.total_inr || 0);
  host.classList.remove("hidden");
  host.innerHTML = `<span class="badge badge-accent tabular-nums">Fuel ${fmtINR(fuel)} + Tolls ${fmtINR(slot.total_inr)} (${slot.count}) = ${fmtINR(total)}</span>`;
}

export function renderBreakdownCard(data) {
  const body = $("breakdownBody");
  if (!body) return;
  const priv = isPrivacyMode();
  const em = data?.emergency_card || {};
  const latest = data?.smart?.is_bluelink_vehicle !== false ? data?.latest : null;
  const veh = (data?.fuelio?.vehicles || [])[0] || {};
  const lat = latest?.lat;
  const lon = latest?.lon;
  const hasGps = !priv && lat != null && lon != null;
  const mapUrl = hasGps ? `https://maps.google.com/?q=${encodeURIComponent(`${lat},${lon}`)}` : "";
  const telBtn = (lbl, num) => {
    const clean = priv ? "" : String(num || "").replace(/[^\d+]/g, "");
    return clean.length >= 3 ? `<a href="tel:${esc(clean)}" class="btn btn-primary breakdown-call-btn">${esc(lbl)} · ${esc(num)}</a>` : "";
  };
  body.innerHTML = `
    <div class="breakdown-gps-box tabular-nums">
      <div class="micro-label">Cached Car Location (0 wakes)</div>
      <div class="text-base font-bold mt-1">${hasGps ? `${Number(lat).toFixed(5)}, ${Number(lon).toFixed(5)}` : (priv ? "Masked in Privacy Mode" : "No cached GPS fix")}</div>
      <div class="text-xs opacity-80 mt-0.5">${latest?.location_time ? `As of ${esc(latest.location_time)} IST` : "Offline / cached reading"}</div>
      ${hasGps ? `<div class="flex flex-wrap gap-2 mt-2.5"><button type="button" id="bdCopyGpsBtn" class="btn btn-sm">Copy GPS + Maps Link</button><a href="${esc(mapUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-sm">Open Maps →</a></div>` : ""}
    </div>
    <div class="grid grid-cols-2 gap-2 text-xs tabular-nums">
      <div class="breakdown-meta-cell"><span class="micro-label">Vehicle</span><strong class="block mt-0.5">${esc(priv ? "Masked" : `${veh.name || "Venue HX8"} ${veh.plate || ""}`)}</strong></div>
      <div class="breakdown-meta-cell"><span class="micro-label">Blood Group</span><strong class="block mt-0.5">${esc(priv ? "••" : (em.blood_group || "—"))}</strong></div>
      <div class="breakdown-meta-cell col-span-2"><span class="micro-label">Insurer &amp; Policy No.</span><strong class="block mt-0.5">${esc(priv ? "Masked in Privacy Mode" : `${em.insurer_name || "—"} · ${em.policy_number || "—"}`)}</strong></div>
    </div>
    <div class="flex flex-col gap-2">
      ${telBtn("Call Hyundai RSA", em.rsa_phone || "1800-11-4645")}
      ${telBtn("Call Insurer", em.insurer_phone)}
      ${telBtn("Call Towing", em.towing_phone)}
      ${telBtn(em.ice_name ? `Call ${em.ice_name}` : "Call ICE", em.ice_phone)}
    </div>`;
}

export function renderIndiaFeatures(data, tripDetail = null) {
  if (!data) return;
  renderWashCare(data);
  renderSeasonalCoach(data);
  renderE20Breakeven(data);
  renderPumpBlackbox(data);
  renderAraiCabGauge(data);
  renderCorridors(data);
  renderFastagWallet(data);
  renderAscAudit(data);
  renderBunkTags(data);
  renderChecklist();
  renderStreaks(data);
  renderIndiaTripExtras(tripDetail, data);
  if ($("breakdownModal") && !$("breakdownModal").classList.contains("hidden")) renderBreakdownCard(data);
  $("inResaleNote")?.classList.toggle("hidden", !hasFlag(data, "resale_dossier"));
}

function drawTripPostcardCanvas(trip, data) {
  const c = $("inPostcardCanvas");
  if (!c || !trip) return;
  const ctx = c.getContext("2d");
  if (!ctx) return;
  const W = c.width, H = c.height;
  const priv = isPrivacyMode();
  const grad = ctx.createLinearGradient(0, 0, W, H);
  grad.addColorStop(0, "#0b1020");
  grad.addColorStop(1, "#1e1b4b");
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, W, H);
  ctx.fillStyle = "rgba(99,102,241,0.18)";
  ctx.beginPath(); ctx.arc(W - 80, 70, 180, 0, Math.PI * 2); ctx.fill();
  ctx.fillStyle = "#a5b4fc";
  ctx.font = "700 18px system-ui, sans-serif";
  ctx.fillText("VENUE HX8 HUB · ROAD TRIP CARD", 48, 60);
  ctx.fillStyle = "#ffffff";
  ctx.font = "800 38px system-ui, sans-serif";
  const title = priv ? "Road Trip (Private)" : String(trip.label || trip.title || "Road Trip").slice(0, 28);
  ctx.fillText(title, 48, 118);
  ctx.fillStyle = "#94a3b8";
  ctx.font = "500 20px system-ui, sans-serif";
  ctx.fillText(String(trip.start_time || "").slice(0, 10), 48, 152);

  // Route silhouette from cached points (masked in Privacy Mode)
  const pts = !priv ? (trip.points || []).filter((p) => p.lat != null && p.lon != null) : [];
  if (pts.length >= 2) {
    const lats = pts.map((p) => Number(p.lat)), lons = pts.map((p) => Number(p.lon));
    const minLa = Math.min(...lats), maxLa = Math.max(...lats);
    const minLo = Math.min(...lons), maxLo = Math.max(...lons);
    const span = Math.max(maxLa - minLa, maxLo - minLo, 0.001);
    ctx.strokeStyle = "#34d399";
    ctx.lineWidth = 4;
    ctx.beginPath();
    pts.forEach((p, idx) => {
      const x = 520 + ((Number(p.lon) - minLo) / span) * 230;
      const y = 300 - ((Number(p.lat) - minLa) / span) * 180;
      if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.stroke();
  }

  const uid = `${trip.source || "bluelink"}:${trip.id}`;
  const toll = Number(data?.india?.toll_match?.trip_tolls?.[uid]?.total_inr || 0);
  const fuel = Number(trip.trip_cost || 0);
  const stats = [
    ["DISTANCE", fmtDist(trip.distance_km || 0, 1)],
    ["DURATION", fmtDur(trip.duration_min || 0)],
    ["MILEAGE", trip.trip_avg_kml ? fmtEcon(trip.trip_avg_kml) : "—"],
    ["FUEL + TOLL", fmtINR(fuel + toll)],
  ];
  stats.forEach(([lbl, val], i) => {
    const col = i % 2, row = Math.floor(i / 2);
    const x = 48 + col * 220, y = 215 + row * 95;
    ctx.fillStyle = "rgba(255,255,255,0.07)";
    ctx.fillRect(x, y, 200, 78);
    ctx.fillStyle = "#94a3b8";
    ctx.font = "700 13px system-ui, sans-serif";
    ctx.fillText(lbl, x + 16, y + 26);
    ctx.fillStyle = "#ffffff";
    ctx.font = "800 24px system-ui, sans-serif";
    ctx.fillText(val, x + 16, y + 58);
  });
}

export function openBreakdownModal() {
  if (!hasFlag(state.data, "breakdown_mode")) return;
  renderBreakdownCard(state.data);
  openOverlay("breakdownModal", { focusEl: $("closeBreakdownBtn") });
}

export function wireIndiaEvents(onApplyDashboard, showToast, getCurrentTrip) {
  // #3 Bunk Trust Tags
  $("inBunkTagForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to save bunk tags.", "info");
    if (isPrivacyMode()) return showToast("Exit Privacy Mode to tag stations.", "info");
    const station = $("inBunkStationSelect")?.value || "";
    const tag = $("inBunkTagSelect")?.value || "trusted";
    const note = ($("inBunkTagNote")?.value || "").trim();
    if (!station) return showToast("Select a station first.", "warning");
    const btn = e.submitter || $("inBunkTagForm").querySelector("button[type='submit']");
    if (btn) btn.disabled = true;
    try {
      const r = await fetch("/api/india/bunk-tag", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ station, tag, note }) });
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) { onApplyDashboard(j.dashboard); if ($("inBunkTagNote")) $("inBunkTagNote").value = ""; showToast("Bunk tag saved.", "success"); }
      else showToast(j.error || "Could not save tag.", "danger");
    } catch { showToast("Network error saving bunk tag.", "danger"); }
    finally { if (btn) btn.disabled = false; }
  });
  $("inBunkTagsList")?.addEventListener("click", async (e) => {
    const btn = e.target.closest?.("[data-in-bunk-clear]");
    if (!btn) return;
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to edit bunk tags.", "info");
    const r = await fetch("/api/india/bunk-tag", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ station: btn.dataset.inBunkClear, tag: "clear" }) });
    const j = await r.json().catch(() => ({}));
    if (r.ok && j.dashboard) { onApplyDashboard(j.dashboard); showToast("Bunk tag removed.", "info"); }
  });

  // #4 Indian Paperwork Presets
  document.querySelectorAll("[data-doc-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const kind = btn.dataset.docPreset;
      const addMonths = (m) => {
        const d = new Date();
        d.setMonth(d.getMonth() + m);
        return d.toISOString().slice(0, 10);
      };
      if (kind === "puc6" || kind === "puc12") {
        $("docType").value = "PUC";
        $("docTitle").value = kind === "puc6" ? "PUC Certificate (6 mo)" : "PUC Certificate (1 yr)";
        $("docIssue").value = new Date().toISOString().slice(0, 10);
        $("docExpiry").value = addMonths(kind === "puc6" ? 6 : 12);
      } else if (kind === "ins") {
        $("docType").value = "Insurance";
        $("docTitle").value = "Comprehensive Insurance";
        $("docIssue").value = new Date().toISOString().slice(0, 10);
        $("docExpiry").value = addMonths(12);
        $("docNotes").value = "IDV: ₹ | NCB: % | Zero-Dep: Yes | RTI: ";
      } else if (kind === "fastag") {
        $("docType").value = "Other";
        $("docTitle").value = "FASTag KYC";
        $("docNotes").value = "Bank: | Tag ID: | Status: Active";
      }
      $("docTitle")?.focus();
      showToast("Preset applied — review & save.", "info");
    });
  });

  // #5 Pre-Service ASC Checklist
  $("inChecklistBody")?.addEventListener("change", (e) => {
    const cb = e.target.closest?.("[data-in-chk]");
    if (!cb) return;
    const saved = readChecklist();
    saved[cb.dataset.inChk] = cb.checked;
    writeChecklist(saved);
    renderChecklist();
  });
  $("inChecklistResetBtn")?.addEventListener("click", () => {
    writeChecklist({});
    renderChecklist();
    showToast("Checklist cleared.", "info");
  });

  // #9 ASC Bill Auditor quote modal-less prompt
  $("inAscAuditBody")?.addEventListener("click", async (e) => {
    const btn = e.target.closest?.("[data-in-asc-edit]");
    if (!btn) return;
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to edit ASC quotes.", "info");
    const cid = btn.dataset.inAscEdit;
    const ascName = ($("inAscName")?.value || "").trim() || "Hyundai ASC";
    const estRaw = await promptDialog({
      title: "ASC Service Quote",
      label: "Quoted estimate ₹ (leave blank to clear)",
      inputType: "number",
      min: 0,
      step: 1,
      confirmText: "Next",
    });
    if (estRaw === null) return;
    const warr = await confirmDialog({
      title: "Warranty / Shield of Trust?",
      body: "Was this visit covered under Hyundai Warranty or Shield of Trust?",
      confirmText: "Yes, covered",
      cancelText: "No",
    });
    const r = await fetch("/api/india/service-visit", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cost_id: cid, asc_name: ascName, estimate_inr: estRaw.trim() === "" ? null : Number(estRaw), warranty_covered: warr }),
    });
    const j = await r.json().catch(() => ({}));
    if (r.ok && j.dashboard) { onApplyDashboard(j.dashboard); showToast("ASC quote saved.", "success"); }
    else showToast(j.error || "Could not save ASC quote.", "danger");
  });

  // #10 FASTag Wallet anchor
  $("inFastagAnchorBtn")?.addEventListener("click", async () => {
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to anchor FASTag balance.", "info");
    const raw = $("inFastagAnchorInput")?.value?.trim();
    if (raw === "" || raw == null) return showToast("Enter current FASTag balance ₹.", "warning");
    const r = await fetch("/api/india/fastag-anchor", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ balance_inr: Number(raw) }) });
    const j = await r.json().catch(() => ({}));
    if (r.ok && j.dashboard) { $("inFastagAnchorInput").value = ""; onApplyDashboard(j.dashboard); showToast("FASTag balance anchored.", "success"); }
    else showToast(j.error || "Could not save anchor.", "danger");
  });

  // #14 ARAI & Cab Baselines
  $("inSaveBaselinesBtn")?.addEventListener("click", async () => {
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to save custom baselines.", "info");
    const r = await fetch("/api/india/baselines", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ arai_kml: Number($("inAraiInput")?.value || 18.3), cab_rate_per_km: Number($("inCabRateInput")?.value || 18) }),
    });
    const j = await r.json().catch(() => ({}));
    if (r.ok && j.dashboard) { onApplyDashboard(j.dashboard); showToast("ARAI & cab baselines saved.", "success"); }
    else showToast(j.error || "Could not save baselines.", "danger");
  });

  // #13 Road-Trip Postcard PNG modal
  $("inPostcardBtn")?.addEventListener("click", () => {
    const trip = getCurrentTrip?.();
    if (!trip) return showToast("Select a trip first.", "warning");
    drawTripPostcardCanvas(trip, state.data);
    openOverlay("inPostcardModal", { focusEl: $("closePostcardBtn") });
  });
  $("closePostcardBtn")?.addEventListener("click", () => void closeOverlay("inPostcardModal", { force: true }));
  $("downloadPostcardBtn")?.addEventListener("click", () => {
    const c = $("inPostcardCanvas");
    if (!c) return;
    const a = document.createElement("a");
    a.href = c.toDataURL("image/png");
    a.download = "venue-road-trip-card.png";
    document.body.appendChild(a); a.click(); a.remove();
  });

  // #16 Breakdown Mode modal
  ["openBreakdownBtnVault", "openBreakdownBtnDrawer"].forEach((id) => {
    $(id)?.addEventListener("click", () => {
      void closeOverlay("moreDrawer", { force: true, silent: true });
      openBreakdownModal();
    });
  });
  $("closeBreakdownBtn")?.addEventListener("click", () => void closeOverlay("breakdownModal", { force: true }));
  $("breakdownBody")?.addEventListener("click", async (e) => {
    if (!e.target.closest?.("#bdCopyGpsBtn")) return;
    const latest = state.data?.latest;
    if (!latest || latest.lat == null || latest.lon == null || isPrivacyMode()) return;
    const txt = `Venue HX8 Location: ${latest.lat.toFixed(5)}, ${latest.lon.toFixed(5)} — https://maps.google.com/?q=${latest.lat},${latest.lon}`;
    try { await navigator.clipboard.writeText(txt); showToast("GPS location copied!", "success"); }
    catch { showToast("Copy failed — read coordinates above.", "warning"); }
  });
}
