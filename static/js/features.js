import { isPrivacyMode } from "./demo-mode.js";
import { $, esc, fmtDist, fmtEcon, fmtINR, fmtSpeed, fmtVol, state } from "./core.js";
import { confirmDialog } from "./ui-shell.js";

export function applyFeatureFlags(flags) {
  if (!flags || typeof flags !== "object") return;
  const tabMap = {
    smart: "smart_insights",
    costs: "costs_tab",
    stations: "stations_tab",
  };
  document.querySelectorAll("[data-tab], [data-drawer-tab]").forEach((btn) => {
    const tab = btn.dataset.tab || btn.dataset.drawerTab;
    const fk = tabMap[tab];
    if (fk && Object.prototype.hasOwnProperty.call(flags, fk)) {
      btn.classList.toggle("hidden", !flags[fk]);
    }
  });
  document.querySelectorAll("[data-flag]").forEach((el) => {
    const key = el.dataset.flag;
    if (key && Object.prototype.hasOwnProperty.call(flags, key)) {
      el.classList.toggle("hidden", !flags[key]);
    }
  });
  // If the user just disabled the tab they are currently viewing, return to Home cleanly.
  if (state.activeTab && tabMap[state.activeTab] && flags[tabMap[state.activeTab]] === false) {
    document.querySelector('[data-tab="overview"]')?.click();
  }
}

export function openFeaturesSubTab(sub = "flags") {
  document.querySelector('[data-tab="features"]')?.click();
  const target = ["flags", "tools", "safety", "automations"].includes(sub) ? sub : "flags";
  document.querySelectorAll("[data-feat-sub]").forEach((b) => {
    const act = b.dataset.featSub === target;
    b.classList.toggle("active", act);
    b.setAttribute("aria-pressed", String(act));
  });
  ["flags", "tools", "safety", "automations"].forEach((s) => $(`featSub-${s}`)?.classList.toggle("hidden", s !== target));
  if (target === "automations") void loadFastagWebhookUrl();
}

let fastagUrlLoaded = false;
async function loadFastagWebhookUrl(force = false) {
  if (state.data?.demo_mode) return;
  if (fastagUrlLoaded && !force) return;
  const input = $("fastagUrlOut");
  if (!input) return;
  try {
    const r = await fetch("/api/webhooks/fastag/config");
    if (!r.ok) return;
    const j = await r.json();
    if (j.configured && j.webhook_url) {
      input.value = j.webhook_url;
    }
    fastagUrlLoaded = true;
  } catch {}
}

let aqiAbort = null;
let routeAbort = null;
let tripPlanAbort = null;
let splitAbort = null;
const RP_RECENT_KEY = "venue_rp_recent";
const calcModeState = {
  cost: { dist: "250", eff: "9.17" },
  fuel: { dist: "250", eff: "9.17" },
  range: { dist: "30", eff: "9.17" },
  econ: { dist: "250", eff: "25" },
};
let lastCalcMode = "cost";

export function abortFeaturesRequests() {
  for (const ctrl of [aqiAbort, routeAbort, tripPlanAbort, splitAbort]) {
    try { ctrl?.abort(); } catch {}
  }
  aqiAbort = routeAbort = tripPlanAbort = splitAbort = null;
}

export function clearPrivacyFeatureOutputs() {
  const aq = $("smAirQualityBody");
  if (aq) aq.textContent = "Location hidden in privacy mode.";
  const rp = $("routePlanResult");
  if (rp) rp.innerHTML = "";
  renderRecentRouteChips();
}

function readRecentRoutes() {
  if (isPrivacyMode()) return [];
  try {
    const arr = JSON.parse(localStorage.getItem(RP_RECENT_KEY) || "[]");
    return Array.isArray(arr) ? arr.filter((x) => typeof x === "string" && x.trim()).slice(0, 5) : [];
  } catch { return []; }
}

function pushRecentRoute(dest) {
  if (isPrivacyMode() || !dest?.trim()) return;
  const clean = dest.trim();
  const next = [clean, ...readRecentRoutes().filter((x) => x.toLowerCase() !== clean.toLowerCase())].slice(0, 5);
  try { localStorage.setItem(RP_RECENT_KEY, JSON.stringify(next)); } catch {}
  renderRecentRouteChips();
}

function renderRecentRouteChips() {
  const bar = $("rpRecentBar");
  if (!bar) return;
  const items = readRecentRoutes();
  if (!items.length || isPrivacyMode()) {
    bar.classList.add("hidden");
    bar.innerHTML = "";
    return;
  }
  bar.classList.remove("hidden");
  bar.innerHTML = `<span class="text-muted">Recent:</span>${items.map((d) => `<button type="button" class="sm-plan-pill" data-rp-recent="${esc(d)}">${esc(d)}</button>`).join("")}`;
  bar.querySelectorAll("[data-rp-recent]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if ($("rpDest")) $("rpDest").value = btn.dataset.rpRecent || "";
      $("rpDest")?.focus();
    });
  });
}

function computeDemoTripPlan(dist, roundTrip, bufferPct) {
  const totalKm = roundTrip ? dist * 2 : dist;
  const fStats = state.data?.fuelio?.stats || {};
  const avgKml = Number(fStats.weighted_avg_kml || state.data?.smart?.range_comparison?.avg_kml_used || 10.5);
  const lastPrice = Number(fStats.last_fuel_price || 102);
  const tankCap = Number(state.data?.settings?.tank_capacity_l || 45);
  const fuelPct = Number(state.data?.latest?.fuel_pct_smoothed ?? state.data?.latest?.fuel_pct ?? 50);
  const fuelNow = Math.max(0, (tankCap * fuelPct) / 100);
  const needed = avgKml > 0 ? totalKm / avgKml : 0;
  const required = needed * (1 + bufferPct / 100);
  const arrival = fuelNow - needed;
  const arrivalPct = tankCap > 0 ? Math.max(0, Math.round((arrival / tankCap) * 100)) : 0;
  const verdict = fuelNow >= required ? "go" : fuelNow >= needed ? "top_up" : "refuel";
  const verdict_label = verdict === "go" ? "Good to go (demo est.)" : verdict === "top_up" ? "Top up recommended" : "Refuel required";
  return { total_km: totalKm, avg_kml_used: avgKml, liters_needed: needed, est_cost_inr: needed * lastPrice, arrival_fuel_l: Math.max(0, arrival), arrival_fuel_pct: arrivalPct, verdict, verdict_label };
}

export function runMultiCalc() {
  const mode = $("calcMode")?.value || "cost";
  if (mode !== lastCalcMode) {
    if ($("calcDist") && $("calcEff")) {
      calcModeState[lastCalcMode] = { dist: $("calcDist").value, eff: $("calcEff").value };
      const next = calcModeState[mode] || { dist: "250", eff: "9.17" };
      $("calcDist").value = next.dist;
      $("calcEff").value = next.eff;
    }
    lastCalcMode = mode;
  }
  const isImp = state.unit === "imperial";
  const dUnit = isImp ? "mi" : "km";
  const vUnit = isImp ? "gal" : "L";
  const eUnit = isImp ? "mpg" : "km/L";
  const modeSel = $("calcMode");
  if (modeSel) {
    const fuelOpt = modeSel.querySelector('option[value="fuel"]');
    const rangeOpt = modeSel.querySelector('option[value="range"]');
    if (fuelOpt) fuelOpt.textContent = `Fuel Needed (${vUnit})`;
    if (rangeOpt) rangeOpt.textContent = `Range Possible (${dUnit})`;
  }
  if ($("calcPriceLbl")) $("calcPriceLbl").textContent = `Price/${vUnit}`;
  const hintMap = {
    cost: "Estimate total trip spend, fuel volume, and per-person split",
    fuel: "Calculate fuel volume required for a planned trip",
    range: "Estimate max driving range from available tank volume",
    econ: "Compute real economy from distance driven and fuel burned",
  };
  if ($("calcHint")) $("calcHint").textContent = hintMap[mode] || hintMap.cost;
  const markInvalid = (id, bad) => {
    const el = $(id);
    if (!el) return;
    el.classList.toggle("calc-input-invalid", bad);
    if (bad) el.setAttribute("aria-invalid", "true");
    else el.removeAttribute("aria-invalid");
  };
  const rawD = Number($("calcDist")?.value);
  const rawEff = Number($("calcEff")?.value);
  const rawPr = Number($("calcPrice")?.value);
  const rawPpl = Number($("calcPeople")?.value);
  const badD = !Number.isFinite(rawD) || rawD < 0;
  const badEff = !Number.isFinite(rawEff) || rawEff < 0;
  const badPr = !Number.isFinite(rawPr) || rawPr < 0;
  const badPpl = !Number.isFinite(rawPpl) || rawPpl < 1;
  markInvalid("calcDist", badD);
  markInvalid("calcEff", badEff);
  markInvalid("calcPrice", badPr);
  markInvalid("calcPeople", badPpl);
  const d = badD ? 0 : rawD;
  const eff = badEff ? 0 : rawEff;
  const pr = badPr ? 0 : rawPr;
  const ppl = badPpl ? 1 : Math.round(rawPpl);
  const out = $("calcOutput");
  if (!out) return;
  if (mode === "range") {
    if ($("calcDistLbl")) $("calcDistLbl").textContent = `Fuel Available (${vUnit})`;
    if ($("calcEffLbl")) $("calcEffLbl").textContent = `Efficiency (${eUnit})`;
    const maxDist = d * eff;
    out.innerHTML = `
      <div class="card-subtle p-2.5"><div class="micro-label">Max Range</div><strong class="text-primary tabular-nums">${maxDist.toFixed(0)} ${dUnit}</strong></div>
      <div class="card-subtle p-2.5"><div class="micro-label">Est. Cost</div><strong class="text-primary tabular-nums">${fmtINR(d * pr)}</strong></div>
      <div class="card-subtle p-2.5"><div class="micro-label">Reserve 15%</div><strong class="text-primary tabular-nums">${(maxDist * 0.85).toFixed(0)} ${dUnit}</strong></div>
      <div class="card-subtle p-2.5"><div class="micro-label">Est. CO₂</div><strong class="text-primary tabular-nums">${(d * (isImp ? 8.75 : 2.31)).toFixed(1)} kg</strong></div>`;
  } else if (mode === "econ") {
    if ($("calcDistLbl")) $("calcDistLbl").textContent = `Distance (${dUnit})`;
    if ($("calcEffLbl")) $("calcEffLbl").textContent = `Fuel Used (${vUnit})`;
    const eco = eff > 0 ? d / eff : 0;
    const invLbl = isImp ? "gal / 100 mi" : "L / 100 km";
    out.innerHTML = `
      <div class="card-subtle p-2.5"><div class="micro-label">Consumption</div><strong class="text-ok tabular-nums">${eco > 0 ? `${eco.toFixed(isImp ? 1 : 2)} ${eUnit}` : "—"}</strong></div>
      <div class="card-subtle p-2.5"><div class="micro-label">${invLbl}</div><strong class="text-primary tabular-nums">${eco > 0 ? (100 / eco).toFixed(1) : "—"}</strong></div>
      <div class="card-subtle p-2.5"><div class="micro-label">Total Cost</div><strong class="text-primary tabular-nums">${fmtINR(eff * pr)}</strong></div>
      <div class="card-subtle p-2.5"><div class="micro-label">Cost / ${dUnit}</div><strong class="text-primary tabular-nums">${d > 0 ? `${fmtINR((eff * pr) / d)}` : "—"}</strong></div>`;
  } else {
    if ($("calcDistLbl")) $("calcDistLbl").textContent = `Distance (${dUnit})`;
    if ($("calcEffLbl")) $("calcEffLbl").textContent = `Efficiency (${eUnit})`;
    const vol = eff > 0 ? d / eff : 0;
    const tot = vol * pr;
    out.innerHTML = `
      <div class="card-subtle p-2.5"><div class="micro-label">${mode === "fuel" ? "Fuel Needed" : "Total Cost"}</div><strong class="text-ok tabular-nums">${mode === "fuel" ? `${vol.toFixed(2)} ${vUnit}` : fmtINR(tot)}</strong></div>
      <div class="card-subtle p-2.5"><div class="micro-label">${mode === "fuel" ? "Total Cost" : "Fuel Needed"}</div><strong class="text-primary tabular-nums">${mode === "fuel" ? fmtINR(tot) : `${vol.toFixed(2)} ${vUnit}`}</strong></div>
      <div class="card-subtle p-2.5"><div class="micro-label">Per Person</div><strong class="text-primary tabular-nums">${fmtINR(tot / ppl)}</strong></div>
      <div class="card-subtle p-2.5"><div class="micro-label">Est. CO₂</div><strong class="text-primary tabular-nums">${(vol * (isImp ? 8.75 : 2.31)).toFixed(1)} kg</strong></div>`;
  }
}

function formatTimerLeft(isoStr) {
  if (!isoStr) return "";
  const ms = new Date(isoStr).getTime() - Date.now();
  if (!Number.isFinite(ms)) return "";
  if (ms <= 0) return "Timer expired";
  const mins = Math.ceil(ms / 60000);
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return h > 0 ? `${h}h ${m}m left` : `${m}m left`;
}

export function renderHomeSmartStrip(data) {
  const host = $("homeSmartStrip");
  if (!host || !data) return;
  const flags = data.feature_flags || {};
  const priv = isPrivacyMode();
  const parts = [];

  if (flags.valet_guard !== false && data.valet_mode?.enabled) {
    const vm = data.valet_mode;
    const vAlerts = (vm.alerts || []).length;
    const valetDetail = priv
      ? `Active${vAlerts ? ` · <strong>${vAlerts} alert(s)</strong>` : ""}`
      : `Cap ${esc(fmtSpeed(vm.max_speed_kmh))} · Radius ${vm.radius_m}m · Driven ${esc(fmtDist(vm.distance_driven_km ?? 0, 1))}${vAlerts ? ` · <strong>${vAlerts} alert(s)</strong>` : ""}`;
    parts.push(`
      <div class="card px-4 py-3 text-xs flex flex-wrap items-center justify-between gap-2" style="border-color:var(--warn-border);background:var(--warn-bg)">
        <div>
          <strong class="text-warn">Valet · ${esc(priv ? "Guard ON" : (vm.gps_state || "Checking GPS"))}</strong>
          <span class="text-secondary ml-2 tabular-nums">${valetDetail}</span>
        </div>
        <button type="button" class="btn btn-sm" data-open-features="valet">Manage</button>
      </div>`);
  }

  const pNote = data.parking_note || {};
  if (flags.parking_note !== false && pNote && (pNote.pillar || pNote.note || pNote.timer_ends_at)) {
    const timerTxt = pNote.timer_ends_at ? ` · ${formatTimerLeft(pNote.timer_ends_at)}` : "";
    const spotLabel = priv ? "Hidden in Privacy Mode" : esc(pNote.pillar || "Saved");
    const spotNote = !priv && pNote.note ? `<span class="text-secondary"> · ${esc(pNote.note)}</span>` : "";
    parts.push(`
      <div class="card px-4 py-2.5 text-xs flex flex-wrap items-center justify-between gap-2">
        <div class="min-w-0">
          <span class="badge badge-accent mr-2">Parked Spot</span>
          <strong class="text-primary">${spotLabel}</strong>
          ${spotNote}
          <span class="text-muted tabular-nums">${esc(timerTxt)}</span>
        </div>
        <div class="flex gap-1.5">
          <button type="button" class="btn btn-sm" data-open-features="parking">Edit</button>
        </div>
      </div>`);
  }

  host.innerHTML = parts.join("");
  host.classList.toggle("hidden", parts.length === 0);
  host.querySelectorAll("[data-open-features]").forEach((b) => {
    b.onclick = () => {
      const target = b.dataset.openFeatures;
      openFeaturesSubTab(target === "valet" || target === "parking" ? "safety" : "flags");
    };
  });
}

export function renderSmartExtras(data) {
  const sm = data?.smart || {};
  const isBluelink = sm.is_bluelink_vehicle !== false;
  const bf = sm.battery_forecast;
  const bfBox = $("smBatteryForecastBody");
  if (bfBox) {
    if (!isBluelink) {
      bfBox.innerHTML = `<div class="text-xs text-muted">Primary Bluelink vehicle only.</div>`;
    } else if (!bf || bf.drop_pct_per_day == null) {
      bfBox.innerHTML = `<div class="text-xs text-muted">Need at least one continuous parked span (≥ 6h) to calculate %/day discharge rate.</div>`;
    } else {
      const warnCls = bf.drop_pct_per_day > 2.8 ? "text-danger" : bf.drop_pct_per_day > 1.2 ? "text-warn" : "text-ok";
      const badgeCls = bf.drop_pct_per_day > 2.8 ? "badge-danger" : bf.drop_pct_per_day > 1.2 ? "badge-warn" : "badge-ok";
      const metaParts = [
        bf.days_to_warning != null ? `Est. ~<strong>${bf.days_to_warning} days</strong> until ${bf.warning_threshold_pct}% threshold` : "No warning forecast",
        `${bf.segments_analyzed} parked segment(s)`,
      ];
      if (bf.total_parked_hours) metaParts.push(`${bf.total_parked_hours}h total`);
      if (bf.confidence && bf.confidence !== "none") metaParts.push(`${esc(bf.confidence)} conf.`);
      bfBox.innerHTML = `
        <div class="flex items-baseline justify-between gap-2">
          <div class="hero-num text-[26px] ${warnCls}">-${bf.drop_pct_per_day}% / day</div>
          <span class="badge ${badgeCls}">${esc(bf.health_status)}</span>
        </div>
        <div class="text-xs text-muted mt-1.5 tabular-nums">${metaParts.join(" · ")}</div>`;
    }
  }

  const chBox = $("smCityHighwayBody");
  const ch = sm.city_highway_split;
  if (chBox) {
    const modes = ch?.modes || [];
    if (!ch || !ch.total_classified_km) {
      chBox.innerHTML = `<div class="text-xs text-muted">Need timed trips with average speed to classify City vs Mixed vs Highway driving.</div>`;
    } else {
      const isImp = state.unit === "imperial";
      const modeLbl = (m) => {
        if (!isImp) return m.label;
        const mph = (v) => Math.round(Number(v) * 0.621371);
        if (m.key === "city" && m.max_kmh != null) return `City (<${mph(m.max_kmh)} mph)`;
        if (m.key === "mixed" && m.min_kmh != null && m.max_kmh != null) return `Mixed (${mph(m.min_kmh)}–${mph(m.max_kmh)} mph)`;
        if (m.key === "highway" && m.min_kmh != null) return `Highway (≥${mph(m.min_kmh)} mph)`;
        return m.label;
      };
      chBox.innerHTML = modes.map((m) => `
        <div class="space-y-1 text-xs">
          <div class="flex justify-between tabular-nums">
            <span class="text-primary font-medium">${esc(modeLbl(m))}</span>
            <span class="text-muted">${m.pct}% · ${fmtDist(m.distance_km, 0)}${m.avg_kml ? ` · ${fmtEcon(m.avg_kml)}` : ""}</span>
          </div>
          <div class="range-bar-track"><div class="range-bar-fill" style="width:${Math.min(100, m.pct)}%;background:${m.key === "highway" ? "var(--ok)" : m.key === "mixed" ? "var(--accent)" : "var(--warn)"}"></div></div>
        </div>`).join("");
    }
  }

  const owBox = $("smOwnershipWatchBody");
  if (owBox) {
    const priv = isPrivacyMode();
    const tyreAlerts = sm.tyre_alerts || [];
    const dropAlerts = sm.mileage_drop_alerts || [];
    const mc = sm.monthly_comparison;
    const blocks = [];
    if (mc) {
      const spendDelta = mc.delta_spend_pct != null ? `${mc.delta_spend_pct >= 0 ? "+" : ""}${mc.delta_spend_pct}%` : "—";
      const distDelta = mc.delta_dist_pct != null ? `${mc.delta_dist_pct >= 0 ? "+" : ""}${mc.delta_dist_pct}%` : "—";
      blocks.push(`
        <div class="grid grid-cols-2 sm:grid-cols-4 gap-2 tabular-nums">
          <div class="card-subtle p-2.5"><div class="micro-label">This Month</div><strong class="text-primary">${fmtINR(mc.current_spend_inr)}</strong></div>
          <div class="card-subtle p-2.5"><div class="micro-label">Last Month</div><strong class="text-primary">${fmtINR(mc.prev_spend_inr)}</strong></div>
          <div class="card-subtle p-2.5"><div class="micro-label">Spend Delta</div><strong class="${(mc.delta_spend_pct ?? 0) > 15 ? "text-warn" : "text-primary"}">${esc(spendDelta)}</strong></div>
          <div class="card-subtle p-2.5"><div class="micro-label">Distance Delta</div><strong class="text-primary">${esc(distDelta)}</strong></div>
        </div>`);
    }
    if (tyreAlerts.length) {
      blocks.push(`<div class="space-y-1">${tyreAlerts.map((a) => `<button type="button" data-sm-go-tab="vault" class="w-full text-left flex items-center gap-2 rounded-lg p-1 -m-1 hover:bg-[var(--surface-2)] cursor-pointer"><span class="badge ${a.severity === "critical" ? "badge-danger" : "badge-warn"}">TYRE</span><span class="text-primary">${esc(a.message)}</span></button>`).join("")}</div>`);
    }
    if (dropAlerts.length) {
      blocks.push(`<div class="space-y-1">${dropAlerts.map((d) => `<button type="button" ${priv ? "" : `data-sm-fuel-q="${esc(d.name)}"`} class="w-full text-left flex items-center gap-2 rounded-lg p-1 -m-1 hover:bg-[var(--surface-2)] cursor-pointer"><span class="badge badge-warn">MILEAGE</span><span class="text-primary">${esc(priv ? "Fuel station" : d.name)}: ${fmtEcon(d.avg_kml)} (${d.delta_pct}% vs avg, ${d.cycles_measured} cycles)</span></button>`).join("")}</div>`);
    }
    if (!tyreAlerts.length && !dropAlerts.length) {
      blocks.push(`<div class="text-[11px] text-ok">All checked tyre pressures steady &amp; no pump/brand mileage drops detected.</div>`);
    }
    owBox.innerHTML = `<div class="space-y-2.5">${blocks.join("")}</div>`;
  }
}

// Sensitive/device flags (bluelink_remote_controls, hybrid_gps, external_location,
// sentry_telemetry, home_widget, app_lock, offsite_backups, ui_v2_ia) are intentionally
// excluded from 1-click presets so they always require explicit manual opt-in.
const PRESET_ESSENTIAL_ON = new Set([
  "smart_insights", "battery_forecast", "city_highway_split", "parking_note",
  "receipt_parser", "fastag_webhook", "costs_tab", "stations_tab",
  "emergency_card", "valet_guard", "service_brief", "report_center",
]);
const PRESET_ROAD_TRIP_ON = new Set([
  ...PRESET_ESSENTIAL_ON,
  "trip_planner", "trip_split", "route_planner", "highway_corridors", "trip_postcard",
]);
const PRESET_INDIA_PRO_ON = new Set([
  ...PRESET_ROAD_TRIP_ON,
  "toll_trip_match", "e20_breakeven", "bunk_trust_tags", "india_doc_presets",
  "service_checklist", "wash_care_counter", "seasonal_coach", "asc_bill_auditor",
  "fastag_wallet", "pump_blackbox", "resale_dossier", "arai_cab_gauge",
  "driving_streaks", "breakdown_mode",
]);
const PRESET_POWER_ON = new Set([
  ...PRESET_INDIA_PRO_ON,
  "geo_resilience", "air_quality_compare", "enhanced_routing", "receipt_ocr", "expo_push_alerts",
]);
const PRESET_MANAGED_KEYS = Array.from(PRESET_POWER_ON);
const buildPresetMap = (onSet) => Object.fromEntries(PRESET_MANAGED_KEYS.map((k) => [k, onSet.has(k)]));
const FLAG_PRESETS = {
  essential: buildPresetMap(PRESET_ESSENTIAL_ON),
  road_tripper: buildPresetMap(PRESET_ROAD_TRIP_ON),
  india_pro: buildPresetMap(PRESET_INDIA_PRO_ON),
  power_user: buildPresetMap(PRESET_POWER_ON),
};
const PRESET_LABELS = { essential: "Essential", road_tripper: "Road-Tripper", india_pro: "India Pro", power_user: "Power User" };

function detectActivePreset(flags) {
  for (const [name, map] of Object.entries(FLAG_PRESETS)) {
    if (PRESET_MANAGED_KEYS.every((k) => Boolean(flags[k]) === map[k])) return name;
  }
  return "custom";
}

export function renderFeaturesPanel(data, onApplyDashboard, showToast) {
  if (!data) return;
  const flags = data.feature_flags || {};
  applyFeatureFlags(flags);
  renderHomeSmartStrip(data);
  renderSmartExtras(data);

  const reg = data.feature_registry || [];
  const labelByKey = Object.fromEntries(reg.map((it) => [it.key, it.label]));
  const activePreset = detectActivePreset(flags);
  if ($("activePresetBadge")) {
    $("activePresetBadge").textContent = PRESET_LABELS[activePreset] || "Custom";
    $("activePresetBadge").className = `badge text-[9.5px]${activePreset === "custom" ? "" : " badge-ok"}`;
  }
  const presetBtns = Array.from(document.querySelectorAll("[data-flag-preset]"));
  presetBtns.forEach((btn) => {
    const isAct = btn.dataset.flagPreset === activePreset;
    btn.classList.toggle("active", isAct);
    btn.setAttribute("aria-pressed", String(isAct));
    btn.onclick = async () => {
      const name = btn.dataset.flagPreset;
      const preset = FLAG_PRESETS[name];
      if (!preset) return;
      if (state.data?.demo_mode) {
        return showToast("Exit Demo Mode to apply live feature presets.", "info");
      }
      const curFlags = state.data?.feature_flags || {};
      const toEnable = PRESET_MANAGED_KEYS.filter((k) => preset[k] && !curFlags[k]);
      const toDisable = PRESET_MANAGED_KEYS.filter((k) => !preset[k] && curFlags[k]);
      if (!toEnable.length && !toDisable.length) {
        return showToast(`Already using ${PRESET_LABELS[name] || name} preset.`, "info");
      }
      if (toDisable.length > 0 || name === "power_user") {
        const lines = [];
        if (toEnable.length) lines.push(`Enable (${toEnable.length}): ${toEnable.slice(0, 6).map((k) => labelByKey[k] || k).join(", ")}${toEnable.length > 6 ? ` +${toEnable.length - 6} more` : ""}.`);
        if (toDisable.length) lines.push(`Disable (${toDisable.length}): ${toDisable.slice(0, 6).map((k) => labelByKey[k] || k).join(", ")}${toDisable.length > 6 ? ` +${toDisable.length - 6} more` : ""}.`);
        if (name === "power_user") lines.push("Sensitive flags (Remote Car Controls, Optional phone trips, Online maps) stay manual opt-in below.");
        const ok = await confirmDialog({
          title: `Apply ${PRESET_LABELS[name] || name} preset?`,
          body: lines.join(" "),
          confirmText: `Apply ${PRESET_LABELS[name] || name}`,
          cancelText: "Cancel",
          destructive: toDisable.length > 0,
        });
        if (!ok) return;
      }
      presetBtns.forEach((b) => { b.disabled = true; });
      try {
        const r = await fetch("/api/features", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ flags: preset }),
        });
        if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
        const j = await r.json().catch(() => ({}));
        if (r.ok && j.dashboard) {
          onApplyDashboard(j.dashboard);
          showToast(`Applied ${PRESET_LABELS[name] || name} preset (+${toEnable.length} / −${toDisable.length}). Layout & sensitive flags unchanged.`, "success");
        } else {
          showToast(j.error || `Could not apply preset (HTTP ${r.status}).`, "danger");
        }
      } catch {
        showToast("Network error while applying preset.", "danger");
      } finally {
        presetBtns.forEach((b) => { b.disabled = false; });
      }
    };
  });

  // Feature Flags toggle grid
  const flagHost = $("featureFlagsList");
  let localUiOv = null;
  try { const v = localStorage.getItem("venue_ui_mode"); if (v === "v2" || v === "classic") localUiOv = v; } catch {}
  const intStat = data.integration_status || {};
  const integrationBadge = (key) => {
    const map = {
      geo_resilience: intStat.geoapify ? ["Geoapify Ready", "badge-ok"] : intStat.locationiq ? ["LocationIQ Ready", "badge-ok"] : ["Zero-key Mirrors", "badge-ok"],
      air_quality_compare: ["Zero-key Ready", "badge-ok"],
      enhanced_routing: intStat.ors ? ["ORS Free Ready", "badge-ok"] : ["OSRM Zero-Key", "badge-ok"],
      receipt_ocr: intStat.gemini_ocr ? ["Gemini Ready", "badge-ok"] : intStat.ocr_space ? ["OCR.space Ready", "badge-ok"] : ["Needs API Key", "badge-warn"],
      ai_assistant: intStat.gemini_ai ? [([intStat.groq_ai ? "Groq" : null, intStat.openrouter_ai ? "OpenRouter" : null].filter(Boolean).length ? `Multi-AI Ready` : "Gemini Ready"), "badge-ok"] : ["Needs API Key", "badge-warn"],
      expo_push_alerts: intStat.expo_push_tokens ? ["Device Registered", "badge-ok"] : ["Zero-key Relay", "badge-ok"],
      sentry_telemetry: (intStat.sentry_dsn && intStat.sentry_sdk) ? ["Sentry Ready", "badge-ok"] : ["Needs DSN/SDK", "badge-warn"],
    };
    const hit = map[key];
    return hit ? `<span class="badge ${hit[1]} text-[9.5px]">${esc(hit[0])}</span>` : "";
  };
  if (flagHost && reg.length) {
    const enabledCnt = reg.filter((it) => it.enabled).length;
    if ($("featCountBadge")) $("featCountBadge").textContent = `${enabledCnt} / ${reg.length} enabled`;
    const fq = ($("featSearchInput")?.value || "").trim().toLowerCase();
    const visibleReg = fq ? reg.filter((it) => `${it.label} ${it.description} ${it.group} ${it.key}`.toLowerCase().includes(fq)) : reg;
    const groups = {};
    visibleReg.forEach((it) => { (groups[it.group] = groups[it.group] || []).push(it); });
    flagHost.innerHTML = Object.keys(groups).length ? Object.entries(groups).map(([grp, items]) => `
      <div class="card p-4 space-y-2.5">
        <div class="micro-label">${esc(grp)}</div>
        <div class="divide-y" style="border-color:var(--border)">
          ${items.map((it) => `
            <label class="flex items-start justify-between gap-3 py-2.5 cursor-pointer">
              <div class="min-w-0">
                <div class="text-xs font-semibold text-primary flex flex-wrap items-center gap-2">
                  <span>${esc(it.label)}</span>
                  <span class="badge text-[9.5px]">${esc(it.applies_to)}</span>
                  ${integrationBadge(it.key)}
                </div>
                <div class="text-[11px] text-muted mt-0.5 leading-snug">${esc(it.description)}</div>
                ${it.key === "ui_v2_ia" && localUiOv ? `<div class="v2-override-hint">Local override (${esc(localUiOv === "v2" ? "Simplified v2" : "Classic")}) is active on this browser — choose Follow Flag in Settings → Account to sync this toggle.</div>` : ""}
              </div>
              <input type="checkbox" data-toggle-flag="${esc(it.key)}" ${it.enabled ? "checked" : ""} class="mt-0.5 shrink-0" style="width:16px;height:16px;accent-color:var(--accent)" />
            </label>`).join("")}
        </div>
      </div>`).join("") : '<div class="card p-6 text-center text-xs text-muted lg:col-span-2">No feature flags match your search.</div>';

    flagHost.querySelectorAll("[data-toggle-flag]").forEach((cb) => {
      cb.onchange = async () => {
        const key = cb.dataset.toggleFlag;
        const enabled = cb.checked;
        if (state.data?.demo_mode) {
          cb.checked = !enabled;
          return showToast("Exit Demo Mode to modify live feature flags.", "info");
        }
        cb.disabled = true;
        try {
          const r = await fetch("/api/features", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ key, enabled }),
          });
          if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
          const j = await r.json().catch(() => ({}));
          if (r.ok && j.dashboard) {
            onApplyDashboard(j.dashboard);
            showToast(`${enabled ? "Enabled" : "Disabled"} ${key.replace(/_/g, " ")} (Web + Mobile synced).`, "success");
          } else {
            cb.checked = !enabled;
            showToast(j.error || `Could not update flag (HTTP ${r.status}).`, "danger");
          }
        } catch {
          cb.checked = !enabled;
          showToast("Network error while updating flag.", "danger");
        } finally {
          cb.disabled = false;
        }
      };
    });
  }

  // Valet state
  const vm = data.valet_mode || {};
  if ($("valetStatusBadge")) {
    $("valetStatusBadge").textContent = vm.enabled ? vm.gps_state || "Checking GPS" : "OFF";
    $("valetStatusBadge").className = `badge ${vm.enabled ? "badge-warn" : ""}`;
  }
  if ($("valetToggleBtn")) $("valetToggleBtn").textContent = vm.enabled ? "Turn Valet Guard OFF" : "Enable Valet Guard";
  if ($("valetSpeedCap") && !document.activeElement?.isEqualNode($("valetSpeedCap"))) $("valetSpeedCap").value = vm.max_speed_kmh ?? 60;
  if ($("valetRadiusM") && !document.activeElement?.isEqualNode($("valetRadiusM"))) $("valetRadiusM").value = vm.radius_m ?? 500;
  if ($("valetMeta")) {
    $("valetMeta").textContent = vm.enabled
      ? `Started ${vm.started_at || ""} · Max ${fmtSpeed(vm.max_seen_speed ?? 0)} · Driven ${fmtDist(vm.distance_driven_km ?? 0, 1)} · ${(vm.alerts || []).length} alert(s)`
      : "Turn ON before handing keys to a valet or Hyundai service center (0 extra car wakes).";
  }

  // Parking note form
  const priv = isPrivacyMode();
  const pn = data.parking_note || {};
  if (pn && $("parkPillarInput") && document.activeElement !== $("parkPillarInput") && document.activeElement !== $("parkNoteInput")) {
    $("parkPillarInput").value = priv ? "" : (pn.pillar || "");
    $("parkNoteInput").value = priv ? "" : (pn.note || "");
    $("parkPillarInput").placeholder = priv ? "Hidden in Privacy Mode" : "e.g. B2 · Pillar 14";
    $("parkNoteInput").placeholder = priv ? "Hidden in Privacy Mode" : "Near lift / mall wing…";
  }
  if ($("parkTimerMeta")) {
    $("parkTimerMeta").textContent = pn?.timer_ends_at ? formatTimerLeft(pn.timer_ends_at) : "No active meter timer";
  }

  // Emergency Card form
  const em = data.emergency_card || {};
  const mapEm = {
    emRsaPhone: "rsa_phone",
    emInsurerName: "insurer_name",
    emInsurerPhone: "insurer_phone",
    emPolicyNo: "policy_number",
    emTowingPhone: "towing_phone",
    emIceName: "ice_name",
    emIcePhone: "ice_phone",
    emBloodGroup: "blood_group",
  };
  Object.entries(mapEm).forEach(([id, field]) => {
    const el = $(id);
    if (el && document.activeElement !== el) {
      el.value = priv ? "" : (em[field] || "");
      el.disabled = priv;
    }
  });
  const callStrip = $("emCallStrip");
  if (callStrip) {
    if (priv) {
      callStrip.innerHTML = "";
    } else {
      const telLinks = [
        ["Call RSA", em.rsa_phone],
        ["Call Insurer", em.insurer_phone],
        ["Call Towing", em.towing_phone],
        ["Call ICE", em.ice_phone],
      ].filter(([, num]) => String(num || "").replace(/[^\d+]/g, "").length >= 3);
      callStrip.innerHTML = telLinks.map(([lbl, num]) => {
        const clean = String(num).replace(/[^\d+]/g, "");
        return `<a href="tel:${esc(clean)}" class="btn btn-sm">${esc(lbl)}</a>`;
      }).join("");
    }
  }

  // FASTag webhook status
  if ($("fastagStatusBadge")) {
    $("fastagStatusBadge").textContent = data.fastag_webhook?.configured ? "KEY READY" : "NOT SET";
    $("fastagStatusBadge").className = `badge ${data.fastag_webhook?.configured ? "badge-ok" : ""}`;
  }
  if (isPrivacyMode() && $("fastagUrlOut")) {
    $("fastagUrlOut").value = "";
    $("fastagUrlOut").placeholder = "Hidden in Privacy Mode";
  } else if (data.fastag_webhook?.configured && !$("fastagUrlOut")?.value) {
    void loadFastagWebhookUrl();
  }

  // Ownership depreciation inputs
  const ov = data.ownership_value || {};
  if ($("ovPurchase") && document.activeElement !== $("ovPurchase")) $("ovPurchase").value = ov.purchase_price_inr || "";
  if ($("ovResale") && document.activeElement !== $("ovResale")) $("ovResale").value = ov.current_value_inr || "";
}

export function wireFeaturesEvents(onApplyDashboard, showToast) {
  $("featSearchInput")?.addEventListener("input", () => renderFeaturesPanel(state.data, onApplyDashboard, showToast));
  // Segmented sub-tabs on Feature Flags page
  document.querySelectorAll("[data-feat-sub]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sub = btn.dataset.featSub;
      document.querySelectorAll("[data-feat-sub]").forEach((b) => {
        const act = b.dataset.featSub === sub;
        b.classList.toggle("active", act);
        b.setAttribute("aria-pressed", String(act));
      });
      ["flags", "tools", "safety", "automations"].forEach((s) => $(`featSub-${s}`)?.classList.toggle("hidden", s !== sub));
      if (sub === "automations") void loadFastagWebhookUrl();
    });
  });

  const setFuelGradeSafe = (grade) => {
    const sel = $("refuelType");
    if (!sel || !grade) return;
    sel.querySelectorAll("[data-custom-grade]").forEach((o) => o.remove());
    const val = String(grade).trim();
    if (!val) return;
    if (!Array.from(sel.options).some((o) => o.value === val)) {
      const opt = document.createElement("option");
      opt.value = val;
      opt.textContent = val;
      opt.dataset.customGrade = "1";
      sel.appendChild(opt);
    }
    sel.value = val;
    sel.classList.add("pump-autofilled");
  };
  // Snapshot the editor before either asynchronous receipt request.
  const receiptGuard = () => {
    const form = $("refuelForm");
    const photo = $("refuelPhotoInput")?.files?.[0];
    const snapshot = () => JSON.stringify([form.dataset.session, $("receiptTextInput")?.value,
      ...Array.from(form.elements, el => [el.value, el.checked])]);
    const before = snapshot();
    return () => !$("refuelModal").classList.contains("hidden") &&
      !document.documentElement.classList.contains("location-private") &&
      photo === $("refuelPhotoInput")?.files?.[0] && before === snapshot();
  };
  const applyParsedReceipt = (p) => {
    const mark = (id, v) => {
      const el = $(id);
      if (!el || v == null || v === "") return false;
      el.value = v;
      el.classList.add("pump-autofilled");
      el.addEventListener("input", () => el.classList.remove("pump-autofilled"), { once: true });
      return true;
    };
    mark("refuelCost", p.cost_inr);
    mark("refuelLiters", p.liters_actual);
    mark("refuelPrice", p.price_per_l);
    let touchedHidden = false;
    if (mark("refuelOdo", p.odometer_km)) touchedHidden = true;
    if (mark("refuelStation", p.station)) touchedHidden = true;
    if (p.price_per_l != null) touchedHidden = true;
    if (p.fuel_type) setFuelGradeSafe(p.fuel_type);
    if (p.event_time) {
      const norm = String(p.event_time).replace("T", " ").slice(0, 16);
      if (mark("refuelTime", norm)) touchedHidden = true;
    }
    if (touchedHidden) {
      const det = $("refuelMoreDetails") || $("refuelOdo")?.closest("details");
      if (det) det.open = true;
    }
    // Recalculate live efficiency WITHOUT overwriting an explicitly scanned price_per_l
    if (p.price_per_l == null) $("refuelCost")?.dispatchEvent(new Event("input"));
    else window.dispatchEvent(new CustomEvent("venue-refuel-eff"));
  };

  // Receipt Photo OCR (feature-flagged: receipt_ocr; shares unified #refuelPhotoInput; never auto-saves)
  $("receiptOcrBtn")?.addEventListener("click", async () => {
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to scan real receipts.", "info");
    const file = $("refuelPhotoInput")?.files?.[0];
    if (!file) return showToast("Choose a petrol bill photo first.", "warning");
    if (!/^image\//i.test(file.type || "")) return showToast("OCR requires an image (JPG, PNG, or WebP).", "warning");
    const btn = $("receiptOcrBtn");
    if (btn) btn.disabled = true;
    const current = receiptGuard();
    try {
      const fd = new FormData();
      fd.append("file", file);
      const r = await fetch("/api/receipt/ocr", { method: "POST", body: fd });
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (!r.ok || !j.parsed) return showToast(j.error || "OCR could not read receipt.", "warning");
      if (!current()) return showToast("Receipt paused. Review your edits and privacy settings before retrying.", "warning");
      applyParsedReceipt(j.parsed);
      showToast(`Scanned ${j.fields_found} field(s) via ${j.source} (${j.confidence}). Review highlighted fields!`, "success");
    } catch {
      showToast("Network error while scanning receipt photo.", "danger");
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  // Outside AQI vs Cabin PM2.5 (feature-flagged: air_quality_compare + external_location)
  $("refreshAqiBtn")?.addEventListener("click", async () => {
    if (state.data?.demo_mode) return showToast("Exit Demo Mode for live AQI lookup.", "info");
    if (isPrivacyMode()) return showToast("Location hidden in privacy mode.", "info");
    const btn = $("refreshAqiBtn");
    const box = $("smAirQualityBody");
    try { aqiAbort?.abort(); } catch {}
    const ctrl = new AbortController();
    aqiAbort = ctrl;
    if (btn) btn.disabled = true;
    if (box) box.textContent = "Checking outdoor air quality…";
    try {
      const r = await fetch("/api/air-quality", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}", signal: ctrl.signal });
      if (ctrl.signal.aborted || isPrivacyMode()) return;
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (ctrl.signal.aborted || isPrivacyMode()) return;
      if (!r.ok) {
        if (box) box.textContent = j.error || "AQI check failed.";
        return showToast(j.error || "AQI lookup failed.", "warning");
      }
      const badgeCls = (j.us_aqi ?? 0) <= 50 ? "badge-ok" : (j.us_aqi ?? 0) <= 100 ? "badge-accent" : "badge-warn";
      const deltaTxt = j.filter_reduction_pct != null ? `Cabin filter delta: ${j.filter_reduction_pct >= 0 ? `-${j.filter_reduction_pct}%` : `+${Math.abs(j.filter_reduction_pct)}%`}` : "Cabin PM2.5 reading pending";
      const ts = new Date().toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false });
      if (box) {
        box.innerHTML = `
          <div class="flex items-baseline justify-between gap-2">
            <div class="hero-num text-[24px] text-primary">AQI ${esc(j.us_aqi ?? "—")}</div>
            <span class="badge ${badgeCls}">${esc(j.category || "Unknown")}</span>
          </div>
          <div class="text-xs text-muted mt-1.5 tabular-nums">Out PM2.5: ${esc(j.pm2_5 ?? "—")} µg/m³ · PM10: ${esc(j.pm10 ?? "—")} · Cabin: ${esc(j.cabin_pm2_5 ?? "—")} µg/m³</div>
          <div class="text-[11px] text-muted mt-1 tabular-nums">${esc(deltaTxt)} · Open-Meteo · Checked ${ts} IST</div>`;
      }
    } catch (err) {
      if (err?.name === "AbortError") return;
      if (box) box.textContent = "Network error while checking AQI.";
    } finally {
      if (aqiAbort === ctrl) aqiAbort = null;
      if (btn) btn.disabled = false;
    }
  });

  // Receipt / UPI Quick Text Parser inside Refuel Modal
  $("parseReceiptBtn")?.addEventListener("click", async () => {
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to parse live SMS receipts.", "info");
    const txt = ($("receiptTextInput")?.value || "").trim();
    if (!txt) return showToast("Paste a fuel receipt or UPI SMS first.", "warning");
    const btn = $("parseReceiptBtn");
    if (btn?.disabled) return;
    if (btn) btn.disabled = true;
    const current = receiptGuard();
    try {
      const r = await fetch("/api/receipt/parse", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: txt }),
      });
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (!r.ok || !j.parsed) return showToast(j.error || "Could not parse text.", "danger");
      if (!current()) return showToast("Receipt paused. Review your edits and privacy settings before retrying.", "warning");
      applyParsedReceipt(j.parsed);
      showToast(`Parsed ${j.fields_found} field(s) (${j.confidence} confidence). Review highlighted fields!`, "success");
    } catch {
      showToast("Network error while parsing receipt text.", "danger");
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  // Valet Guard toggle
  $("valetToggleBtn")?.addEventListener("click", async () => {
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to toggle Valet Guard.", "info");
    const btn = $("valetToggleBtn");
    if (btn?.disabled) return;
    const currentlyOn = Boolean(state.data?.valet_mode?.enabled);
    const maxSpeed = Number($("valetSpeedCap")?.value || 60);
    const radiusM = Number($("valetRadiusM")?.value || 500);
    if (!Number.isFinite(maxSpeed) || maxSpeed < 10 || maxSpeed > 200) {
      $("valetSpeedCap")?.setAttribute("aria-invalid", "true");
      return showToast("Valet speed cap must be between 10 and 200 km/h.", "warning");
    }
    $("valetSpeedCap")?.removeAttribute("aria-invalid");
    if (!Number.isFinite(radiusM) || radiusM < 50 || radiusM > 5000) {
      $("valetRadiusM")?.setAttribute("aria-invalid", "true");
      return showToast("Valet radius must be between 50 and 5000 m.", "warning");
    }
    $("valetRadiusM")?.removeAttribute("aria-invalid");
    if (btn) btn.disabled = true;
    try {
      const r = await fetch("/api/valet", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled: !currentlyOn,
          max_speed_kmh: maxSpeed,
          radius_m: radiusM,
        }),
      });
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) {
        onApplyDashboard(j.dashboard);
        showToast(!currentlyOn ? "Valet Guard enabled." : "Valet Guard turned off.", "success");
      } else {
        showToast(j.error || `Valet update failed (HTTP ${r.status}).`, "danger");
      }
    } catch {
      showToast("Network error while updating Valet Guard.", "danger");
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  // Parking note + meter timer
  let parkSaving = false;
  const setParkButtonsDisabled = (dis) => {
    if ($("saveParkNoteBtn")) $("saveParkNoteBtn").disabled = dis;
    document.querySelectorAll("[data-park-timer]").forEach((b) => { b.disabled = dis; });
  };
  const savePark = async (timerMin = 0) => {
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to save parking note.", "info");
    if (isPrivacyMode()) return showToast("Exit Privacy Mode to edit parking note.", "info");
    if (parkSaving) return;
    parkSaving = true;
    setParkButtonsDisabled(true);
    const body = {
      pillar: ($("parkPillarInput")?.value || "").trim(),
      note: ($("parkNoteInput")?.value || "").trim(),
      timer_min: timerMin,
    };
    try {
      const r = await fetch("/api/parking-note", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) {
        onApplyDashboard(j.dashboard);
        showToast(timerMin > 0 ? `Parking spot saved with ${timerMin / 60}h timer.` : "Parking spot saved.", "success");
      } else {
        showToast(j.error || `Could not save parking note (HTTP ${r.status}).`, "danger");
      }
    } catch {
      showToast("Network error while saving parking note.", "danger");
    } finally {
      parkSaving = false;
      setParkButtonsDisabled(false);
    }
  };
  $("saveParkNoteBtn")?.addEventListener("click", () => savePark(0));
  document.querySelectorAll("[data-park-timer]").forEach((b) => {
    b.addEventListener("click", () => savePark(Number(b.dataset.parkTimer)));
  });
  $("clearParkNoteBtn")?.addEventListener("click", async () => {
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to clear parking note.", "info");
    const btn = $("clearParkNoteBtn");
    if (btn?.disabled) return;
    if (btn) btn.disabled = true;
    try {
      const r = await fetch("/api/parking-note", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ clear: true }) });
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) {
        if ($("parkPillarInput")) $("parkPillarInput").value = "";
        if ($("parkNoteInput")) $("parkNoteInput").value = "";
        onApplyDashboard(j.dashboard);
        showToast("Parking note cleared.", "info");
      } else {
        showToast(j.error || `Could not clear parking note (HTTP ${r.status}).`, "danger");
      }
    } catch {
      showToast("Network error while clearing parking note.", "danger");
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  for (const id of ["tagValue", "tagSnippet"]) {
    $(id)?.addEventListener("click", async () => {
      if (state.data?.demo_mode) return showToast("Exit demo mode first.", "info");
      try {
        const response = await fetch("/api/webhooks/fastag/config", {cache:"no-store"});
        if (response.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
        const { key } = await response.json();
        if (!response.ok || !key) return showToast("Generate a key first.", "warning");
        await navigator.clipboard.writeText(id === "tagValue" ? key : "X-Fastag-Key: " + key);
        showToast("Copied privately. Paste into request headers.", "success");
      } catch { showToast("Check clipboard access and try again.", "warning"); }
    });
  }
  // FASTag webhook key, copy & test
  $("fastagRotateKeyBtn")?.addEventListener("click", async () => {
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to rotate FASTag webhook key.", "info");
    const btn = $("fastagRotateKeyBtn");
    if (btn?.disabled) return;
    if (btn) btn.disabled = true;
    try {
      const r = await fetch("/api/webhooks/fastag/rotate-key", { method: "POST" });
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok) {
        fastagUrlLoaded = true;
        if ($("fastagUrlOut")) $("fastagUrlOut").value = j.webhook_url || "";
        if ($("fastagStatusBadge")) { $("fastagStatusBadge").textContent = "KEY READY"; $("fastagStatusBadge").className = "badge badge-ok"; }
        showToast("New key set — send it via X-Fastag-Key header (never in URL).", "success");
      } else {
        showToast(j.error || "Could not generate key.", "danger");
      }
    } catch {
      showToast("Network error while rotating FASTag key.", "danger");
    } finally {
      if (btn) btn.disabled = false;
    }
  });
  $("fastagCopyUrlBtn")?.addEventListener("click", async () => {
    const url = ($("fastagUrlOut")?.value || "").trim();
    if (!url) return showToast("Generate a webhook key first.", "warning");
    try {
      await navigator.clipboard.writeText(url);
      showToast("FASTag webhook URL copied!", "success");
    } catch {
      showToast("Select the URL field to copy manually.", "warning");
    }
  });
  $("fastagTestBtn")?.addEventListener("click", async () => {
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to test FASTag webhook.", "info");
    const txt = ($("fastagSampleSms")?.value || "").trim();
    if (!txt) return showToast("Paste a sample FASTag debit SMS first.", "warning");
    const btn = $("fastagTestBtn");
    if (btn?.disabled) return;
    if (btn) btn.disabled = true;
    try {
      const headers = { "Content-Type": "application/json" };
      const cfgResp = await fetch("/api/webhooks/fastag/config", { cache: "no-store" });
      if (cfgResp.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      if (cfgResp.ok) {
        const cfg = await cfgResp.json().catch(() => ({}));
        if (cfg.key) headers["X-Fastag-Key"] = cfg.key;
      }
      const r = await fetch("/api/webhooks/fastag", {
        method: "POST",
        headers,
        body: JSON.stringify({ text: txt }),
      });
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok) {
        showToast(j.saved ? `Logged ${fmtINR(j.parsed?.amount)} (${j.parsed?.plaza})!` : (j.duplicate ? "Duplicate SMS skipped." : (j.reason || "Not a toll debit.")), j.saved ? "success" : "info");
        if (j.saved) {
          const vidQs = state.vehicleId ? `&vehicle_id=${encodeURIComponent(state.vehicleId)}` : "";
          const dashR = await fetch(`/api/dashboard?limit=300${vidQs}`);
          if (dashR.ok) onApplyDashboard(await dashR.json());
        }
      } else showToast(j.error || "Webhook test failed.", "danger");
    } catch {
      showToast("Network error while testing FASTag webhook.", "danger");
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  // Pre-Trip Range Planner
  const renderTripPlanCard = (p) => {
    const badgeCls = p.verdict === "go" ? "badge-ok" : p.verdict === "top_up" ? "badge-warn" : "badge-danger";
    const box = $("tripPlanResult");
    if (!box) return;
    box.innerHTML = `
      <div class="card-subtle p-3.5 space-y-2 text-xs">
        <div class="flex flex-wrap justify-between items-center gap-2">
          <span class="badge ${badgeCls}">${esc(p.verdict_label)}</span>
          <span class="text-muted tabular-nums">${fmtDist(p.total_km, 1)} @ ${fmtEcon(p.avg_kml_used)}</span>
        </div>
        <div class="grid grid-cols-3 gap-2 tabular-nums">
          <div><div class="text-[10px] text-muted uppercase">Fuel Needed</div><strong class="text-primary">${fmtVol(p.liters_needed, 1)}</strong></div>
          <div><div class="text-[10px] text-muted uppercase">Est. Cost</div><strong class="text-primary">${fmtINR(p.est_cost_inr)}</strong></div>
          <div><div class="text-[10px] text-muted uppercase">Arrival Left</div><strong class="text-primary">${fmtVol(p.arrival_fuel_l, 1)} (${p.arrival_fuel_pct}%)</strong></div>
        </div>
        <button type="button" id="copyTripPlanBtn" class="btn btn-sm">Copy Summary</button>
      </div>`;
    $("copyTripPlanBtn")?.addEventListener("click", async () => {
      const txt = `Trip Plan: ${fmtDist(p.total_km, 1)} · ${p.verdict_label} · Fuel ${fmtVol(p.liters_needed, 1)} (${fmtINR(p.est_cost_inr)}) · Arrival ${fmtVol(p.arrival_fuel_l, 1)} (${p.arrival_fuel_pct}%)`;
      try { await navigator.clipboard.writeText(txt); showToast("Trip plan copied.", "success"); }
      catch { showToast("Copy failed.", "warning"); }
    });
  };
  $("runTripPlanBtn")?.addEventListener("click", async () => {
    const dist = Number($("planDistKm")?.value || 0);
    if (!dist || dist <= 0) return showToast("Enter trip distance in km.", "warning");
    const roundTrip = Boolean($("planRoundTrip")?.checked);
    const bufferPct = Math.max(0, Math.min(60, Number($("planBufferPct")?.value || 15)));
    if (state.data?.demo_mode) {
      return renderTripPlanCard(computeDemoTripPlan(dist, roundTrip, bufferPct));
    }
    const btn = $("runTripPlanBtn");
    try { tripPlanAbort?.abort(); } catch {}
    const ctrl = new AbortController();
    tripPlanAbort = ctrl;
    if (btn) btn.disabled = true;
    try {
      const r = await fetch("/api/trip-planner", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: ctrl.signal,
        body: JSON.stringify({
          vehicle_id: state.vehicleId || undefined,
          distance_km: dist,
          round_trip: roundTrip,
          buffer_pct: bufferPct,
        }),
      });
      if (ctrl.signal.aborted) return;
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (ctrl.signal.aborted) return;
      if (!r.ok || !j.plan) return showToast(j.error || "Planner failed.", "danger");
      renderTripPlanCard(j.plan);
    } catch (err) {
      if (err?.name === "AbortError") return;
      showToast("Network error while calculating trip plan.", "danger");
    } finally {
      if (tripPlanAbort === ctrl) tripPlanAbort = null;
      if (btn) btn.disabled = false;
    }
  });

  $("splitStart")?.addEventListener("change", () => {
    if ($("splitEnd")) $("splitEnd").min = $("splitStart").value || "";
  });
  const renderSplitCard = (sp) => {
    if (!$("splitResult")) return;
    $("splitResult").innerHTML = `
      <div class="card-subtle p-3.5 space-y-2 text-xs">
        <div class="flex justify-between items-center"><strong class="text-primary text-sm">${fmtINR(sp.per_person_inr)} / person</strong><span class="badge badge-ok tabular-nums">Total ${fmtINR(sp.total_inr)}</span></div>
        <pre class="whitespace-pre-wrap text-[11px] text-secondary p-2 rounded" style="background:var(--input-bg)">${esc(sp.share_text)}</pre>
        <button type="button" id="copySplitBtn" class="btn btn-sm btn-primary">Copy WhatsApp Text</button>
      </div>`;
    $("copySplitBtn")?.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(sp.share_text); showToast("Copied split summary!", "success"); }
      catch { showToast("Copy failed — select text above.", "warning"); }
    });
  };
  // Road-Trip Cost Split
  $("runSplitBtn")?.addEventListener("click", async () => {
    const startDate = $("splitStart")?.value || "";
    const endDate = $("splitEnd")?.value || "";
    if (startDate && endDate && startDate > endDate) {
      return showToast("Start date must be on or before end date.", "warning");
    }
    const people = Math.max(1, Math.min(20, Math.round(Number($("splitPeople")?.value || 2))));
    const dist = Math.max(0, Number($("splitDistKm")?.value || 0));
    const tolls = Math.max(0, Number($("splitTolls")?.value || 0));
    const title = ($("splitTitle")?.value || "Road Trip").trim() || "Road Trip";
    if (state.data?.demo_mode) {
      const fStats = state.data?.fuelio?.stats || {};
      const avgKml = Number(fStats.weighted_avg_kml || 10.5);
      const lastPrice = Number(fStats.last_fuel_price || 102);
      const estFuelCost = dist > 0 ? (dist / Math.max(1, avgKml)) * lastPrice : 0;
      const total = estFuelCost + tolls;
      const perPerson = total / people;
      const share_text = `${title} (Demo Split)\nFuel est.: ${fmtINR(estFuelCost)}\nTolls: ${fmtINR(tolls)}\nTotal: ${fmtINR(total)}\nSplit (${people}): ${fmtINR(perPerson)} each`;
      return renderSplitCard({ per_person_inr: perPerson, total_inr: total, share_text });
    }
    const btn = $("runSplitBtn");
    try { splitAbort?.abort(); } catch {}
    const ctrl = new AbortController();
    splitAbort = ctrl;
    if (btn) btn.disabled = true;
    try {
      const r = await fetch("/api/trips/split", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: ctrl.signal,
        body: JSON.stringify({
          vehicle_id: state.vehicleId || undefined,
          title,
          people,
          start_date: startDate,
          end_date: endDate,
          distance_km: dist,
          extra_tolls_inr: tolls,
          fuel_mode: $("splitMode")?.value || "auto",
        }),
      });
      if (ctrl.signal.aborted) return;
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (ctrl.signal.aborted) return;
      if (!r.ok || !j.split) return showToast(j.error || "Split failed.", "danger");
      renderSplitCard(j.split);
    } catch (err) {
      if (err?.name === "AbortError") return;
      showToast("Network error while calculating split.", "danger");
    } finally {
      if (splitAbort === ctrl) splitAbort = null;
      if (btn) btn.disabled = false;
    }
  });

  // Emergency Card Save
  $("emergencyCardForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to save your Emergency Card.", "info");
    if (isPrivacyMode()) return showToast("Exit Privacy Mode to edit Emergency Card.", "info");
    const submitBtn = e.submitter || $("emergencyCardForm").querySelector("button[type='submit']");
    if (submitBtn?.disabled) return;
    if (submitBtn) submitBtn.disabled = true;
    const body = {
      rsa_name: "Hyundai Road Side Assistance",
      rsa_phone: $("emRsaPhone")?.value || "",
      insurer_name: $("emInsurerName")?.value || "",
      insurer_phone: $("emInsurerPhone")?.value || "",
      policy_number: $("emPolicyNo")?.value || "",
      towing_phone: $("emTowingPhone")?.value || "",
      ice_name: $("emIceName")?.value || "",
      ice_phone: $("emIcePhone")?.value || "",
      blood_group: $("emBloodGroup")?.value || "",
    };
    try {
      const r = await fetch("/api/emergency-card", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) {
        onApplyDashboard(j.dashboard);
        showToast("Emergency Card saved.", "success");
      } else {
        showToast(j.error || `Save failed (HTTP ${r.status}).`, "danger");
      }
    } catch {
      showToast("Network error while saving Emergency Card.", "danger");
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  // Save Ownership Purchase / Resale Value for TCO Depreciation Report
  $("saveOvBtn")?.addEventListener("click", async () => {
    if (state.data?.demo_mode) return showToast("Exit Demo Mode to save ownership values.", "info");
    const btn = $("saveOvBtn");
    if (btn?.disabled) return;
    const purchase = Number($("ovPurchase")?.value || 0);
    const resale = Number($("ovResale")?.value || 0);
    if (!Number.isFinite(purchase) || !Number.isFinite(resale) || purchase < 0 || resale < 0) {
      return showToast("Enter valid non-negative rupee amounts.", "warning");
    }
    if (btn) btn.disabled = true;
    try {
      const r = await fetch("/api/ownership-value", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ purchase_price_inr: purchase, current_value_inr: resale }),
      });
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) {
        onApplyDashboard(j.dashboard);
        showToast("Saved purchase & resale values for TCO report.", "success");
      } else {
        showToast(j.error || `Save failed (HTTP ${r.status}).`, "danger");
      }
    } catch {
      showToast("Network error while saving values.", "danger");
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  // Report Center PDF launcher
  document.querySelectorAll("[data-gen-rpt]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (state.data?.demo_mode) return;
      const kind = btn.dataset.genRpt;
      const start = $("rptStart")?.value || "";
      const end = $("rptEnd")?.value || "";
      if (start && end && start > end) {
        return showToast("Start date must be before end date.", "warning");
      }
      const qs = new URLSearchParams();
      if (start) qs.set("start", start);
      if (end) qs.set("end", end);
      if (state.vehicleId) qs.set("vehicle_id", state.vehicleId);
      if (kind === "sellers" && $("rptIncludePlate")?.checked) qs.set("include_plate", "1");
      const url = `/api/reports/generate/${encodeURIComponent(kind)}${qs.toString() ? `?${qs.toString()}` : ""}`;
      window.open(url, "_blank", "noopener");
    });
  });

  // A → B Route Planner & Stations on Route
  $("rpSwapBtn")?.addEventListener("click", () => {
    const o = $("rpOrigin");
    const d = $("rpDest");
    if (!o || !d) return;
    const tmp = o.value;
    o.value = d.value;
    d.value = tmp;
  });
  renderRecentRouteChips();
  $("runRoutePlanBtn")?.addEventListener("click", async () => {
    if (state.data?.demo_mode) return showToast("Exit Demo Mode for live OSM/OSRM route planning.", "info");
    if (isPrivacyMode()) return showToast("Location hidden in privacy mode", "info");
    if (state.data?.feature_flags?.external_location === false) {
      return showToast("Enable 'Online maps & place names' in Feature Flags first.", "warning");
    }
    const dest = ($("rpDest")?.value || "").trim();
    if (!dest) return showToast("Enter a destination city or address.", "warning");
    const btn = $("runRoutePlanBtn");
    try { routeAbort?.abort(); } catch {}
    const ctrl = new AbortController();
    routeAbort = ctrl;
    if (btn) btn.disabled = true;
    const out = $("routePlanResult");
    if (out) out.innerHTML = '<div class="text-xs text-muted">Calculating road route, ETA &amp; pumps along route…</div>';
    try {
      const r = await fetch("/api/route-planner", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: ctrl.signal,
        body: JSON.stringify({
          vehicle_id: state.vehicleId || undefined,
          origin: ($("rpOrigin")?.value || "").trim(),
          destination: dest,
          round_trip: Boolean($("rpRoundTrip")?.checked),
        }),
      });
      if (ctrl.signal.aborted || isPrivacyMode()) return;
      if (r.status === 401 && !state.data?.demo_mode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (ctrl.signal.aborted || isPrivacyMode()) return;
      if (!r.ok || !j.plan) {
        if (out) out.innerHTML = "";
        return showToast(j.error || "Route lookup failed.", "danger");
      }
      pushRecentRoute(dest);
      const p = j.plan;
      const etaH = Math.floor(j.eta_min / 60);
      const etaM = j.eta_min % 60;
      const bCls = p.verdict === "go" ? "badge-ok" : p.verdict === "top_up" ? "badge-warn" : "badge-danger";
      const stHtml = (j.stations || []).map((s) => `
        <div class="card-subtle px-3 py-2 flex justify-between items-center text-xs gap-2">
          <span class="truncate text-primary font-medium">${esc(s.name)}</span>
          <span class="text-muted tabular-nums shrink-0">${fmtDist(s.distance_from_route_km ?? s.distance_km ?? 0, 1)} off route</span>
        </div>`).join("") || '<div class="text-xs text-muted">No stations returned along sampled waypoints.</div>';
      if (out) {
        out.innerHTML = `
          <div class="card-subtle p-4 space-y-2.5 text-xs">
            <div class="flex flex-wrap justify-between items-center gap-2">
              <strong class="text-primary">${esc(j.origin.name)} → ${esc(j.destination.name)} (${fmtDist(j.distance_km, 1)}${j.round_trip ? " one-way" : ""} · ETA ${etaH > 0 ? `${etaH}h ` : ""}${etaM}m)</strong>
              <div class="flex items-center gap-1.5">
                <span class="badge ${bCls}">${esc(p.verdict_label)}</span>
                <button type="button" id="copyRoutePlanBtn" class="btn btn-sm">Copy</button>
              </div>
            </div>
            <div class="grid grid-cols-2 sm:grid-cols-4 gap-2 tabular-nums">
              <div><div class="text-[10px] text-muted uppercase">Fuel Needed</div><strong class="text-primary">${fmtVol(p.liters_needed, 1)}</strong></div>
              <div><div class="text-[10px] text-muted uppercase">Est. Cost</div><strong class="text-primary">${fmtINR(p.est_cost_inr)}</strong></div>
              <div><div class="text-[10px] text-muted uppercase">Arrival Fuel</div><strong class="text-primary">${fmtVol(p.arrival_fuel_l, 1)} (${p.arrival_fuel_pct}%)</strong></div>
              <div><a href="${esc(j.google_maps_url)}" target="_blank" rel="noopener noreferrer" class="btn btn-sm btn-primary w-full">Open Route →</a></div>
            </div>
            ${j.route_source ? `<div class="text-[11px] text-muted tabular-nums">Router: <strong class="text-secondary">${esc(j.route_source)}</strong> (free)</div>` : ""}
            <div class="micro-label pt-1">Stations Along Route (${(j.stations || []).length})</div>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-1.5">${stHtml}</div>
          </div>`;
        $("copyRoutePlanBtn")?.addEventListener("click", async () => {
          const txt = `${j.origin.name} → ${j.destination.name} (${fmtDist(j.distance_km, 1)}, ETA ${etaH > 0 ? `${etaH}h ` : ""}${etaM}m) · Fuel ${fmtVol(p.liters_needed, 1)} (${fmtINR(p.est_cost_inr)}) · ${p.verdict_label}`;
          try { await navigator.clipboard.writeText(txt); showToast("Route summary copied.", "success"); }
          catch { showToast("Copy failed.", "warning"); }
        });
      }
    } catch (err) {
      if (err?.name === "AbortError") return;
      if (out) out.innerHTML = "";
      showToast("Route planner service unreachable.", "danger");
    } finally {
      if (routeAbort === ctrl) routeAbort = null;
      if (btn) btn.disabled = false;
    }
  });

  // Multi-Mode Trip Calculator Hook (single source of truth)
  $("calcUseAvgBtn")?.addEventListener("click", () => {
    const fStats = state.data?.fuelio?.stats || {};
    const avgKml = Number(fStats.weighted_avg_kml || state.data?.smart?.range_comparison?.avg_kml_used || 0);
    const lastPrice = Number(fStats.last_fuel_price || 0);
    const isImp = state.unit === "imperial";
    if (avgKml > 0 && $("calcEff") && $("calcMode")?.value !== "econ") {
      $("calcEff").value = (isImp ? avgKml * 2.35215 : avgKml).toFixed(isImp ? 1 : 2);
    }
    if (lastPrice > 0 && $("calcPrice")) {
      $("calcPrice").value = (isImp ? lastPrice * 3.78541 : lastPrice).toFixed(1);
    }
    runMultiCalc();
    showToast("Loaded your car's live avg & fuel price.", "success");
  });
  ["calcMode", "calcDist", "calcEff", "calcPrice", "calcPeople"].forEach((id) => {
    const el = $(id);
    if (el) {
      el.addEventListener("input", runMultiCalc);
      el.addEventListener("change", runMultiCalc);
    }
  });
  runMultiCalc();
}
