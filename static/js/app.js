import { $, debounce, esc, fmtCostPerDist, fmtDist, fmtDur, fmtEcon, fmtINR, fmtPricePerVol, fmtSpeed, fmtVol, hideBanner, monthLabel, parseIstMs, relativeAge, showBanner, state, statusTile } from "./core.js";
import { cycleTheme, getChartPalette, initTheme, onThemeChange } from "./theme.js";
import { initPWA, signOut, forgetPack, checkPack } from "./pwa.js";
import { confirmQueueRemoval, clearQueue, smartWrite, uploadOnce, setQueueContext, closeQueue, setQueueDemoMode } from "./offline-queue.js";
import { destroyChart, renderBarChart, renderDonutChart, renderLineChart } from "./charts.js";
import { onlineMaps, clearLocationMaps, focusStationOnMap, formatPlaybackLabel, invalidateMap, recenterMap, renderFuelMap, renderHomePreviewMap, renderJourneyPlaybackMap, renderOverviewMap, renderStationsMap, setPlaybackIndex, stopPlayback, togglePlayback } from "./maps.js";
import { abortTimelineRequest, loadAndRenderTimeline, renderDemoTimeline } from "./timeline.js";
import { buildDemoDashboard, isPrivacyMode, maskStation, maskText, setPrivacyMode } from "./demo-mode.js";
import { icon } from "./icons.js";
import { abortFeaturesRequests, clearPrivacyFeatureOutputs, openFeaturesSubTab, renderFeaturesPanel, runMultiCalc, wireFeaturesEvents } from "./features.js";
import { openBreakdownModal, renderIndiaFeatures, renderIndiaTripExtras, wireIndiaEvents } from "./india-features.js";
import { renderGuidePage, wireGuideEvents } from "./guide.js";
import { clearAiHistoryForPrivacy, closeAiDrawer, initAiAssistant } from "./ai-assistant.js";
import {
  applyVehicleAccent,
  closeOverlay,
  cmdShortcutLabel,
  confirmDialog,
  handleOverlayKeydown,
  isFormDirty,
  isOverlayOpen,
  openOverlay,
  openShortcutSheet,
  promptDialog,
  setVehicleAccent,
  showToast as shellShowToast,
  VEHICLE_ACCENT_SWATCHES,
  wireOverlayShell,
} from "./ui-shell.js";

const SETTINGS_DEFAULTS = {
  driving_interval_s: 25,
  idle_interval_s: 180,
  parked_interval_s: 180,
  sleep_interval_s: 600,
  force_cooldown_s: 120,
  tank_capacity_l: 45,
  journey_gap_min: 20,
  refuel_jump_pct: 8,
  low_12v_alert_pct: 75,
  high_dust_alert: 100,
  monthly_budget_inr: 10000,
  reimburse_rate_per_km: 12,
  merge_stop_gap_min: 6,
  track_business_mileage: false,
  notify_quiet_hours: true,
};
const TAB_TITLES = {
  overview: "Home",
  timeline: "Car Timeline",
  smart: "Smart Insights",
  fuel: "Fuel Log",
  journeys: "Trip Log",
  costs: "Costs",
  stations: "Stations",
  vault: "Glovebox & Tyres",
  health: "Health & Reminders",
  reports: "Reports & Backups",
  features: "Feature Flags",
  guide: "How It Works",
};
const TAB_SHORTCUT_ORDER = ["overview", "timeline", "smart", "fuel", "journeys", "costs", "stations", "vault", "health"];
let onboardingDismissedThisSession = false;
let cmdAbort = null;
let cmdSeq = 0;
let cmdActiveIdx = -1;
let cmdActions = [];

let currentRoutePoints = [];
let currentRouteMetaPts = [];
let lastOsmResults = [];
let lastOsmIsRoute = false;
let lastOsmRouteCoords = [];
let currentTripSnaps = [];
let currentTripDetail = null;
let snapSeq = 0;
let demoMode = false;

let sessionGeneration = 0;
let pollRequest = null;
function changeMode(demo) {
  sessionGeneration++;
  pollRequest?.abort();
  demoMode = demo;
  setQueueDemoMode(demo);
  document.documentElement.dataset.demo = String(demo);
}
let dashboardAbort = null;
let dashboardSeq = 0;
let pendingSelection = null;
function connectedVehicle() {
  return state.data?.smart?.is_bluelink_vehicle === true && !pendingSelection;
}
function redrawLocal() {
  const privateView = isPrivacyMode();
  document.documentElement.classList.toggle("location-private", privateView);
  if (privateView) {
    $("kpiDust").textContent = "Hidden";
    $("kpiDust").removeAttribute("title");
    $("kpiDustSub").removeAttribute("title");
    $("homePin").textContent = "";
    $("refuelFixNote").textContent = "";
    if (!$("refuelEditId").value) {
      $("refuelLat").value = "";
      $("refuelLon").value = "";
    }
    for (const id of ["quickParkMapsBtn", "smParkMapLink"]) {
      $(id).removeAttribute("href");
      $(id).removeAttribute("title");
      $(id).classList.add("hidden");
    }
    setLocationTileInteractive(false);
  }
  if (state.data) renderDashboard(state.data);
}
let dismissedErrorMsg = "";
let pendingWakeRefreshMaint = false;
let wakeUncertain = false;
let wakeOrigin;
let settingsPending = false;

function dashboardSyncError(failed) {
  $("syncWarning").hidden = !failed;
  $("homeEmptyRetry")?.classList.toggle("hidden", !failed);
}

async function savePollingSettings(changes, message) {
  if (demoMode || settingsPending) return;
  const generation = sessionGeneration;
  settingsPending = true;
  updateCountdowns();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30000);
  try {
    const r = await fetch("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(changes), signal: controller.signal
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      if (generation === sessionGeneration) {
        if (r.status >= 500) {
          showToast("Save unconfirmed. Checking the current settings.", "warning");
          void fetchDashboard(true);
        } else {
          showToast(data.error || `Could not save settings (HTTP ${r.status}).`, "danger");
        }
      }
      return false;
    }
    if (generation !== sessionGeneration) return;
    if ("merge_stop_gap_min" in changes || "journey_gap_min" in changes) clearSelectedTrip();
    applyDashboard(data.dashboard);
    showToast(message, "success");
    return true;
  } catch {
    if (generation === sessionGeneration) {
      showToast("Save unconfirmed. Checking the current settings.", "warning");
      void fetchDashboard(true);
    }
  } finally {
    clearTimeout(timer);
    settingsPending = false;
    updateCountdowns();
  }
}
function getWakeSafety() {
  const p = state.data?.poller || {};
  const s = p.battery_12v_safety || state.data?.remote_status?.battery_12v_safety || {};
  const minPct = Number(s.min_pct ?? 65);
  const budget = Number(p.wake_budget_24h ?? s.daily_budget ?? 6);
  const used = Number(p.wake_attempts_24h ?? 0);
  const budgetRem = Math.max(0, Number(p.wake_budget_remaining ?? (budget - used)));
  const safetyState = s.state || (state.data?.latest?.battery_12v_pct == null ? "missing" : "ok");
  const pct = s.battery_12v_pct ?? state.data?.latest?.battery_12v_pct ?? null;
  const maxStaleH = Number(s.max_stale_hours ?? 24);
  return {
    state: safetyState,
    pct,
    minPct,
    maxStaleH,
    budget,
    used,
    budgetRem,
    lowBlocked: safetyState === "low",
    needsOverride: safetyState === "missing" || safetyState === "stale",
    budgetExhausted: budgetRem <= 0,
  };
}
function wakeConfirmBlocked() {
  const ws = getWakeSafety();
  if (wakeBlocked() || ws.lowBlocked || ws.budgetExhausted) return true;
  if (ws.needsOverride && !$("wakeStaleOverrideChk")?.checked) return true;
  return false;
}
function syncWakeProceedState() {
  const btn = $("wakeConfirmProceedBtn");
  if (btn) btn.disabled = wakeConfirmBlocked();
}
function syncRemoteSendState() {
  const btn = $("remoteSendBtn");
  if (!btn || !pendingRemoteAction) return;
  const ws = getWakeSafety();
  const floorAct = pendingRemoteAction === "start_engine";
  const floorBlocked = floorAct && ws.lowBlocked;
  const needsOvr = floorAct && !floorBlocked && ws.needsOverride;
  $("remoteFloorBlockNote")?.classList.toggle("hidden", !floorBlocked);
  if (floorBlocked && $("remoteFloorBlockNote")) {
    $("remoteFloorBlockNote").textContent = `Blocked: 12V battery is ${ws.pct}% (hard floor ${ws.minPct}%). Lock and cached Refresh stay available.`;
  }
  $("remoteStaleOverrideWrap")?.classList.toggle("hidden", !needsOvr);
  const ovrMissing = needsOvr && !$("remoteStaleOverrideChk")?.checked;
  btn.disabled = (state.remoteCooldown || 0) > 0 || floorBlocked || ovrMissing;
}
function wakeBlocked() {
  return !connectedVehicle() || demoMode || !navigator.onLine || Boolean(pollRequest) ||
    wakeUncertain || state.forceCooldown > 0;
}


const RING_CIRC = 2 * Math.PI * 7.5;       // poll progress ring r=7.5
const BATT_CIRC = 2 * Math.PI * 25;        // 12V battery arc r=25
const SCORE_CIRC = 2 * Math.PI * 26;       // driving score ring r=26
let smPumpMode = "brand";
let smPumpSort = "kml";
let smPumpBound = false;
let smRenderPumpFn = null;
let smMergeDismissed = false;
let smEditingGfId = null;
let stationSearchAbort = null;
let visitedSort = "visits";
let docStatusFilter = "all";
let stPoiCategory = "fuel";
let stRadiusM = 5000;
let stBrandFilter = "all";
let stViewMode = "map";
const ST_POI_LABELS = {
  fuel: "Filling Stations",
  dealer: "Hyundai Dealers / ASC",
  food: "Eat & Drink",
  repair: "Tyre & Repair",
  hospital: "Hospitals",
  parking: "Parking",
  multiplex: "Multiplex",
};
const VALID_MID_MODES = new Set(["drive", "refuel", "accum"]);
let midMode = (() => { try { const v = localStorage.getItem("venue_mid_mode") || "drive"; return VALID_MID_MODES.has(v) ? v : "drive"; } catch { return "drive"; } })();
let pendingRemoteAction = null;
let remoteDurationMin = 5;
let locateInFlight = false;
let locateInFlightStartMs = 0;
let locateInFlightTimer = null;

function updateLocateInFlightUI() {
  if (!locateInFlight) return;
  const elapsed = Math.max(0, Math.floor((Date.now() - locateInFlightStartMs) / 1000));
  const btn = $("liveLocateBtn");
  const note = $("locateStatusNote");
  if (btn) {
    btn.disabled = true;
    btn.textContent = `Locating… ${elapsed}s`;
  }
  if (note) {
    note.textContent = `Waiting for car GPS (${elapsed}s / 90s) — don't close tab · no auto-retry`;
    note.classList.remove("hidden");
  }
}

function fmtMaxSpeedLabel(avg, max) {
  if (max == null || !(Number(max) > 0)) return "";
  if (avg != null && Number(avg) > 0 && Number(max) < Number(avg)) {
    return `sampled ${fmtSpeed(max)} (peak missed)`;
  }
  return `max ${fmtSpeed(max)}`;
}

function renderLocateState() {
  if (locateInFlight) {
    updateLocateInFlightUI();
    return;
  }
  const ls = state.data?.locate_status;
  const note = $("locateStatusNote");
  const btn = $("liveLocateBtn");
  const enabled = Boolean(state.data?.feature_flags?.live_gps_locate);
  if (!enabled || !ls) {
    note?.classList.add("hidden");
    return;
  }
  const cd = Math.max(0, Number(ls.cooldown_remaining_s || 0));
  const circ = Math.max(0, Number(ls.circuit_remaining_s || 0));
  const rem = Math.max(0, Number(ls.remaining_24h ?? 0));
  const bud = Number(ls.budget_24h ?? 6);
  const lastParts = [];
  if (ls.last_outcome) {
    lastParts.push(`Last: ${ls.last_outcome}${ls.last_http_status ? ` HTTP ${ls.last_http_status}` : ""}${ls.last_tz_detected ? ` (${ls.last_tz_detected})` : ""}`);
  }
  if (circ > 0) lastParts.push(`Paused ${Math.ceil(circ / 60)}m`);
  else if (cd > 0) lastParts.push(`Cooldown ${Math.ceil(cd / 60)}m`);
  if (note) {
    note.textContent = [`${rem}/${bud} locates left (24h)`, ...lastParts].join(" · ");
    note.classList.remove("hidden");
  }
  if (btn) {
    btn.textContent = "Locate Car";
    btn.disabled = demoMode || !navigator.onLine || !connectedVehicle();
  }
}

function getLocateSafety() {
  const ls = state.data?.locate_status || {};
  const s = ls.battery_12v_safety || getWakeSafety();
  const stateStr = s.state || "missing";
  const freshDriving = Boolean(ls.fresh_driving);
  const lowBlocked = !freshDriving && stateStr === "low";
  const needsOverride = !freshDriving && (stateStr === "missing" || stateStr === "stale");
  const circuitOpen = Number(ls.circuit_remaining_s || 0) > 0;
  const cooldownActive = Number(ls.cooldown_remaining_s || 0) > 0;
  const budgetExhausted = Number(ls.remaining_24h ?? 6) <= 0;
  return { ls, s, stateStr, freshDriving, lowBlocked, needsOverride, circuitOpen, cooldownActive, budgetExhausted };
}

function syncLocateProceedState() {
  const btn = $("locateConfirmProceedBtn");
  if (!btn) return;
  const st = getLocateSafety();
  const blocked = demoMode || !navigator.onLine || !connectedVehicle() || st.lowBlocked || st.circuitOpen || st.cooldownActive || st.budgetExhausted || (st.needsOverride && !$("locateStaleOverrideChk")?.checked);
  btn.disabled = blocked;
}

function openLocateConfirm() {
  if (locateInFlight) return;
  if (!state.data?.feature_flags?.live_gps_locate) return;
  if (demoMode) return showToast("Exit Demo Mode to locate your real vehicle.", "info");
  const st = getLocateSafety();
  const ls = st.ls;
  const metaLines = [
    `Daily budget   ${ls.remaining_24h ?? 0} / ${ls.budget_24h ?? 6} left (24h)`,
    `Cooldown   ${Math.round((ls.cooldown_s || 300) / 60)} min between probes`,
    `Mode   ${st.freshDriving ? "Driving (alternator charging)" : `Parked (${st.s.battery_12v_pct == null ? "12V unknown" : `${st.s.battery_12v_pct}%`}, floor ${st.s.min_pct ?? 65}%)`}`,
  ];
  if (ls.last_outcome) {
    metaLines.push(`Last result   ${ls.last_outcome}${ls.last_http_status ? ` · HTTP ${ls.last_http_status}` : ""}${ls.last_res_code ? ` · resCode ${ls.last_res_code}` : ""}${ls.last_tz_detected ? ` · tz=${ls.last_tz_detected}` : ""}`);
  }
  if ($("locateLastMeta")) $("locateLastMeta").textContent = metaLines.join("\n");
  const notice = $("locateSafetyNotice");
  if (notice) {
    if (st.circuitOpen) {
      notice.textContent = `Paused after previous error (${Math.ceil(ls.circuit_remaining_s / 60)}m remaining).`;
      notice.className = "card-subtle p-2.5 text-[11px] text-warn font-medium";
    } else if (st.budgetExhausted) {
      notice.textContent = `Daily locate budget reached (${ls.budget_24h ?? 6}/24h).`;
      notice.className = "card-subtle p-2.5 text-[11px] text-warn font-medium";
    } else if (st.cooldownActive) {
      notice.textContent = `Cooldown active (${ls.cooldown_remaining_s}s remaining).`;
      notice.className = "card-subtle p-2.5 text-[11px] text-warn";
    } else if (st.lowBlocked) {
      notice.textContent = `Blocked: parked 12V battery is ${st.s.battery_12v_pct}% (hard floor ${st.s.min_pct ?? 65}%).`;
      notice.className = "card-subtle p-2.5 text-[11px] text-danger font-medium";
    } else if (st.needsOverride) {
      notice.textContent = "Parked 12V reading is missing or >24h old. Check the override box below to proceed.";
      notice.className = "card-subtle p-2.5 text-[11px] text-warn";
    } else {
      notice.className = "hidden card-subtle p-2.5 text-[11px]";
      notice.textContent = "";
    }
  }
  if ($("locateStaleOverrideChk")) $("locateStaleOverrideChk").checked = false;
  $("locateStaleOverrideWrap")?.classList.toggle("hidden", st.lowBlocked || st.circuitOpen || st.budgetExhausted || st.cooldownActive || !st.needsOverride);
  syncLocateProceedState();
  openOverlay("locateConfirmModal", { origin: $("liveLocateBtn"), focusEl: $("locateConfirmCancelBtn") });
}

async function triggerLiveLocate() {
  if (demoMode || locateInFlight) return;
  const ovr = Boolean($("locateStaleOverrideChk")?.checked);
  void closeOverlay("locateConfirmModal", { force: true, silent: true });
  locateInFlight = true;
  locateInFlightStartMs = Date.now();
  if (locateInFlightTimer) clearInterval(locateInFlightTimer);
  locateInFlightTimer = setInterval(updateLocateInFlightUI, 1000);
  updateLocateInFlightUI();
  try {
    const body = { confirmed: true };
    if (ovr) body.override_stale_12v = true;
    const r = await fetch("/api/location/locate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
    const j = await r.json().catch(() => ({}));
    if (j.locate_status && state.data) state.data.locate_status = j.locate_status;
    if (j.dashboard) applyDashboard(j.dashboard);
    if (r.ok && j.result?.ok) {
      const dur = typeof j.result.elapsed_s === "number" ? `, ${j.result.elapsed_s.toFixed(1)}s` : "";
      showToast(`Live GPS ok (HTTP ${j.result.http_status || 200}, tz=${j.result.tz_detected || "?"}${dur}).`, "success");
    } else {
      showToast(j.error || `Locate failed (HTTP ${r.status}).`, "warning");
    }
  } catch {
    showToast("Network error during live GPS locate — NOT auto-retrying.", "danger");
  } finally {
    if (locateInFlightTimer) {
      clearInterval(locateInFlightTimer);
      locateInFlightTimer = null;
    }
    locateInFlight = false;
    const btn = $("liveLocateBtn");
    if (btn) btn.textContent = "Locate Car";
    renderLocateState();
  }
}

function renderRemoteModalState() {
  const latest = state.data?.latest || {};
  const rs = state.data?.remote_status || {};
  const pinSet = Boolean(rs.pin_configured);
  if (typeof rs.cooldown_remaining_s === "number" && rs.cooldown_remaining_s > (state.remoteCooldown || 0)) {
    state.remoteCooldown = rs.cooldown_remaining_s;
  }
  const strip = $("remoteStatusStrip");
  if (strip) {
    const lockTxt = latest.all_locked === true ? "Locked" : latest.all_locked === false ? "Unlocked" : "Lock ?";
    const engTxt = latest.driving_ready === true ? "Engine On" : latest.ignition1 === 1 ? "IGN On" : "Engine Off";
    const battTxt = latest.battery_12v_pct != null ? `12V ${latest.battery_12v_pct}%` : "12V ?";
    const ageTxt = latest.vehicle_time ? `Read ${relativeAge(latest.vehicle_time)}` : "No reading";
    strip.innerHTML = [
      `<span class="badge ${latest.all_locked === false ? "badge-danger" : latest.all_locked === true ? "badge-ok" : ""}">${esc(lockTxt)}</span>`,
      `<span class="badge">${esc(engTxt)}</span>`,
      `<span class="badge ${latest.battery_12v_pct != null && latest.battery_12v_pct <= 75 ? "badge-warn" : ""}">${esc(battTxt)}</span>`,
      `<span class="badge">${esc(ageTxt)}</span>`,
      `<span class="badge ${pinSet ? "badge-ok" : "badge-warn"}">${pinSet ? "Server PIN set" : "PIN per command"}</span>`,
    ].join("");
  }
  const warnEl = $("remoteLowBattWarn");
  if (warnEl) {
    const ws = getWakeSafety();
    const lowWarn = ws.lowBlocked || (ws.pct != null && ws.pct <= 75);
    warnEl.classList.toggle("hidden", !lowWarn);
    if (lowWarn) {
      warnEl.textContent = ws.lowBlocked
        ? `12V battery is at ${ws.pct}% (below ${ws.minPct}% hard floor). Start Engine is blocked to protect the battery; Lock and cached Refresh stay available.`
        : `12V battery is at ${ws.pct}%. Remote commands wake the car modem and draw additional 12V charge (Start Engine blocks below ${ws.minPct}%).`;
    }
  }
  const cdEl = $("remoteCooldownNote");
  if (cdEl) cdEl.textContent = state.remoteCooldown > 0 ? `Cooldown: ${state.remoteCooldown}s` : "";
  const actList = $("remoteActivityList");
  if (actList) {
    const recent = demoMode ? [] : (rs.recent || []);
    actList.innerHTML = recent.length
      ? recent.map((e) => `<div class="flex justify-between gap-2"><span class="truncate">${esc(e.message)}</span><span class="text-muted shrink-0 tabular-nums">${esc(String(e.event_time || "").slice(11, 19))}</span></div>`).join("")
      : `<div class="text-muted">${demoMode ? "Simulated in Demo Mode — zero real commands sent." : "No remote commands logged yet."}</div>`;
  }
}

function clearRemoteConfirm() {
  pendingRemoteAction = null;
  if ($("remotePinInput")) $("remotePinInput").value = "";
  if ($("remoteStaleOverrideChk")) $("remoteStaleOverrideChk").checked = false;
  $("remoteFloorBlockNote")?.classList.add("hidden");
  $("remoteStaleOverrideWrap")?.classList.add("hidden");
  $("remoteConfirmBox")?.classList.add("hidden");
}

function openRemoteModal() {
  if (!state.data?.feature_flags?.bluelink_remote_controls) return showToast("Enable Remote Car Controls in Feature Flags first.", "info");
  clearRemoteConfirm();
  renderRemoteModalState();
  openOverlay("remoteModal", {
    origin: $("openRemoteBtn"),
    focusEl: $("closeRemoteModalBtn"),
    onClose: clearRemoteConfirm,
  });
}

function wireRemoteEvents() {
  const META = {
    lock: { title: "Lock Doors", desc: "Locks all four doors and tailgate via Bluelink.", confirm: false, pin: true },
    unlock: { title: "Unlock Doors", desc: "Unlocks vehicle doors remotely. Confirm the car is in a safe location.", confirm: true, pin: true },
    start_engine: { title: "Start Engine & Climate", desc: "Safety check: Confirm the Venue is parked outdoors or in a well-ventilated area — never start indoors.", confirm: true, pin: false },
    stop_engine: { title: "Stop Engine & Climate", desc: "Turns off remote-started engine and climate control.", confirm: false, pin: true },
    lights: { title: "Flash Hazard Lights", desc: "Flashes hazard lamps briefly to help locate the vehicle.", confirm: false, pin: true },
    lights_horn: { title: "Lights & Horn", desc: "Flashes hazard lights and sounds the horn briefly.", confirm: true, pin: true },
  };
  const syncTemp = (val) => {
    const clamped = Math.round(Math.max(14, Math.min(29.5, Math.round(Number(val) * 2) / 2)) * 10) / 10;
    if ($("remoteTempSlider")) $("remoteTempSlider").value = String(clamped);
    if ($("remoteTempReadout")) $("remoteTempReadout").textContent = `${clamped.toFixed(1)} °C`;
  };
  $("openRemoteBtn")?.addEventListener("click", openRemoteModal);
  $("closeRemoteModalBtn")?.addEventListener("click", () => void closeOverlay("remoteModal", { force: true }));
  $("remoteTempSlider")?.addEventListener("input", (e) => syncTemp(e.target.value));
  $("remoteTempDownBtn")?.addEventListener("click", () => syncTemp(Number($("remoteTempSlider")?.value || 25) - 0.5));
  $("remoteTempUpBtn")?.addEventListener("click", () => syncTemp(Number($("remoteTempSlider")?.value || 25) + 0.5));
  document.querySelectorAll("[data-remote-dur]").forEach((btn) => btn.addEventListener("click", () => {
    remoteDurationMin = Number(btn.dataset.remoteDur) === 10 ? 10 : 5;
    document.querySelectorAll("[data-remote-dur]").forEach((b) => {
      const act = b === btn;
      b.classList.toggle("active", act);
      b.setAttribute("aria-pressed", String(act));
    });
  }));
  document.querySelectorAll("[data-remote-action]").forEach((tile) => tile.addEventListener("click", () => {
    const act = tile.dataset.remoteAction;
    const info = META[act];
    if (!info) return;
    pendingRemoteAction = act;
    const rs = state.data?.remote_status || {};
    $("remoteConfirmTitle").textContent = info.title;
    const acMode = document.querySelector('input[name="remoteAcMode"]:checked')?.value || "on";
    const tempVal = Number($("remoteTempSlider")?.value || 25).toFixed(1);
    const extras = [
      $("remoteDefrostChk")?.checked ? "Front Defogger" : "",
      $("remoteRearHeatChk")?.checked ? "Rear Heating" : "",
    ].filter(Boolean);
    const climSummary = act === "start_engine"
      ? ` (${acMode === "off" ? "AC Off" : acMode === "last" ? "Last Set Temp" : `${tempVal}°C AC On`} · ${remoteDurationMin}m${extras.length ? ` · ${extras.join(", ")}` : ""})`
      : "";
    $("remoteConfirmDesc").textContent = info.desc + climSummary;
    const needPinInput = !demoMode && info.pin && !rs.pin_configured;
    $("remotePinWrap")?.classList.toggle("hidden", !needPinInput);
    if ($("remotePinInput")) $("remotePinInput").value = "";
    if ($("remoteStaleOverrideChk")) $("remoteStaleOverrideChk").checked = false;
    $("remoteConfirmBox")?.classList.remove("hidden");
    syncRemoteSendState();
    if (needPinInput) $("remotePinInput")?.focus();
    else if (!$("remoteSendBtn")?.disabled) $("remoteSendBtn")?.focus();
    else $("remoteCancelBtn")?.focus();
  }));
  $("remoteStaleOverrideChk")?.addEventListener("change", syncRemoteSendState);
  $("remoteCancelBtn")?.addEventListener("click", clearRemoteConfirm);
  $("remoteSendBtn")?.addEventListener("click", async () => {
    const act = pendingRemoteAction;
    if (!act) return;
    if (demoMode) {
      clearRemoteConfirm();
      showToast(`Demo Mode: simulated "${META[act]?.title || act}" (no command sent).`, "info");
      return;
    }
    const rs = state.data?.remote_status || {};
    const pinVal = ($("remotePinInput")?.value || "").trim();
    if ($("remotePinInput")) $("remotePinInput").value = "";
    if (!rs.pin_configured && META[act]?.pin && !/^\d{4,6}$/.test(pinVal)) {
      return showToast("Enter your 4-to-6-digit Bluelink PIN.", "warning");
    }
    const btn = $("remoteSendBtn");
    btn.disabled = true;
    const acMode = document.querySelector('input[name="remoteAcMode"]:checked')?.value || "on";
    const payload = {
      action: act,
      confirmed: true,
      temp_c: Number($("remoteTempSlider")?.value || 25),
      duration_min: remoteDurationMin,
      ac_mode: acMode,
      defrost: Boolean($("remoteDefrostChk")?.checked),
      rear_heat: Boolean($("remoteRearHeatChk")?.checked),
    };
    if (pinVal) payload.pin = pinVal;
    if (act === "start_engine" && $("remoteStaleOverrideChk")?.checked) payload.override_stale_12v = true;
    try {
      const r = await fetch("/api/remote/command", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (j.remote_status && state.data) state.data.remote_status = j.remote_status;
      if (typeof j.cooldown_remaining_s === "number") state.remoteCooldown = j.cooldown_remaining_s;
      else if (j.remote_status?.cooldown_remaining_s != null) state.remoteCooldown = j.remote_status.cooldown_remaining_s;
      renderRemoteModalState();
      if (r.ok) {
        clearRemoteConfirm();
        showToast(j.summary || "Command sent.", "success");
      } else {
        showToast(j.error || `Command failed (HTTP ${r.status}).`, r.status === 504 ? "warning" : "danger");
      }
    } catch {
      showToast("Network error — check vehicle status before retrying.", "danger");
    } finally {
      syncRemoteSendState();
    }
  });
}

function resetTyreForm() {
  if (!$("tyreForm")) return;
  if ($("tyreEditId")) $("tyreEditId").value = "";
  if ($("tyreFormTitle")) $("tyreFormTitle").textContent = "Tyre Pressure & Rotation";
  if ($("tyreSubmitBtn")) $("tyreSubmitBtn").textContent = "+ Log Tyre Check";
  $("tyreCancelBtn")?.classList.add("hidden");
  $("tyreForm").reset();
  const det = $("tyreForm").querySelector("details");
  if (det) det.open = false;
}

function abortStationSearch() {
  try { stationSearchAbort?.abort(); } catch {}
  stationSearchAbort = null;
}

function getFilteredCosts(allCosts) {
  const priv = isPrivacyMode();
  const typeFilter = state.costTypeFilter || "all";
  const q = ($("costSearchInput")?.value || "").trim().toLowerCase();
  return (allCosts || []).filter((c) => {
    if (state.costCatFilter !== "all" && String(c.category_id) !== state.costCatFilter) return false;
    if (typeFilter === "expense" && c.is_income) return false;
    if (typeFilter === "income" && !c.is_income) return false;
    if (typeFilter === "recurring" && !(c.repeat_odo || c.repeat_months || c.remind_odo != null || c.remind_date)) return false;
    if (!q) return true;
    const hay = `${priv ? "" : `${c.title || ""} ${c.notes || ""}`} ${c.category_name || ""} ${c.event_time || ""}`.toLowerCase();
    return hay.includes(q);
  });
}

function clearTimelineFilters(syncLegendFn) {
  state.timelineKind = "all";
  state.timelineOffset = 0;
  if ($("tlKindSelect")) $("tlKindSelect").value = "all";
  if ($("tlSearchInput")) $("tlSearchInput").value = "";
  syncLegendFn?.("all");
  refreshTimeline();
}

function jumpToFuelFilter(query) {
  if (!query || isPrivacyMode()) return;
  switchTab("fuel");
  switchFuelSub("log");
  if ($("fuelSearchInput")) $("fuelSearchInput").value = query;
  renderFuel();
  $("fuelSearchInput")?.scrollIntoView?.({ behavior: "smooth", block: "center" });
}

function resetGeofenceForm() {
  smEditingGfId = null;
  if ($("gfEditId")) $("gfEditId").value = "";
  if ($("gfName")) $("gfName").value = "";
  if ($("gfLat")) $("gfLat").value = "";
  if ($("gfLon")) $("gfLon").value = "";
  if ($("gfRadius")) $("gfRadius").value = "250";
  if ($("gfSubmitBtn")) $("gfSubmitBtn").textContent = "+ Save";
  $("gfCancelEditBtn")?.classList.add("hidden");
}

function showToast(msg, type = "info", opts = {}) {
  shellShowToast(msg, type, { mask: isPrivacyMode() ? maskText : null, ...opts });
}

function undoDeleteToast(msg, table, id, onAfterRestore = null) {
  showToast(msg, "info", {
    undo: {
      label: "Undo",
      onClick: async () => {
        try {
          const r = await fetch("/api/trash/restore", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ table, id: Number(id) }),
          });
          if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
          const j = await r.json().catch(() => ({}));
          if (r.ok && j.dashboard) {
            applyDashboard(j.dashboard);
            if (typeof onAfterRestore === "function") onAfterRestore(j.dashboard);
            showToast("Restored.", "success");
          } else {
            showToast(j.error || "Could not restore item.", "warning");
          }
        } catch {
          showToast("Network error while restoring.", "danger");
        }
      },
    },
  });
}

function redactRawJson(obj) {
  if (!isPrivacyMode() || obj == null) return obj;
  const sensitive = /vin|plate|lat|lon|coord|location|address|station|gps|ccu|imsi|imei/i;
  if (Array.isArray(obj)) return obj.map(redactRawJson);
  if (typeof obj !== "object") return obj;
  const out = {};
  for (const [k, v] of Object.entries(obj)) {
    out[k] = sensitive.test(k) && v != null && v !== "" ? "[HIDDEN IN PRIVACY MODE]" : redactRawJson(v);
  }
  return out;
}

function syncDrawerQuickState() {
  const priv = isPrivacyMode();
  const dp = $("drawerPrivacyBtn");
  if (dp) {
    dp.classList.toggle("is-active", priv);
    dp.setAttribute("aria-pressed", String(priv));
  }
  if ($("drawerPrivacyLabel")) $("drawerPrivacyLabel").textContent = priv ? "Private" : "Privacy";
  const tl = $("themeLabel")?.textContent || "Theme";
  if ($("drawerThemeLabel")) $("drawerThemeLabel").textContent = tl;
}

function updateMoreAlertDot() {
  const dot = $("moreAlertDot");
  if (!dot) return;
  const priv = isPrivacyMode();
  const off = !navigator.onLine;
  const hasErr = Boolean(state.data?.poller?.last_error && state.data.poller.last_error !== dismissedErrorMsg);
  const alerts = (state.data?.analytics?.alerts || []).length > 0;
  dot.classList.toggle("hidden", !(priv || off || hasErr || alerts));
}

function setFabScrollHidden(hidden) {
  document.querySelector(".mob-fab-wrap")?.classList.toggle("is-scroll-hidden", Boolean(hidden));
}

function closeFabMenu() {
  $("mobileFabMenu")?.classList.add("hidden");
  $("mobileQuickFab")?.setAttribute("aria-expanded", "false");
}

function resetVehicleModal() {
  $("vehEditId").value = "";
  $("vehicleModalTitle").textContent = "Add Vehicle";
  $("vehicleForm").reset();
  $("vehMake").value = "Hyundai";
  $("vehYear").value = 2026;
  $("vehTank").value = 45;
  openOverlay("vehicleModal", { focusEl: $("vehName"), dirtyForms: ["vehicleForm"] });
}

function switchSettingsTab(tab) {
  document.querySelectorAll("[data-settings-tab]").forEach((b) => {
    const active = b.dataset.settingsTab === tab;
    b.classList.toggle("active", active);
    b.setAttribute("aria-selected", String(active));
  });
  document.querySelectorAll("[data-settings-pane]").forEach((p) => {
    p.classList.toggle("hidden", p.dataset.settingsPane !== tab);
  });
}

function renderVehicleSwatches() {
  const host = $("vehColorSwatches");
  if (!host) return;
  const vid = state.vehicleId || state.data?.active_vehicle_id || 1;
  const current = getComputedStyle(document.documentElement).getPropertyValue("--veh-accent").trim().toLowerCase();
  host.innerHTML = VEHICLE_ACCENT_SWATCHES.map((s) =>
    `<button type="button" class="veh-swatch ${current === s.hex ? "active" : ""}" style="background:${s.hex}" data-veh-swatch="${s.hex}" aria-label="${esc(s.label)} accent color" aria-pressed="${current === s.hex}"></button>`
  ).join("");
  host.querySelectorAll("[data-veh-swatch]").forEach((btn) => {
    btn.onclick = () => {
      setVehicleAccent(vid, btn.dataset.vehSwatch);
      renderVehicleSwatches();
      showToast("Vehicle accent updated.", "success");
    };
  });
}

function updateSettingsDirty() {
  $("settingsDirtyBadge")?.classList.toggle("hidden", !isFormDirty("settingsForm"));
}

function dedupeStationNotes(notes, station) {
  if (!notes) return "";
  const cleanSt = String(station || "").trim().toLowerCase().replace(/\s+/g, " ");
  const lines = String(notes)
    .replace(/\u2060/g, "")
    .split(/\r?\n/)
    .map((ln) => {
      const trimmed = ln.trim();
      if (!trimmed || !cleanSt) return trimmed;
      const low = trimmed.toLowerCase().replace(/\s+/g, " ");
      if (low === cleanSt) return "";
      if (low.startsWith(cleanSt)) {
        const rest = trimmed.slice(cleanSt.length).replace(/^[\s\-–—:·,]+/, "").trim();
        return rest;
      }
      return trimmed;
    })
    .filter(Boolean);
  return lines.join(" · ");
}

function syncPrivacyUI() {
  const on = isPrivacyMode();
  const btn = $("privacyToggleBtn");
  if (btn) {
    btn.classList.toggle("btn-privacy-on", on);
    btn.setAttribute("aria-pressed", String(on));
  }
  if ($("privacyIcon")) $("privacyIcon").innerHTML = icon(on ? "eyeOff" : "eye", 15);
  if ($("privacyLabel")) $("privacyLabel").textContent = on ? "Private" : "Privacy";
  $("privacyActiveBanner")?.classList.toggle("hidden", !on);
  syncDrawerQuickState();
  updateMoreAlertDot();
}

function applyPrivacyMaskToDom() {
  if (!isPrivacyMode()) return;
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    const orig = node.nodeValue;
    if (!orig || orig.trim().length < 5) continue;
    const masked = maskText(orig);
    if (masked !== orig) node.nodeValue = masked;
  }
  document.querySelectorAll("[title]").forEach((el) => {
    const t = el.getAttribute("title");
    if (!t || t.length < 5) return;
    const m = maskText(t);
    if (m !== t) el.setAttribute("title", m);
  });
}

function enterDemoMode() {
  if (demoMode) return;
  if (!navigator.onLine) return showToast("Reconnect before starting a buyer session.", "warning");
  // Start a clean document so no owner form, chart or late callback can survive.
  changeMode(true);
  dashboardAbort?.abort();
  location.replace("/?demo=1");
}

function exitDemoMode() {
  if (!navigator.onLine) return showToast("Reconnect to leave the sample dashboard.", "warning");
  location.replace("/");
}

function bootDemo() {
  changeMode(true);
  $("demoRibbon").classList.remove("hidden");
  $("onboardingModal").classList.add("hidden");
  document.querySelectorAll('a[href^="/api/"], [data-gen-rpt], #backupTools, #offlineBadge, #savePack').forEach(el => {
    el.hidden = true;
    el.style.display = "none";
    el.removeAttribute("href");
  });
  applyDashboard(buildDemoDashboard(), false, true);
}

let tripDetailAbort = null;
let tripPeriodFilter = "";
function getBluelinkTripCat(id) {
  try {
    const map = JSON.parse(localStorage.getItem("venue_bluelink_trip_cats") || "{}");
    return map[String(id)] === "Work" ? "Work" : "Private";
  } catch { return "Private"; }
}
function setBluelinkTripCat(id, cat) {
  try {
    const map = JSON.parse(localStorage.getItem("venue_bluelink_trip_cats") || "{}");
    map[String(id)] = cat === "Work" ? "Work" : "Private";
    localStorage.setItem("venue_bluelink_trip_cats", JSON.stringify(map));
  } catch {}
}
function getTripCategoryName(t) {
  return t?.source === "bluelink" ? getBluelinkTripCat(t.id) : (t?.category_name || "Private");
}
function isoWeekKey(dateStr) {
  const ms = parseIstMs(dateStr);
  if (!Number.isFinite(ms)) return "";
  const d = new Date(ms);
  const tmp = new Date(Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()));
  const dayNum = tmp.getUTCDay() || 7;
  tmp.setUTCDate(tmp.getUTCDate() + 4 - dayNum);
  const yearStart = new Date(Date.UTC(tmp.getUTCFullYear(), 0, 1));
  const wk = Math.ceil((((tmp - yearStart) / 86400000) + 1) / 7);
  return `${tmp.getUTCFullYear()}-W${String(wk).padStart(2, "0")}`;
}
function getFilteredTrips(allTrips) {
  const priv = isPrivacyMode();
  const rawFilter = state.tripFilter || "all";
  const activeFilter = (!state.data?.feature_flags?.work_trips && (rawFilter === "work" || rawFilter === "private")) ? "all" : rawFilter;
  const q = ($("tripSearchInput")?.value || "").trim().toLowerCase();
  return (allTrips || []).filter((t) => {
    const cat = getTripCategoryName(t);
    if (tripPeriodFilter) {
      if (/^\d{4}-W\d{2}$/.test(tripPeriodFilter) && isoWeekKey(t.start_time) !== tripPeriodFilter) return false;
      else if (/^\d{4}-\d{2}$/.test(tripPeriodFilter) && String(t.start_time || "").slice(0, 7) !== tripPeriodFilter) return false;
    }
    if (activeFilter === "bluelink" && (t.source !== "bluelink" || t.status === "recovered" || t.quality === "sparse")) return false;
    if (activeFilter === "phone" && t.quality !== "phone_fused" && t.quality !== "phone_only") return false;
    if (activeFilter === "manual" && t.source === "bluelink") return false;
    if (activeFilter === "work" && cat.toLowerCase() !== "work") return false;
    if (activeFilter === "private" && cat.toLowerCase() !== "private") return false;
    if (activeFilter === "sparse" && t.quality !== "sparse") return false;
    if (activeFilter === "recovered" && t.status !== "recovered") return false;
    if (activeFilter === "gps" && !(t.point_count > 0)) return false;
    if (!q) return true;
    const description = priv ? "" : [t.title, t.start_name, t.end_name, t.notes].join(" ");
    const hay = [description, cat, t.start_time, sourceName(t.source)].join(" ").toLowerCase();
    return hay.includes(q);
  });
}
function renderSpeedSparkline(activeIdx = 0) {
  const wrap = $("playSpeedSparkWrap"), svg = $("playSpeedSpark");
  if (!wrap || !svg) return;
  const pts = currentRouteMetaPts.length ? currentRouteMetaPts : currentRoutePoints;
  if (!pts || pts.length < 2) { wrap.classList.add("hidden"); return; }
  const speeds = pts.map((p, i) => {
    if (p && typeof p === "object" && Number.isFinite(Number(p.gps_speed_kmh))) return Number(p.gps_speed_kmh);
    const snap = currentTripSnaps[Math.min(i, currentTripSnaps.length - 1)];
    return Number.isFinite(Number(snap?.wheel_speed_kmh)) ? Number(snap.wheel_speed_kmh) : 0;
  });
  const maxS = Math.max(20, ...speeds);
  const poly = speeds.map((s, i) => `${((i / (speeds.length - 1)) * 160).toFixed(1)},${(26 - (s / maxS) * 23).toFixed(1)}`).join(" ");
  const curX = ((Math.max(0, Math.min(speeds.length - 1, activeIdx)) / (speeds.length - 1)) * 160).toFixed(1);
  svg.innerHTML = `<polyline fill="none" stroke="var(--accent-text)" stroke-width="1.6" points="${poly}" /><line x1="${curX}" y1="0" x2="${curX}" y2="28" stroke="var(--warn)" stroke-width="1.8" />`;
  wrap.classList.remove("hidden");
}
function syncDetailCategoryButtons(catName) {
  const isWork = String(catName || "").toLowerCase() === "work";
  $("tripTagWorkBtn")?.classList.toggle("active", isWork);
  $("tripTagPrivateBtn")?.classList.toggle("active", !isWork);
}

const V2_PILLAR_GROUPS = [
  { id: "drives", parent: "journeys", items: [{ tab: "journeys", label: "Drives" }, { tab: "timeline", label: "Activity Timeline" }] },
  { id: "money", parent: "fuel", items: [{ tab: "fuel", label: "Fuel Log" }, { tab: "costs", label: "Costs & FASTag", flag: "costs_tab" }, { tab: "smart", label: "Analysis", flag: "smart_insights" }] },
  { id: "care", parent: "vault", items: [{ tab: "vault", label: "Glovebox & Tyres" }, { tab: "health", label: "Health & Reminders" }] },
  { id: "system", parent: "features", items: [{ tab: "features", label: "Feature Flags & Tools" }, { tab: "guide", label: "How It Works" }] },
];

let demoUiModeOverride = null;

function getUiModeOverride() {
  if (demoMode) return demoUiModeOverride;
  try {
    const ls = localStorage.getItem("venue_ui_mode");
    if (ls === "v2" || ls === "classic") return ls;
  } catch {}
  return null;
}

function isUiV2() {
  try {
    const qp = new URLSearchParams(window.location.search).get("ui");
    if (qp === "v2") return true;
    if (qp === "classic") return false;
  } catch {}
  const ov = getUiModeOverride();
  if (ov === "v2") return true;
  if (ov === "classic") return false;
  return state.data?.feature_flags?.ui_v2_ia === true;
}

function renderV2PillarBar(tab) {
  const bar = $("v2PillarBar");
  if (!bar) return;
  const v2 = isUiV2();
  if (!v2) { bar.classList.add("hidden"); bar.innerHTML = ""; return; }
  const flags = state.data?.feature_flags || {};
  const grp = V2_PILLAR_GROUPS.find((g) => g.items.some((i) => i.tab === tab));
  if (!grp) { bar.classList.add("hidden"); bar.innerHTML = ""; return; }
  const vis = grp.items.filter((i) => !i.flag || flags[i.flag] !== false);
  if (vis.length < 2) { bar.classList.add("hidden"); bar.innerHTML = ""; return; }
  bar.classList.remove("hidden");
  bar.innerHTML = vis
    .map((i) => `<button type="button" role="tab" tabindex="${i.tab === tab ? "0" : "-1"}" aria-selected="${i.tab === tab}" class="v2-pillar-btn${i.tab === tab ? " active" : ""}" data-v2-go="${esc(i.tab)}">${esc(i.label)}</button>`)
    .join("");
  const btns = Array.from(bar.querySelectorAll("[data-v2-go]"));
  btns.forEach((btn, idx) => {
    btn.onclick = () => switchTab(btn.dataset.v2Go);
    btn.onkeydown = (e) => {
      if (e.key !== "ArrowRight" && e.key !== "ArrowLeft" && e.key !== "Home" && e.key !== "End") return;
      e.preventDefault();
      const next = e.key === "Home" ? 0 : e.key === "End" ? btns.length - 1 : (idx + (e.key === "ArrowRight" ? 1 : -1) + btns.length) % btns.length;
      btns[next]?.focus();
      btns[next]?.click();
    };
  });
}

function applyUiMode(tab = state.activeTab || "overview") {
  const v2 = isUiV2();
  const ov = getUiModeOverride();
  let qp = null;
  try { qp = new URLSearchParams(window.location.search).get("ui"); } catch {}
  document.documentElement.classList.toggle("ui-v2", v2);
  document.body.classList.toggle("ui-v2", v2);
  document.querySelectorAll("[data-v2-label]").forEach((el) => {
    el.textContent = v2 ? el.dataset.v2Label : (el.dataset.classicLabel || el.textContent);
  });
  document.querySelectorAll("[data-v2-title]").forEach((el) => {
    const t = v2 ? el.dataset.v2Title : (el.dataset.classicTitle || el.getAttribute("title") || "");
    el.setAttribute("title", t);
    el.setAttribute("aria-label", t);
  });
  const toggleBtn = $("uiModeToggleBtn");
  if (toggleBtn) {
    toggleBtn.setAttribute("aria-pressed", String(v2));
    toggleBtn.setAttribute("title", v2 ? "Layout: Simplified v2 — click to switch to Classic" : "Layout: Classic — click to switch to Simplified v2");
  }
  const drawerBtn = $("drawerUiModeBtn");
  if (drawerBtn) drawerBtn.setAttribute("aria-pressed", String(v2));
  if ($("drawerUiModeLabel")) $("drawerUiModeLabel").textContent = v2 ? "Layout: Simplified v2 (switch to Classic)" : "Layout: Classic (switch to v2)";
  const badge = $("uiModeBadge");
  if (badge) {
    badge.textContent = v2 ? "v2" : "Classic";
    badge.className = `nav-meta badge text-[9.5px] ml-auto${v2 ? " badge-ok" : ""}`;
  }
  const hasOverride = qp === "v2" || qp === "classic" || ov !== null;
  const lbl = $("setUiModeLabel");
  if (lbl) {
    const modeName = v2 ? "Simplified v2 (5 pillars)" : "Classic (12 views)";
    const srcNote = qp === "v2" || qp === "classic" ? " · URL preview" : ov ? " · Local override" : " · Following server flag";
    lbl.textContent = `${modeName}${srcNote}`;
  }
  $("v2OverrideHint")?.classList.toggle("hidden", !hasOverride);
  $("setUiModeFollowBtn")?.classList.toggle("active", !hasOverride);
  $("setUiModeFollowBtn")?.setAttribute("aria-pressed", String(!hasOverride));
  $("setUiModeClassicBtn")?.classList.toggle("active", ov === "classic" || qp === "classic");
  $("setUiModeClassicBtn")?.setAttribute("aria-pressed", String(ov === "classic" || qp === "classic"));
  $("setUiModeV2Btn")?.classList.toggle("active", ov === "v2" || qp === "v2");
  $("setUiModeV2Btn")?.setAttribute("aria-pressed", String(ov === "v2" || qp === "v2"));
  const grp = v2 ? V2_PILLAR_GROUPS.find((g) => g.items.some((i) => i.tab === tab)) : null;
  const activeNavTab = grp ? grp.parent : tab;
  document.querySelectorAll("[data-tab]").forEach((el) => {
    const active = el.dataset.tab === activeNavTab;
    el.classList.toggle("active", active);
    if (active) el.setAttribute("aria-current", "page");
    else el.removeAttribute("aria-current");
  });
  renderV2PillarBar(tab);
}

function setUiModeOverride(mode) {
  if (demoMode) {
    demoUiModeOverride = mode === "v2" || mode === "classic" ? mode : null;
  } else {
    try {
      if (mode === "v2" || mode === "classic") localStorage.setItem("venue_ui_mode", mode);
      else localStorage.removeItem("venue_ui_mode");
    } catch {}
  }
  try {
    const url = new URL(window.location.href);
    url.searchParams.delete("ui");
    window.history?.replaceState?.(null, "", url.pathname + url.search + url.hash);
  } catch {}
  applyUiMode(state.activeTab || "overview");
  if (mode === "v2") showToast(`Switched to Simplified Layout (IA v2)${demoMode ? " for this demo" : ""}.`, "info");
  else if (mode === "classic") showToast(`Switched back to Classic Layout${demoMode ? " for this demo" : ""}.`, "info");
  else showToast(`Following server ui_v2_ia flag (${isUiV2() ? "Simplified v2" : "Classic"}).`, "info");
}

function switchTab(tab, pushUrl = true) {
  if (tab !== "journeys") stopPlayback();
  state.activeTab = tab;
  applyUiMode(tab);
  ["overview", "timeline", "smart", "fuel", "costs", "stations", "journeys", "vault", "health", "reports", "features", "guide"].forEach((t) => {
    $(`tab-${t}`)?.classList.toggle("hidden", t !== tab);
  });
  if (TAB_TITLES[tab]) document.title = `${TAB_TITLES[tab]} · Venue HX8 Hub`;
  if (pushUrl && window.history?.replaceState) {
    try {
      const url = new URL(window.location.href);
      if (tab === "overview") url.searchParams.delete("tab");
      else url.searchParams.set("tab", tab);
      window.history.replaceState(null, "", url.pathname + url.search + url.hash);
    } catch {}
  }
  closeFabMenu();
  setFabScrollHidden(false);
  void closeOverlay("moreDrawer", { force: true, silent: true });
  $("freshnessPopover")?.classList.add("hidden");
  $("freshnessPopover")?.classList.remove("is-mobile-open");
  $("freshnessTrigger")?.setAttribute("aria-expanded", "false");
  $("mobileSync")?.setAttribute("aria-expanded", "false");
  $("sideNav")?.classList.remove("expanded");
  if (tab === "guide") renderGuidePage(state.data);
  if (tab === "overview") invalidateMap("overview");
  if (tab === "timeline") refreshTimeline();
  if (tab === "smart") renderSmart();
  if (tab === "fuel" && state.activeFuelSub === "map") { renderFuelMap(getFilteredFuelRows(state.data?.fuelio?.refuels || [])); invalidateMap("fuel"); }
  if (tab === "stations") { renderStationsMap(state.data?.fuelio?.visited_stations, state.data?.fuelio?.fav_stations, stationLatestGps(), isPrivacyMode() ? [] : lastOsmResults, isPrivacyMode() ? [] : lastOsmRouteCoords); invalidateMap("stations"); }
  if (tab === "journeys") invalidateMap("journey");
  if (tab === "reports") loadSnapshotsPage();
}

function switchFuelSub(sub) {
  state.activeFuelSub = sub;
  document.querySelectorAll("[data-fuel-sub]").forEach((b) => b.classList.toggle("active", b.dataset.fuelSub === sub));
  ["list", "stats", "charts", "map"].forEach((s) => $(`fuelSub-${s}`)?.classList.toggle("hidden", s !== sub));
  $("fuelFilterRow")?.classList.toggle("hidden", sub === "stats");
  $("fuelSearchWrap")?.classList.toggle("hidden", sub === "stats");
  const filtered = getFilteredFuelRows(state.data?.fuelio?.refuels || []);
  if (sub === "charts") renderFuelCharts(filtered);
  if (sub === "map") { renderFuelMap(filtered); invalidateMap("fuel"); }
}

function detectFuelBrand(station) {
  const s = String(station || "").toLowerCase();
  if (!s) return "Unknown";
  if (/indian\s*oil|iocl|\bxp\s*95\b|\bxp\s*100\b/.test(s)) return "IndianOil";
  if (/\bhp\b|hpcl|hindustan|\bpower\s*95\b/.test(s)) return "HPCL";
  if (/jio[\s-]*bp|reliance/.test(s)) return "Jio-bp";
  if (/\bbp\b|bpcl|bharat\s*petro|\bspeed\b/.test(s)) return "BPCL";
  if (/shell/.test(s)) return "Shell";
  if (/nayara|essar/.test(s)) return "Nayara";
  return "Other";
}

function getFilteredFuelRows(allRefuels) {
  const priv = isPrivacyMode();
  const activeFilter = state.fuelFilter || "all";
  const q = ($("fuelSearchInput")?.value || "").trim().toLowerCase();
  return (allRefuels || []).filter((r) => {
    if (activeFilter === "full" && (r.status_badge !== "full" && r.status_badge !== "baseline" && r.status_badge !== "first_full_after_missed")) return false;
    if (activeFilter === "partial" && r.status_badge !== "partial" && r.status_badge !== "incomplete") return false;
    if (activeFilter === "missed" && !r.missed_prev && r.status_badge !== "missed_prev") return false;
    if (activeFilter === "receipt" && !(r.attachments && r.attachments.length)) return false;
    if (activeFilter === "gps" && (r.lat == null || r.lon == null)) return false;
    if (!q) return true;
    const hay = `${r.event_time} ${priv ? "" : `${r.station || ""} ${r.notes || ""}`} ${r.fuel_type}`.toLowerCase();
    return hay.includes(q);
  });
}

function openReceiptLightbox(row) {
  const atts = row?.attachments || [];
  if (!atts.length) return;
  $("receiptLightboxTitle").textContent = `Receipt · Fill-Up #${row.id}`;
  $("receiptLightboxMeta").textContent = `${String(row.event_time || "").slice(0, 16)} · ${fmtINR(row.effective_cost_inr ?? row.cost_inr)} · ${atts.length} file${atts.length === 1 ? "" : "s"}`;
  const firstUrl = `/api/uploads/${encodeURIComponent(atts[0].filename)}`;
  if ($("receiptLightboxDownload")) $("receiptLightboxDownload").href = firstUrl;
  const body = $("receiptLightboxBody");
  if (body) {
    body.innerHTML = atts.map((a) => {
      const url = `/api/uploads/${esc(a.filename)}`;
      const isPdf = String(a.filename || "").toLowerCase().endsWith(".pdf") || String(a.mime_type || "").includes("pdf");
      return isPdf
        ? `<iframe src="${url}" title="Receipt PDF" class="receipt-lightbox-pdf"></iframe>`
        : `<img src="${url}" alt="Receipt image for fill-up ${esc(row.id)}" class="receipt-lightbox-img" />`;
    }).join("");
  }
  openOverlay("receiptLightboxModal", { focusEl: $("closeReceiptLightboxBtn") });
}

function csvSafeCell(v) {
  let s = String(v ?? "");
  if (/^[=+\-@\t\r]/.test(s)) s = `'${s}`;
  return `"${s.replaceAll('"', '""')}"`;
}

function switchTripSub(sub) {
  state.activeTripSub = sub;
  document.querySelectorAll("[data-trip-sub]").forEach((b) => b.classList.toggle("active", b.dataset.tripSub === sub));
  ["list", "weekly", "monthly", "compare"].forEach((s) => $(`tripSub-${s}`)?.classList.toggle("hidden", s !== sub));
  if (sub === "monthly") renderMonthlyTripsChart();
}

function renderHeader() {
  const d = state.data, f = d.fuelio, latest = d.latest, poller = d.poller || {};
  const priv = isPrivacyMode();
  const activeV = (f.vehicles || []).find((v) => String(v.id) === String(state.vehicleId)) || (f.vehicles || [])[0];
  if ($("headerVehicleTitle") && activeV) {
    const make = activeV.make && !String(activeV.name || "").toLowerCase().includes(String(activeV.make).toLowerCase()) ? `${activeV.make} ` : "";
    const fullName = `${make}${activeV.name || activeV.model || "My Vehicle"}`.trim();
    $("headerVehicleTitle").textContent = priv ? maskText(fullName) : fullName;
  }
  applyVehicleAccent(activeV?.id || state.vehicleId || 1);
  $("vehicleSelect").innerHTML = (f.vehicles || []).map((v) =>
    `<option value="${v.id}" ${String(v.id) === String(state.vehicleId || activeV?.id) ? "selected" : ""}>${esc(priv ? maskText(v.model || v.name) : (v.model || v.name))}${v.plate && !priv ? " · " + esc(v.plate) : ""}</option>`
  ).join("");
  const multiVeh = (f.vehicles || []).length > 1;
  $("vehicleSelect").classList.toggle("hidden", !multiVeh);
  $("headerVehicleTitle")?.classList.toggle("hide-sm", multiVeh);
  syncPrivacyUI();

  renderHeaderStats(d, f, poller);
}

function renderActivity(latest) {
  const act = latest ? latest.activity : "unknown";
  const vehStale = Boolean(latest) && stalePin({location_time:latest.vehicle_time});
  const bMap = {
    driving: ["badge-ok", "bg-emerald-500 pulse-dot", "Driving"],
    idle: ["badge-warn", "bg-amber-500", "Idle"],
    parked: ["badge-accent", "bg-indigo-400", "Parked"],
    sleeping: ["", "bg-slate-400", "Sleep"],
    unknown: ["", "bg-slate-400", "Waiting"],
  };
  const [bCls, dCls, txt] = bMap[act] || bMap.unknown;
  $("activityBadge").className = `badge ${vehStale ? "badge-warn" : bCls}`;
  $("activityDot").className = `w-1.5 h-1.5 rounded-full ${vehStale ? "bg-amber-500" : dCls}`;
  const actText = vehStale ? `${txt} · stale` : txt;
  $("activityText").textContent = actText;
  $("activityBadge").setAttribute("aria-label", `Vehicle status: ${actText}`);
  $("activityBadge").title = latest ? `Last vehicle reading: ${latest.vehicle_time} IST (${relativeAge(latest.vehicle_time)})` : "Waiting for telemetry";

  $("vehicleTimeLabel").textContent = latest ? latest.vehicle_time : "—";
  $("relativeAgeLabel").textContent = latest ? relativeAge(latest.vehicle_time) : "waiting";
}

function renderHeaderStats(d, f, poller) {
  $("snapshotCountBadge").textContent = `${d.analytics.total_snapshots} readings`;
  const fuelCount = Number(f?.stats?.fill_count ?? 0);
  const tripCount = Number(f?.stats?.all_trips_count ?? 0);
  const trashCnt = Number(d.trash_count || 0);
  $("tabFuelCount").textContent = `${fuelCount}`;
  $("tabFuelCount").classList.toggle("hidden", fuelCount === 0);
  $("tabJourneyCount").textContent = `${tripCount}`;
  $("tabJourneyCount").classList.toggle("hidden", tripCount === 0);
  $("trashBadge").textContent = `${trashCnt}`;
  $("trashBadge").classList.toggle("hidden", trashCnt === 0);
  updateMoreAlertDot();

  const managed = d.backups?.integrity === "turso-managed";
  const dbOk = managed || d.backups?.integrity === "ok";
  $("healthChip").className = `font-semibold ${dbOk ? "text-ok" : "text-danger"}`;
  $("healthChip").textContent = managed ? "Turso" : dbOk ? "DB OK" : "DB WARN";

  const autoOn = Boolean(d.settings.auto_poll_enabled);
  const autoBtn = $("autoPollToggleBtn");
  autoBtn.classList.toggle("paused", !autoOn);
  autoBtn.textContent = autoOn ? "Auto" : "Paused";
  $("unitToggleBtn").textContent = state.unit === "imperial" ? "Units: mi" : "Units: km";

  updateCountdowns();

  if (poller.last_error) {
    if (poller.last_error !== dismissedErrorMsg) {
      showBanner(`Bluelink warning: ${poller.last_error}`, "warning");
    }
  } else {
    dismissedErrorMsg = "";
    if ($("statusBannerText")?.textContent?.startsWith("Bluelink warning:")) hideBanner();
  }
}

function updateCountdowns() {
  const hasData = Boolean(state.data);
  const autoOn = Boolean(state.data?.settings?.auto_poll_enabled);
  const scheduler = state.data?.poller?.scheduler;
  const scheduleLabel = !hasData ? "Checking" : scheduler === "cloud" ? "Cloud · scheduled" :
    scheduler === "adaptive" ? "Adaptive" : demoMode ? "Demo" : "Manual only";
  const totalS = Math.max(15, Number(state.data?.poller?.interval_s || 180));
  const remS = state.nextPollIn !== null ? Math.max(0, state.nextPollIn) : 0;

  if ($("nextPollBadge")) {
    $("nextPollBadge").textContent = !hasData ? "—" : (autoOn && state.nextPollIn !== null ? `${remS}s / ${totalS}s` : (autoOn ? scheduleLabel : "Paused"));
  }
  for (const id of ["autoPollToggleBtn", "drawerAutoBtn"]) {
    const btn = $(id);
    const label = !hasData ? "—" : !autoOn ? "Paused" : scheduler === "cloud" ? "Cloud" :
      state.nextPollIn != null ? `${remS}s` : scheduler === "manual" ? "Manual" : "Auto";
    btn.textContent = settingsPending ? "Saving…" : id === "drawerAutoBtn" ? `Auto sync · ${label}` : label;
    btn.disabled = settingsPending || !connectedVehicle() || demoMode || !navigator.onLine;
    btn.setAttribute("aria-pressed", String(hasData && autoOn));
  }
  const poller = state.data?.poller;
  renderActivity(state.data?.latest);
  const pin = state.data?.smart?.parking;
  const parkBtnEl = $("quickParkMapsBtn");
  if (pin && pin.is_parked && !isPrivacyMode()) {
    const stale = stalePin(pin);
    const lagMin = gpsLagMin(pin, state.data?.latest);
    const suffix = stale ? " · stale" : (lagMin != null ? " · lagging" : "");
    const hintTitle = gpsStatusTitle(pin, state.data?.latest, stale, lagMin);
    const label = pin.location_time ? relativeAge(pin.location_time) : "time unknown";
    if (parkBtnEl && !parkBtnEl.classList.contains("hidden")) {
      parkBtnEl.textContent = "Vehicle location · " + label + suffix + " →";
      parkBtnEl.title = hintTitle;
    }
    if ($("kpiDustSub").dataset.ageTs) {
      $("kpiCtx2Label").textContent = (stale || lagMin != null) ? "Last known" : "Vehicle GPS";
      $("kpiDustSub").dataset.ageSuffix = suffix;
      $("kpiDustSub").classList.toggle("text-warn", stale || lagMin != null);
      $("kpiDustSub").classList.toggle("text-muted", !stale && lagMin == null);
      $("kpiDustSub").title = hintTitle;
    }
  }
  const alertTime = $("alertReadingTime");
  if (alertTime) {
    const ts = state.data?.latest?.vehicle_time;
    alertTime.textContent = "Vehicle alerts · " + relativeAge(ts) + (stalePin({location_time:ts}) ? " · stale" : "");
  }
  const age = state.data?.latest ? relativeAge(state.data.latest.vehicle_time) : "Waiting";
  const sync = poller?.last_heartbeat ? relativeAge(poller.last_heartbeat) : "Unknown";
  $("mobileSync").textContent = !hasData
    ? (!navigator.onLine ? "Offline · waiting for connection" : "Connecting to telemetry…")
    : `${$("activityText").textContent} · ${age} · Sync ${sync} · ${autoOn ? scheduleLabel : "Paused"}`;
  $("lastCloudSync").textContent = poller?.last_heartbeat ? relativeAge(poller.last_heartbeat) : "No sync yet";
  $("lastScheduled").textContent = scheduler === "cloud" ? (poller.scheduled_at ? relativeAge(poller.scheduled_at) : "Not recorded") : scheduleLabel;
  if ($("pollHealthLabel")) {
    const refTs = scheduler === "cloud" ? (poller?.scheduled_at || poller?.last_heartbeat) : poller?.last_heartbeat;
    const refMs = parseIstMs(refTs);
    if (!Number.isFinite(refMs)) {
      $("pollHealthLabel").textContent = "Waiting";
      $("pollHealthLabel").className = "text-muted tabular-nums";
    } else {
      const gapMin = Math.max(0, Math.round((Date.now() - refMs) / 60000));
      if (gapMin > 30) {
        $("pollHealthLabel").textContent = `Lagging (${gapMin}m gap)`;
        $("pollHealthLabel").className = "text-warn tabular-nums";
        $("pollHealthLabel").title = "No scheduled cloud poll recorded in the last 30 min.";
      } else {
        $("pollHealthLabel").textContent = `OK (${gapMin}m ago)`;
        $("pollHealthLabel").className = "text-ok tabular-nums";
        $("pollHealthLabel").title = "Polling pipeline healthy. Vehicle reading may still be older if car is sleeping/cached.";
      }
    }
  }
  $("gpsAge").textContent = isPrivacyMode() ? "Hidden" : relativeAge(state.data?.latest?.location_time);
  const slaBar = $("freshnessSlaBar"), slaLabel = $("freshnessSlaLabel");
  if (slaBar && slaLabel) {
    const vtMs = parseIstMs(state.data?.latest?.vehicle_time);
    const ageMin = Number.isFinite(vtMs) ? Math.max(0, (Date.now() - vtMs) / 60000) : Infinity;
    const isOff = !navigator.onLine;
    if (isOff) {
      slaBar.style.width = "100%";
      slaBar.className = "freshness-sla-fill is-stale";
      slaLabel.className = "badge badge-danger tabular-nums";
      slaLabel.textContent = "Offline";
    } else if (!Number.isFinite(ageMin)) {
      slaBar.style.width = "20%";
      slaBar.className = "freshness-sla-fill is-warn";
      slaLabel.className = "badge tabular-nums";
      slaLabel.textContent = "Waiting";
    } else if (ageMin <= 15) {
      slaBar.style.width = `${Math.max(35, 100 - ageMin * 2)}%`;
      slaBar.className = "freshness-sla-fill";
      slaLabel.className = "badge badge-ok tabular-nums";
      slaLabel.textContent = "Fresh";
    } else if (ageMin <= 60) {
      slaBar.style.width = `${Math.max(25, 85 - ageMin)}%`;
      slaBar.className = "freshness-sla-fill is-warn";
      slaLabel.className = "badge badge-warn tabular-nums";
      slaLabel.textContent = "Aging";
    } else {
      slaBar.style.width = "18%";
      slaBar.className = "freshness-sla-fill is-stale";
      slaLabel.className = "badge badge-danger tabular-nums";
      slaLabel.textContent = "Stale";
    }
  }
  syncDrawerQuickState();
  updateMoreAlertDot();
  const fuelAgeEl = $("kpiFuelAge");
  if (fuelAgeEl && fuelAgeEl.dataset.ageTs) fuelAgeEl.textContent = `read ${relativeAge(fuelAgeEl.dataset.ageTs)}`;
  const dustSubEl = $("kpiDustSub");
  if (dustSubEl && dustSubEl.dataset.ageTs && !isPrivacyMode()) {
    dustSubEl.textContent = `${relativeAge(dustSubEl.dataset.ageTs)}${dustSubEl.dataset.ageSuffix || ""}`;
  }
  const ajEl = $("activeJourneySummary");
  if (ajEl && ajEl.dataset.startMs && !$("activeJourneyBanner")?.classList.contains("hidden")) {
    const liveMin = Math.max(Number(ajEl.dataset.baseDur || 0), Math.round((Date.now() - Number(ajEl.dataset.startMs)) / 60000));
    const pingTxt = ajEl.dataset.pingTs ? ` · ping ${relativeAge(ajEl.dataset.pingTs)}` : "";
    ajEl.textContent = `${ajEl.dataset.prefix || ""}${fmtDur(liveMin)} elapsed${ajEl.dataset.fuelTxt || ""}${pingTxt}`;
  }
  const lptEl = $("livePhoneTripSummary");
  if (lptEl && lptEl.dataset.fetchedMs && !$("livePhoneTripBanner")?.classList.contains("hidden")) {
    const ageNow = Math.max(0, Number(lptEl.dataset.baseAgeS || 0) + Math.floor((Date.now() - Number(lptEl.dataset.fetchedMs)) / 1000));
    const liveTxt = `${lptEl.dataset.prefix || ""} · ${ageNow}s ago`;
    lptEl.textContent = liveTxt;
    const lptLogEl = $("livePhoneTripLogSummary");
    if (lptLogEl && !$("livePhoneTripBannerLog")?.classList.contains("hidden")) lptLogEl.textContent = liveTxt;
  }
  const ring = $("pollProgressRing");
  if (ring) {
    const pct = autoOn && state.nextPollIn !== null ? Math.max(0, Math.min(1, (totalS - remS) / totalS)) : 0;
    ring.setAttribute("stroke-dasharray", RING_CIRC.toFixed(2));
    ring.setAttribute("stroke-dashoffset", String((RING_CIRC * (1 - pct)).toFixed(2)));
  }

  const label = state.forceCooldown > 0 ? `Wake (${state.forceCooldown}s)` :
    wakeUncertain ? "Check status first" : "Wake car";
  if (state.remoteCooldown > 0) {
    state.remoteCooldown = Math.max(0, state.remoteCooldown - 1);
    const rcEl = $("remoteCooldownNote");
    if (rcEl) rcEl.textContent = state.remoteCooldown > 0 ? `Cooldown: ${state.remoteCooldown}s` : "";
    if (pendingRemoteAction) syncRemoteSendState();
  }
  const ws = getWakeSafety();
  const wakeReason = demoMode ? "Exit Demo Mode to wake your real vehicle."
    : !connectedVehicle() ? "Primary Bluelink vehicle only."
    : !navigator.onLine ? "Reconnect to wake vehicle."
    : state.forceCooldown > 0 ? `12V safety cooldown: ${state.forceCooldown}s remaining.`
    : wakeUncertain ? "Last wake result was uncertain — click Refresh first."
    : ws.lowBlocked ? `12V battery ${ws.pct}% is below ${ws.minPct}% floor — click for details.`
    : ws.budgetExhausted ? `Daily wake budget reached (${ws.budget}/24h) — click for details.`
    : `Wake vehicle modem for live pull (${ws.budgetRem}/${ws.budget} wakes left in 24h).`;
  for (const id of ["forceWakeBtn", "drawerWakeBtn"]) {
    const b = $(id);
    if (b) {
      b.disabled = wakeBlocked();
      b.title = wakeReason;
    }
  }
  syncWakeProceedState();
  if ($("wakeConfirmProceedBtn")) $("wakeConfirmProceedBtn").title = wakeReason;
  $("forceWakeText").textContent = label;
  $("drawerWakeBtn").textContent = label + " · Uses 12V";
  for (const id of ["refreshCachedBtn", "refreshMaintenanceBtn"])
    $(id).disabled = !connectedVehicle() || demoMode || !navigator.onLine || Boolean(pollRequest);
  for (const id of ["quickAddFuelBtn","quickAddTripBtn","openAddRefuelBtn","openAddTripBtn"])
    $(id).disabled = !state.data || Boolean(pendingSelection);
}

function renderDraftRefuelsBanner() {
  const box = $("draftRefuelsBanner");
  if (!box) return;
  const drafts = demoMode ? [] : (state.data?.fuelio?.draft_refuels || []);
  if (!drafts.length) { box.classList.add("hidden"); box.innerHTML = ""; return; }
  box.classList.remove("hidden");
  box.innerHTML = drafts.map((d) => {
    const stText = d.station ? ` · near ${esc(maskStation(d.station))}` : "";
    const dteText = (d.range_before_km != null && d.range_after_km != null) ? ` · DTE ${fmtDist(d.range_before_km, 0)}→${fmtDist(d.range_after_km, 0)}` : "";
    const estL = d.est_liters_from_pct != null ? ` (~${fmtVol(d.est_liters_from_pct, 1)})` : "";
    return `
    <div class="fuel-draft-banner px-4 py-3 text-xs flex flex-wrap items-center justify-between gap-3">
      <div class="flex items-center gap-2.5 min-w-0">
        <span class="text-accent shrink-0">${icon("fuel", 15)}</span>
        <div class="min-w-0">
          <div class="font-semibold text-primary">Refuel detected: +${d.added_pct ?? "?"}%${estL} at ${fmtDist(d.odometer_km, 0)}</div>
          <div class="text-[11px] text-secondary tabular-nums">${esc(String(d.event_time || "").slice(0, 16))}${stText}${dteText}</div>
        </div>
      </div>
      <div class="flex items-center gap-1.5 shrink-0">
        <button type="button" class="btn btn-primary btn-sm" data-confirm-draft="${d.id}">Confirm Fill-Up</button>
        <button type="button" class="btn btn-sm btn-ghost" data-revision="${d.edit_revision ?? 0}" data-dismiss-draft="${d.id}">Dismiss</button>
      </div>
    </div>`;
  }).join("");
  box.querySelectorAll("[data-confirm-draft]").forEach((b) => b.onclick = () => {
    const row = drafts.find((x) => x.id === Number(b.dataset.confirmDraft));
    if (row) openRefuelModal(row, true);
  });
  box.querySelectorAll("[data-dismiss-draft]").forEach((b) => b.onclick = async () => {
    if (b.disabled) return;
    b.disabled = true;
    try {
      const r = await fetch(`/api/refuels/${b.dataset.dismissDraft}/dismiss?revision=${b.dataset.revision}`, { method: "POST" });
      if (r.status === 401 && !demoMode) {
        window.location.href = "/login";
        return;
      }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) {
        applyDashboard(j.dashboard);
        showToast("Draft dismissed.", "info");
      } else {
        showToast(j.error || `Failed to dismiss draft (HTTP ${r.status}).`, "warning");
      }
    } catch {
      showToast("Network error while dismissing draft.", "danger");
    } finally {
      b.disabled = false;
    }
  });
}

function renderAlerts() {
  const rank = { danger: 0, warning: 1, info: 2 };
  const alerts = [...(state.data?.analytics?.alerts || [])].sort((a, b) => (rank[a.level] ?? 9) - (rank[b.level] ?? 9));
  const box = $("alertsStrip");
  if (!box) return;
  if (!alerts.length) { box.classList.add("hidden"); return; }
  box.classList.remove("hidden");
  const vt = state.data?.latest?.vehicle_time;
  const ageHdr = `<div id="alertReadingTime" class="text-[11px] text-muted px-1 tabular-nums">Vehicle alerts · ${esc(relativeAge(vt))}${stalePin({location_time:vt}) ? " · stale" : ""}</div>`;
  const resolveAlertTab = (a) => {
    const k = `${a.title || ""} ${a.detail || ""}`.toLowerCase();
    if (/12v|battery|service|oil|brake|washer/.test(k)) return "health";
    if (/tyre|tire|psi|insurance|puc|doc/.test(k)) return "vault";
    if (/fuel|tank|reserve/.test(k)) return "fuel";
    if (/gps|stale|location/.test(k)) return "_freshness";
    return "health";
  };
  box.innerHTML = ageHdr + alerts.map((a) => {
    const target = resolveAlertTab(a);
    return `
    <button type="button" data-alert-target="${esc(target)}" class="card alert-row-btn px-3.5 py-2.5 text-xs flex items-center gap-2.5" style="border-color:${a.level === "danger" ? "var(--danger-border)" : a.level === "warning" ? "var(--warn-border)" : "var(--border-accent)"};background:${a.level === "danger" ? "var(--danger-bg)" : a.level === "warning" ? "var(--warn-bg)" : "var(--accent-soft)"}">
      <span class="${a.level === "danger" ? "text-danger" : a.level === "warning" ? "text-warn" : "text-accent"}" aria-hidden="true">${icon("alert", 14)}</span>
      <span class="text-primary flex-1"><strong>${esc(maskText(a.title))}:</strong> <span class="text-secondary">${esc(maskText(a.detail))}</span></span>
      <span class="text-muted shrink-0" aria-hidden="true">→</span>
    </button>`;
  }).join("");
  box.querySelectorAll("[data-alert-target]").forEach((btn) => {
    btn.onclick = () => {
      if (btn.dataset.alertTarget === "_freshness") $("freshnessTrigger")?.click();
      else switchTab(btn.dataset.alertTarget);
    };
  });
}

function renderTankSegments(pct) {
  const host = $("kpiTankSegments");
  if (!host) return;
  const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
  const segClass = clamped <= 15 ? "danger" : clamped <= 28 ? "warn" : "";
  const segs = host.querySelectorAll(".tank-seg");
  segs.forEach((seg, i) => {
    seg.className = `tank-seg ${segClass}`;
    const fill = Math.max(0, Math.min(100, (clamped - i * 10) * 10));
    const span = seg.querySelector("span");
    if (span) span.style.width = `${fill}%`;
  });
}

const _parkGeoCache = new Map();
const _parkGeoPending = new Set();

function clearParkGeoCache() {
  _parkGeoCache.clear();
  _parkGeoPending.clear();
}

function stalePin(pin) {
  const age = Date.now() - parseIstMs(pin?.location_time);
  return !Number.isFinite(age) || age < -300000 || age > 1800000;
}

function gpsLagMin(pin, latest = state.data?.latest) {
  const vt = parseIstMs(latest?.vehicle_time);
  const lt = parseIstMs(pin?.location_time);
  if (!Number.isFinite(vt) || !Number.isFinite(lt)) return null;
  const lag = (vt - lt) / 60000;
  return lag > 15 ? Math.round(lag) : null;
}

function gpsStatusTitle(pin, latest, stale, lagMin) {
  const locTs = pin?.location_time;
  if (!locTs) return "Time unknown";
  if (lagMin != null) {
    const vehTs = latest?.vehicle_time ? ` vs ${latest.vehicle_time} IST` : "";
    return `Cloud pin lagging ${fmtDur(lagMin)} behind car status (${locTs} IST${vehTs}). Tap the car-location icon in the Bluelink app to refresh GPS.`;
  }
  return stale
    ? `Last recorded GPS fix: ${locTs} IST (matches car status time).`
    : `GPS updated ${locTs} IST`;
}

function resolveParkPlaceLabel(lat, lon) {
  const key = `${Number(lat).toFixed(4)},${Number(lon).toFixed(4)}`;
  if (_parkGeoCache.has(key)) return _parkGeoCache.get(key);
  if (onlineMaps() && !demoMode && navigator.onLine && !_parkGeoPending.has(key)) {
    _parkGeoPending.add(key);
    fetch("/api/geocode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ lat: Number(lat), lon: Number(lon) }),
    })
      .then((r) => (r.ok ? r.json() : null))
      .then((j) => {
        if (j?.place_name && !isPrivacyMode()) {
          if (_parkGeoCache.size >= 50) {
            const oldest = _parkGeoCache.keys().next().value;
            _parkGeoCache.delete(oldest);
          }
          _parkGeoCache.set(key, j.place_name);
          const pin = state.data?.smart?.parking;
          if (onlineMaps() && !demoMode && pin?.is_parked && !pin.geofence &&
              pin.lat === lat && pin.lon === lon && $("kpiDust")) {
            $("kpiDust").textContent = j.place_name;
            $("kpiDust").title = j.place_name;
          }
        }
      })
      .catch(() => {})
      .finally(() => _parkGeoPending.delete(key));
  }
  return `${Number(lat).toFixed(4)}, ${Number(lon).toFixed(4)}`;
}

function setLocationTileInteractive(canOpen) {
  const locTile = $("kpiLocationTile");
  if (!locTile) return;
  locTile.classList.toggle("cursor-pointer", canOpen);
  locTile.classList.toggle("card-hover", canOpen);
  if (canOpen) {
    locTile.setAttribute("role", "button");
    locTile.setAttribute("tabindex", "0");
    locTile.setAttribute("aria-label", "Open parked vehicle location in Maps");
    locTile.onclick = () => $("quickParkMapsBtn")?.click();
    locTile.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); $("quickParkMapsBtn")?.click(); } };
  } else {
    locTile.removeAttribute("role");
    locTile.removeAttribute("tabindex");
    locTile.removeAttribute("aria-label");
    locTile.onclick = null;
    locTile.onkeydown = null;
  }
}

function renderOverview() {
  const d = state.data || {}, f = d.fuelio || {}, fStats = f.stats || {}, latest = d.latest, an = d.analytics || {}, yir = f.year_in_review || {}, sm = d.smart || {};
  const priv = isPrivacyMode();
  const vehicles = f.vehicles || [];
  const primaryVeh = vehicles[0];
  const isBluelinkVeh = sm.is_bluelink_vehicle !== false;
  const activeVeh = vehicles.find((v) => String(v.id) === String(state.vehicleId || primaryVeh?.id)) || primaryVeh;
  const npNote = $("homeNonPrimaryNote");
  if (npNote) {
    const showNp = !isBluelinkVeh && primaryVeh && activeVeh;
    npNote.classList.toggle("hidden", !showNp);
    if (showNp) {
      const pLabel = maskText(primaryVeh.name || primaryVeh.model || "the connected vehicle");
      const aLabel = maskText(activeVeh.name || activeVeh.model || "the selected vehicle");
      npNote.textContent = `Vehicle readings and alerts come from ${pLabel}. Logs and reports are for ${aLabel}.`;
    }
  }
  const vTitle = ($("headerVehicleTitle")?.textContent || "Car OS").trim();
  $("yirBannerTitle").textContent = `Your ${yir.year || new Date().getFullYear()} in ${vTitle}`;
  const yirFills = Number(yir.fill_count ?? 0);
  const yirTrips = Number(yir.trip_count ?? 0);
  $("yirBannerSub").textContent = `${yirFills} fill-up${yirFills === 1 ? "" : "s"} · ${yirTrips} trip${yirTrips === 1 ? "" : "s"} · Avg ${fmtEcon(yir.avg_kml)}`;
  if ($("yirStatLiters")) $("yirStatLiters").textContent = fmtVol(yir.total_liters, 1);
  if ($("yirStatSpend")) $("yirStatSpend").textContent = fmtINR(yir.fuel_spend_inr);
  if ($("yirStatDist")) $("yirStatDist").textContent = fmtDist(yir.trip_distance_km, 1);

  const aj = isBluelinkVeh ? an.active_journey : null;
  $("activeJourneyBanner").classList.toggle("hidden", !aj);
  if (aj) {
    const ajMs = parseIstMs(aj.start_time);
    const istDateKey = (ms) => new Date(ms).toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
    const sameDay = Number.isFinite(ajMs) && istDateKey(ajMs) === istDateKey(Date.now());
    const ajStart = Number.isFinite(ajMs)
      ? (sameDay
          ? new Date(ajMs).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "numeric", minute: "2-digit" })
          : new Date(ajMs).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "numeric", month: "short", hour: "numeric", minute: "2-digit" }))
      : String(aj.start_time || "");
    const liveMin = Number.isFinite(ajMs) ? Math.max(Number(aj.duration_min || 0), Math.round((Date.now() - ajMs) / 60000)) : aj.duration_min;
    const avgKml = Number(fStats.weighted_avg_kml || 0);
    const estFuel = avgKml > 0 && aj.distance_km > 0 ? ` · ~${fmtVol(Number(aj.distance_km) / avgKml, 1)}` : "";
    const pingAge = latest?.vehicle_time ? ` · ping ${relativeAge(latest.vehicle_time)}` : "";
    const ajPrefix = `Started ${ajStart} · ${fmtDist(aj.distance_km)} · `;
    const ajEl = $("activeJourneySummary");
    ajEl.dataset.prefix = ajPrefix;
    ajEl.dataset.startMs = Number.isFinite(ajMs) ? String(ajMs) : "";
    ajEl.dataset.baseDur = String(aj.duration_min || 0);
    ajEl.dataset.fuelTxt = estFuel;
    ajEl.dataset.pingTs = latest?.vehicle_time || "";
    ajEl.textContent = `${ajPrefix}${fmtDur(liveMin)} elapsed${estFuel}${pingAge}`;
  }

  const rawLpt = !priv && state.data?.feature_flags?.hybrid_gps ? state.data?.live_phone_trip : null;
  const lpt = rawLpt && rawLpt.active !== false && rawLpt.fixes != null ? rawLpt : null;
  const lptPrefix = lpt ? `${fmtDur(lpt.elapsed_min)}${lpt.last_speed_kmh != null ? ` · ${fmtSpeed(lpt.last_speed_kmh)}` : ""} · ${lpt.fixes} fixes` : "";
  const lptText = lpt ? `${lptPrefix} · ${Number(lpt.age_s || 0)}s ago` : "";
  $("livePhoneTripBanner")?.classList.toggle("hidden", !lpt);
  if (lpt && $("livePhoneTripSummary")) {
    const lptEl = $("livePhoneTripSummary");
    lptEl.dataset.prefix = lptPrefix;
    lptEl.dataset.baseAgeS = String(lpt.age_s || 0);
    lptEl.dataset.fetchedMs = String(Date.now());
    lptEl.textContent = lptText;
    if ($("livePhoneTripBadge")) $("livePhoneTripBadge").textContent = lpt.state === "live" ? "Live" : "Recent";
  }
  $("livePhoneTripBannerLog")?.classList.toggle("hidden", !lpt);
  if (lpt && $("livePhoneTripLogSummary")) {
    const lptLogEl = $("livePhoneTripLogSummary");
    lptLogEl.dataset.prefix = lptPrefix;
    lptLogEl.dataset.baseAgeS = String(lpt.age_s || 0);
    lptLogEl.dataset.fetchedMs = String(Date.now());
    lptLogEl.textContent = lptText;
  }

  $("openRemoteBtn")?.classList.toggle("hidden", !state.data?.feature_flags?.bluelink_remote_controls || !isBluelinkVeh);
  const parkBtn = $("quickParkMapsBtn");
  const pinBtn = $("quickPinPillarBtn");
  const canParkAct = Boolean(sm.parking?.is_parked && !priv);
  if (pinBtn) pinBtn.classList.toggle("hidden", !canParkAct || demoMode);
  if (parkBtn) {
    const showPark = Boolean(sm.parking?.is_parked && sm.parking?.google_maps_url && !priv);
    parkBtn.classList.toggle("hidden", !showPark);
    if (showPark) {
      const pStale = stalePin(sm.parking);
      const pLag = gpsLagMin(sm.parking, latest);
      const pSuffix = pStale ? " · stale" : (pLag != null ? " · lagging" : "");
      parkBtn.href = sm.parking.google_maps_url;
      const ageLabel = sm.parking.location_time ? `${relativeAge(sm.parking.location_time)}${pSuffix}` : "time unknown";
      parkBtn.textContent = `Vehicle location · ${ageLabel} →`;
      parkBtn.title = gpsStatusTitle(sm.parking, latest, pStale, pLag);
    }
    else { parkBtn.removeAttribute("href"); parkBtn.removeAttribute("title"); }
  }

  if (latest) {
    const fp = latest.fuel_pct_smoothed ?? latest.fuel_pct ?? null;
    const isParked = latest.activity === "parked" || latest.activity === "sleeping";
    $("kpiOdo").textContent = latest.odometer_km != null
      ? `${(Number(latest.odometer_km) * (state.unit === "imperial" ? 0.621371 : 1)).toLocaleString("en-IN", { minimumFractionDigits: 1, maximumFractionDigits: 1 })} ${state.unit === "imperial" ? "mi" : "km"}`
      : "—";
    const midLabelMap = { drive: "Drive", refuel: "Refuel", accum: "Acc" };
    const midValMap = { drive: latest.avg_drive_kml, refuel: latest.avg_refuel_kml, accum: latest.avg_accum_kml };
    const chosenMid = midValMap[midMode] && midValMap[midMode] > 0 ? fmtEcon(midValMap[midMode]) : null;
    const sinceTxt = isBluelinkVeh && an.since_refuel_km != null ? `Since fill ${fmtDist(an.since_refuel_km, 1)}` : null;
    const midTxt = `${midLabelMap[midMode]} ${chosenMid || "—"}`;
    $("kpiOdoSub").textContent = sinceTxt ? `${midTxt} · ${sinceTxt}` : midTxt;
    document.querySelectorAll("[data-mid-mode]").forEach((btn) => {
      const act = btn.dataset.midMode === midMode;
      btn.classList.toggle("is-active", act);
      btn.setAttribute("aria-pressed", String(act));
    });

    $("kpiFuel").textContent = fp !== null ? `${fp}%` : "—";
    const tankMeter = $("kpiTankMeter");
    if (tankMeter) {
      if (fp === null) tankMeter.removeAttribute("aria-valuenow");
      else tankMeter.setAttribute("aria-valuenow", String(fp));
      tankMeter.setAttribute("aria-valuetext", fp !== null ? `${fp}% fuel remaining` : "Fuel level unavailable");
    }
    if ($("kpiFuelLitersTag")) {
      $("kpiFuelLitersTag").textContent = isBluelinkVeh && an.fuel_remaining_l_est != null ? `~${fmtVol(an.fuel_remaining_l_est, 1)}` : "—";
      $("kpiFuelLitersTag").className = `badge tabular-nums ${fp === null ? "" : fp <= 15 ? "badge-danger" : fp <= 28 ? "badge-warn" : "badge-ok"}`.trim();
    }
    if ($("kpiMidDteMini")) $("kpiMidDteMini").textContent = fmtDist(latest.range_km, 0);
    const realDte = isBluelinkVeh ? sm.range_comparison?.real_world_dte_km : null;
    if ($("kpiRealDteMini")) $("kpiRealDteMini").textContent = realDte != null ? fmtDist(realDte, 0) : "—";
    const deltaPill = $("kpiRangeDeltaPill");
    if (deltaPill) {
      if (realDte != null && latest.range_km != null) {
        const diff = Math.round(realDte - latest.range_km);
        deltaPill.textContent = `${diff > 0 ? "+" : ""}${fmtDist(diff, 0)}`;
        deltaPill.className = `badge tabular-nums range-delta-pill ${diff < -40 ? "badge-warn" : diff >= 0 ? "badge-ok" : ""}`.trim();
      } else {
        deltaPill.classList.add("hidden");
      }
    }
    const rc = isBluelinkVeh ? (sm.range_comparison || {}) : {};
    const ageHtml = latest.vehicle_time ? ` · <span id="kpiFuelAge" data-age-ts="${esc(latest.vehicle_time)}">read ${esc(relativeAge(latest.vehicle_time))}</span>` : "";
    const smoothedTag = (fp !== null && latest.fuel_pct != null && latest.fuel_pct !== fp) ? ` · smoothed (raw ${esc(latest.fuel_pct)}%)` : "";
    if (rc.km_to_reserve === 0 && fp !== null) {
      $("kpiFuelSub").innerHTML = `Refuel soon (at reserve)${smoothedTag}${ageHtml}`;
    } else if (rc.days_to_refuel != null && rc.predicted_refuel_date) {
      $("kpiFuelSub").innerHTML = `Next fill ~${esc(rc.days_to_refuel)}d (${esc(rc.predicted_refuel_date)})${smoothedTag}${ageHtml}`;
    } else if (realDte != null) {
      $("kpiFuelSub").innerHTML = `Need more recent driving data for a fill date${smoothedTag}${ageHtml}`;
    } else if (fp !== null && latest.fuel_pct != null && latest.fuel_pct !== fp) {
      $("kpiFuelSub").innerHTML = `Smoothed from raw ${esc(latest.fuel_pct)}%${ageHtml}`;
    } else if (!isBluelinkVeh) {
      $("kpiFuelSub").innerHTML = `Primary vehicle tank${ageHtml}`;
    } else {
      $("kpiFuelSub").innerHTML = `Bluelink reading${ageHtml}`;
    }
    $("kpiFuelSub").title = (fp !== null && latest.fuel_pct !== null && latest.fuel_pct !== fp)
      ? `Smoothed from raw ${latest.fuel_pct}% (tank-slosh filtered)`
      : "Matches raw Bluelink tank sensor";
    renderTankSegments(fp ?? 0);
    if ($("kpiTankSegments")) $("kpiTankSegments").style.opacity = fp == null ? "0.35" : "1";

    $("kpiEcon").textContent = fmtEcon(fStats.weighted_avg_kml);
    $("kpiEconSub").textContent = fStats.last_kml != null
      ? `Last ${fmtEcon(fStats.last_kml)} · Best ${fmtEcon(fStats.best_kml)}`
      : (fStats.best_kml != null ? `Best ${fmtEcon(fStats.best_kml)}` : "Log 2 full fills to compute");

    const batt = latest.battery_12v_pct;
    const warnLvl = Number(d.settings?.low_12v_alert_pct ?? latest.battery_warning_level ?? 75);
    const bf = d.feature_flags?.battery_forecast !== false ? sm.battery_forecast : null;
    $("kpiBattery").textContent = batt !== null && batt !== undefined ? `${batt}%` : "—";
    const low = batt != null && batt <= warnLvl;
    const batteryDetails = [low ? `Low charge (≤ ${warnLvl}%)` : `Warn ≤ ${warnLvl}%`];
    if (bf?.drop_pct_per_day != null) {
      batteryDetails.push(bf.drop_pct_per_day === 0 ? "Stable" : `−${bf.drop_pct_per_day}%/d`);
      if (!low && bf.days_to_warning != null) batteryDetails.push(`~${bf.days_to_warning}d left`);
      if (bf.confidence && bf.confidence !== "none") batteryDetails.push(`${bf.confidence} conf.`);
    } else if (an.parked_drain_pct != null) {
      batteryDetails.push(`Drain ${an.parked_drain_pct}% / ${an.parked_hours}h`);
    }
    $("kpiBatterySub").textContent = batteryDetails.join(" · ");
    $("kpiBatterySub").title = batteryDetails.join(" · ");
    const arc = $("kpiBatteryArc");
    if (arc) {
      const pct = batt !== null && batt !== undefined ? Math.max(0, Math.min(100, batt)) : 0;
      arc.setAttribute("stroke-dashoffset", String((BATT_CIRC * (1 - pct / 100)).toFixed(2)));
      const battState = batt === null || batt === undefined ? "none" : batt <= warnLvl ? "danger" : batt <= warnLvl + 10 ? "warn" : "ok";
      arc.setAttribute("stroke", battState === "danger" ? "var(--danger)" : battState === "warn" ? "var(--warn)" : battState === "ok" ? "var(--ok)" : "var(--ring-track)");
      if (arc.parentElement) arc.parentElement.dataset.state = battState;
    }
    const warnDot = $("kpiBatteryWarnDot");
    if (warnDot) {
      const cl = Math.max(0, Math.min(100, warnLvl));
      const ang = ((-90 + (cl / 100) * 360) * Math.PI) / 180;
      warnDot.setAttribute("cx", (32 + 25 * Math.cos(ang)).toFixed(2));
      warnDot.setAttribute("cy", (32 + 25 * Math.sin(ang)).toFixed(2));
    }

    // State-aware Home Card C: Security + Location when Parked/Sleeping vs Speed + Cabin when Driving/Idle
    const dustSub = $("kpiDustSub");
    $("kpiDust").removeAttribute("title");
    if (isParked) {
      const unlocked = latest.all_locked === false;
      const openParts = [
        latest.any_window_open ? "Window" : null,
        latest.trunk_open ? "Trunk" : null,
        latest.hood_open ? "Hood" : null,
        latest.sunroof_open ? "Sunroof" : null,
      ].filter(Boolean);
      const panelOpen = openParts.length > 0;
      if ($("kpiCtx1Label")) $("kpiCtx1Label").textContent = "Security";
      $("kpiSpeed").textContent = unlocked ? "UNLOCKED" : (latest.all_locked === true ? "Locked" : "Unknown");
      const secTone = unlocked || latest.doors_ok === false
        ? "text-danger"
        : (panelOpen ? "text-warn" : (latest.all_locked === true ? "text-ok" : "text-muted"));
      $("kpiSpeed").className = `text-sm font-semibold tabular-nums mt-0.5 ${secTone}`;
      $("kpiSpeedSub").textContent = latest.doors_ok === false
        ? "Door open"
        : panelOpen
          ? `${openParts.join(" / ")} open`
          : (latest.doors_ok === true ? "All doors shut" : "Awaiting door state");
      if ($("kpiCtx2Label")) $("kpiCtx2Label").textContent = "Vehicle GPS";
      let locLabel = "No GPS";
      if (sm.parking?.geofence && !priv) {
        locLabel = sm.parking.geofence;
      } else if (sm.parking && sm.parking.lat != null && sm.parking.lon != null && !priv) {
        locLabel = resolveParkPlaceLabel(sm.parking.lat, sm.parking.lon);
      } else if (sm.parking) {
        locLabel = "Parked";
      }
      $("kpiDust").textContent = locLabel;
      $("kpiDust").title = priv ? "" : locLabel;
      const locTs = sm.parking?.location_time;
      const isGpsStale = Boolean(locTs) && stalePin(sm.parking);
      const gpsLag = gpsLagMin(sm.parking, latest);
      const isGpsWarn = isGpsStale || gpsLag != null;
      const gpsSuffix = isGpsStale ? " · stale" : (gpsLag != null ? " · lagging" : "");
      if (isGpsWarn && !priv && $("kpiCtx2Label")) $("kpiCtx2Label").textContent = "Last known";
      if (dustSub) {
        if (priv) {
          dustSub.textContent = "Hidden";
          dustSub.dataset.ageTs = "";
          dustSub.dataset.ageSuffix = "";
          dustSub.className = "text-[10px] text-muted";
          dustSub.title = "";
        } else {
          dustSub.dataset.ageTs = locTs || "";
          dustSub.dataset.ageSuffix = gpsSuffix;
          dustSub.textContent = locTs ? `${relativeAge(locTs)}${gpsSuffix}` : "—";
          dustSub.className = `text-[10px] whitespace-normal ${isGpsWarn ? "text-warn" : "text-muted"}`;
          dustSub.title = gpsStatusTitle(sm.parking, latest, isGpsStale, gpsLag);
        }
      }
      setLocationTileInteractive(Boolean(sm.parking?.google_maps_url && !priv));
    } else {
      setLocationTileInteractive(false);
      if ($("kpiCtx1Label")) $("kpiCtx1Label").textContent = "Speed";
      $("kpiSpeed").textContent = fmtSpeed(latest.wheel_speed_kmh ?? (stalePin(latest) ? null : latest.gps_speed_kmh));
      $("kpiSpeed").className = "text-sm font-semibold text-primary tabular-nums mt-0.5";
      $("kpiSpeedSub").textContent = `Mode: ${latest.driving_mode || "—"}`;
      if ($("kpiCtx2Label")) $("kpiCtx2Label").textContent = "Cabin";
      const hvacActive = latest.ignition1 === 1 || latest.driving_ready || (latest.fine_dust_pm !== null && latest.fine_dust_pm > 0);
      $("kpiDust").textContent = hvacActive && latest.fine_dust_pm !== null ? `${latest.fine_dust_pm} PM` : "HVAC Off";
      if (dustSub) {
        dustSub.dataset.ageTs = "";
        dustSub.dataset.ageSuffix = "";
        dustSub.textContent = hvacActive && latest.hvac_temp_c !== null ? `L${latest.fine_dust_level ?? "?"} · ${latest.hvac_temp_c}°C` : "Standby";
        dustSub.className = "text-[10px] text-muted truncate";
        dustSub.title = "";
      }
    }
  } else {
    setLocationTileInteractive(false);
    $("kpiDust").removeAttribute("title");
    $("kpiOdo").textContent = "—";
    $("kpiOdoSub").textContent = "Awaiting first telemetry poll";
    $("kpiFuel").textContent = "—";
    if ($("kpiTankMeter")) {
      $("kpiTankMeter").removeAttribute("aria-valuenow");
      $("kpiTankMeter").setAttribute("aria-valuetext", "Fuel level unavailable");
    }
    if ($("kpiFuelLitersTag")) {
      $("kpiFuelLitersTag").textContent = "—";
      $("kpiFuelLitersTag").className = "badge tabular-nums";
    }
    if ($("kpiMidDteMini")) $("kpiMidDteMini").textContent = "—";
    if ($("kpiRealDteMini")) $("kpiRealDteMini").textContent = "—";
    $("kpiFuelSub").textContent = "No Bluelink tank reading yet";
    $("kpiFuelSub").title = "";
    renderTankSegments(0);
    $("kpiEcon").textContent = fmtEcon(fStats.weighted_avg_kml);
    $("kpiEconSub").textContent = fStats.best_kml != null ? `Best ${fmtEcon(fStats.best_kml)}` : "Log 2 full fills to compute";
    $("kpiBattery").textContent = "—";
    $("kpiBatterySub").textContent = "No 12V reading yet";
    const arc = $("kpiBatteryArc");
    if (arc) {
      arc.setAttribute("stroke-dashoffset", String(BATT_CIRC.toFixed(2)));
      arc.setAttribute("stroke", "var(--ring-track)");
      if (arc.parentElement) arc.parentElement.dataset.state = "none";
    }
    if ($("kpiCtx1Label")) $("kpiCtx1Label").textContent = "Security";
    $("kpiSpeed").textContent = "—";
    $("kpiSpeed").className = "text-sm font-semibold text-primary tabular-nums mt-0.5";
    $("kpiSpeedSub").textContent = "Waiting for vehicle";
    if ($("kpiCtx2Label")) $("kpiCtx2Label").textContent = "Location";
    $("kpiDust").textContent = "No GPS";
    $("kpiRangeDeltaPill").classList.add("hidden");
    $("kpiRangeDeltaPill").textContent = "";
    if ($("kpiDustSub")) {
      $("kpiDustSub").dataset.ageTs = "";
      $("kpiDustSub").dataset.ageSuffix = "";
      $("kpiDustSub").textContent = "—";
      $("kpiDustSub").className = "text-[10px] text-muted truncate";
      $("kpiDustSub").title = "";
    }
  }

  $("homeFuelAvg").textContent = fmtEcon(fStats.weighted_avg_kml);
  $("homeFuelRange").textContent = fStats.best_kml != null || fStats.worst_kml != null
    ? `Best ${fmtEcon(fStats.best_kml)} · Worst ${fmtEcon(fStats.worst_kml)}`
    : "Need 2 full fills";
  $("homeLastPrice").textContent = fStats.last_fuel_price != null ? fmtPricePerVol(fStats.last_fuel_price) : "—";
  $("homeLastPriceMeta").textContent = fStats.last_fuel_type
    ? `${fStats.last_fuel_type}${fStats.last_price_days_ago != null ? ` · ${fStats.last_price_days_ago}d ago` : ""}`
    : "—";
  $("homeFuelSpend").textContent = fmtINR(fStats.total_fuel_spend);
  $("homeFuelLiters").textContent = `${fmtVol(fStats.total_fuel_liters, 2)} across ${fStats.fill_count ?? 0} fills`;
  $("homeCostKm").textContent = fStats.fuel_cost_per_km != null ? fmtCostPerDist(fStats.fuel_cost_per_km) : "—";
  $("homeTcoKm").textContent = fStats.tco_per_km == null ? "—" :
    fStats.tco_per_km === fStats.fuel_cost_per_km ? "Same as fuel" :
    `Net all-in ${fmtCostPerDist(fStats.tco_per_km)}`;

  const periodChoices = f.period_choices || [];
  const periodSig = periodChoices.map((c) => `${c.id}:${c.label}`).join("|");
  const periodSel = $("homePeriodSelect");
  if (periodSel) periodSel.classList.toggle("hidden", periodChoices.length === 0);
  if (periodSel && periodSel.dataset.optSig !== periodSig) {
    periodSel.innerHTML = periodChoices.map((c) => `<option value="${esc(c.id)}">${esc(c.label)}</option>`).join("");
    periodSel.dataset.optSig = periodSig;
  }
  if (periodSel && periodSel.value !== state.period) periodSel.value = state.period;
  const ps = f.period_trip_summary || {};
  $("homeTripCount").textContent = ps.count ?? 0;
  $("homeTripDist").textContent = fmtDist(ps.distance_km ?? 0, 1);
  $("homeTripCost").textContent = fmtINR(ps.total_cost ?? 0);
  $("homeTripTime").textContent = fmtDur(ps.duration_min ?? 0);
  if ($("homeTripCoverage")) {
    const gap = Number(fStats.recovered_gap_km || 0);
    const recPct = sm.recorded_coverage_pct ?? sm.tracked_coverage_pct;
    $("homeTripCoverage").textContent = recPct != null
      ? `All-time: ${recPct}% recorded${gap > 0 ? ` (${fmtDist(gap, 0)} poll gap)` : ""}`
      : (isBluelinkVeh ? "—" : "Manual vehicle log");
  }

  const pal = getChartPalette();
  const effPts = f.trends?.consumption_points || [];
  $("trendEffWrap")?.classList.toggle("is-empty", !effPts.length);
  if (effPts.length) {
    $("trendEffEmpty")?.classList.add("hidden");
    $("trendEffMeta").textContent = `Last ${fmtEcon(fStats.last_kml)} · Avg ${fmtEcon(fStats.weighted_avg_kml)}`;
    $("trendConsumptionChart")?.setAttribute("aria-label", `Fuel consumption trend: last ${fmtEcon(fStats.last_kml)}, average ${fmtEcon(fStats.weighted_avg_kml)}`);
    renderLineChart("trendEff", "trendConsumptionChart", effPts.map((p) => String(p.date || "").slice(5)), [{
      label: state.unit === "imperial" ? "mpg" : "km/L",
      data: effPts.map((p) => state.unit === "imperial" ? Number((p.kml * 2.35215).toFixed(1)) : p.kml),
      borderColor: pal.accent,
      backgroundColor: pal.accentSoft,
      fill: true,
      tension: 0.35,
      pointRadius: 3.5,
    }], false, { y: state.unit === "imperial" ? " mpg" : " km/L" });
  } else {
    $("trendEffMeta").textContent = "Awaiting full fill-up cycles";
    $("trendEffEmpty")?.classList.remove("hidden");
    destroyChart("trendEff");
  }

  const pTypes = f.trends?.price_by_type || [];
  const tpSel = $("trendPriceTypeSelect");
  const prevType = tpSel.value;
  const priceSig = pTypes.map((p) => p.fuel_type).join("|");
  tpSel.classList.toggle("hidden", pTypes.length === 0);
  if (tpSel.dataset.optSig !== priceSig) {
    tpSel.innerHTML = pTypes.map((p) => `<option value="${esc(p.fuel_type)}">${esc(p.fuel_type)}</option>`).join("");
    tpSel.dataset.optSig = priceSig;
  }
  if (prevType && pTypes.some((p) => p.fuel_type === prevType)) tpSel.value = prevType;
  // Upgrade #10: 7-day 12V Battery inline SVG sparkline
  const sparkWrap = $("kpiBatterySparkWrap"), sparkSvg = $("kpiBatterySpark");
  if (sparkWrap && sparkSvg) {
    const pts = (d.snapshots || []).filter((s) => Number.isFinite(Number(s.battery_12v_pct))).slice(-28);
    if (pts.length >= 2) {
      const vals = pts.map((p) => Number(p.battery_12v_pct));
      const warnLvl = Number(d.settings?.low_12v_alert_pct ?? 75);
      const minV = Math.min(warnLvl - 4, ...vals);
      const maxV = Math.max(100, ...vals);
      const span = Math.max(1, maxV - minV);
      const coords = vals.map((v, i) => `${((i / (vals.length - 1)) * 120).toFixed(1)},${(24 - ((v - minV) / span) * 22).toFixed(1)}`).join(" ");
      const warnY = (24 - ((warnLvl - minV) / span) * 22).toFixed(1);
      const lastV = vals[vals.length - 1];
      const sparkStroke = lastV <= warnLvl ? "var(--danger)" : lastV <= warnLvl + 10 ? "var(--warn)" : "var(--ok)";
      sparkSvg.innerHTML = `<line x1="0" y1="${warnY}" x2="120" y2="${warnY}" stroke="var(--warn)" stroke-width="1" stroke-dasharray="3 2" opacity="0.7" /><polyline fill="none" stroke="${sparkStroke}" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" points="${coords}" />`;
      sparkWrap.classList.remove("hidden");
    } else {
      sparkWrap.classList.add("hidden");
    }
  }

  // Upgrade #6: Next Action Ownership Radar (Budget + Service + Doc Expiry)
  const bData = sm.budget || {};
  const bTarget = Number(bData.budget_inr ?? d.settings?.monthly_budget_inr ?? 0);
  const bSpent = Number(bData.spent_inr ?? 0);
  const bRawPct = bTarget > 0 ? Math.round((bSpent / bTarget) * 100) : 0;
  const bBarPct = Math.min(100, bRawPct);
  if ($("radarBudgetVal")) $("radarBudgetVal").textContent = bTarget > 0 ? `${fmtINR(bSpent)} / ${fmtINR(bTarget)}` : "Unset";
  if ($("radarBudgetBar")) {
    $("radarBudgetBar").style.width = `${bTarget > 0 ? Math.max(4, bBarPct) : 0}%`;
    $("radarBudgetBar").className = `freshness-sla-fill ${bRawPct >= 95 ? "is-stale" : bRawPct >= 75 ? "is-warn" : ""}`;
  }
  if ($("radarBudgetSub")) {
    const overAmt = bSpent - bTarget;
    $("radarBudgetSub").textContent = bTarget <= 0
      ? "Set budget in Settings"
      : bRawPct > 100
        ? `${bRawPct}% used · ${fmtINR(overAmt)} over budget`
        : `${bRawPct}% used this month`;
    $("radarBudgetSub").className = `text-[11px] mt-1 tabular-nums ${bRawPct > 100 ? "text-danger font-medium" : bRawPct >= 80 ? "text-warn" : "text-muted"}`;
  }
  $("radarBudgetCard")?.classList.toggle("is-danger", bTarget > 0 && bRawPct > 100);
  $("radarBudgetCard")?.classList.toggle("is-warn", bTarget > 0 && bRawPct >= 80 && bRawPct <= 100);

  const maintList = (an.maintenance || []).filter((m) => m.remaining_km != null).sort((a, b) => Number(a.remaining_km) - Number(b.remaining_km));
  // Exclude Glovebox document rows (source === "document") so expiring docs live only in Soonest Doc Expiry.
  const nextRem = (f.reminders || []).filter((r) => r.source !== "document" && (r.remaining_days != null || r.remaining_km != null))
    .sort((a, b) => (a.remaining_days ?? 99999) - (b.remaining_days ?? 99999))[0];
  let svcDanger = false, svcWarn = false;
  if (maintList.length) {
    const m = maintList[0];
    const remKm = Number(m.remaining_km);
    svcDanger = remKm <= 0;
    svcWarn = remKm > 0 && remKm <= 500;
    $("radarServiceVal").textContent = m.item_name || "Service";
    $("radarServiceSub").textContent = svcDanger ? `Overdue by ${fmtDist(Math.abs(remKm), 0)}` : `Due in ${fmtDist(remKm, 0)}`;
    $("radarServiceSub").className = `text-[11px] mt-1 tabular-nums ${svcDanger ? "text-danger font-medium" : svcWarn ? "text-warn" : "text-muted"}`;
  } else if (nextRem) {
    const rd = nextRem.remaining_days;
    svcDanger = rd != null && rd < 0;
    svcWarn = rd != null && rd >= 0 && rd <= 7;
    $("radarServiceVal").textContent = nextRem.title || "Reminder";
    $("radarServiceSub").textContent = rd != null ? (rd < 0 ? `Overdue by ${Math.abs(rd)}d` : `In ${rd}d`) : `In ${fmtDist(nextRem.remaining_km, 0)}`;
    $("radarServiceSub").className = `text-[11px] mt-1 tabular-nums ${svcDanger ? "text-danger font-medium" : svcWarn ? "text-warn" : "text-muted"}`;
  } else {
    $("radarServiceVal").textContent = "—";
    $("radarServiceSub").textContent = "Add service baseline";
    $("radarServiceSub").className = "text-[11px] text-muted mt-1 tabular-nums";
  }
  $("radarServiceCard")?.classList.toggle("is-danger", svcDanger);
  $("radarServiceCard")?.classList.toggle("is-warn", svcWarn);

  const expiringDocs = (d.documents || []).filter((doc) => doc.days_until_expiry != null).sort((a, b) => Number(a.days_until_expiry) - Number(b.days_until_expiry));
  let docDanger = false, docWarn = false;
  if (expiringDocs.length) {
    const doc = expiringDocs[0];
    docDanger = doc.days_until_expiry <= 15;
    docWarn = doc.days_until_expiry > 15 && doc.days_until_expiry <= 30;
    $("radarDocVal").textContent = priv ? maskText(doc.doc_type || doc.title || "Document") : (doc.doc_type || doc.title || "Document");
    $("radarDocSub").textContent = doc.days_until_expiry < 0 ? `Expired ${Math.abs(doc.days_until_expiry)}d ago` : `Expires in ${doc.days_until_expiry}d`;
    $("radarDocSub").className = `text-[11px] mt-1 tabular-nums ${docDanger ? "text-danger font-medium" : docWarn ? "text-warn" : "text-muted"}`;
  } else {
    $("radarDocVal").textContent = "—";
    $("radarDocSub").textContent = "No expiring docs";
    $("radarDocSub").className = "text-[11px] text-muted mt-1 tabular-nums";
  }
  $("radarDocCard")?.classList.toggle("is-danger", docDanger);
  $("radarDocCard")?.classList.toggle("is-warn", docWarn);

  renderPriceTrendChart();
  renderMainChart();
  const mapPts = (d.recent_points && d.recent_points.length)
    ? d.recent_points
    : (latest && latest.lat != null && latest.lon != null && latest.location_time
      ? [{ lat: latest.lat, lon: latest.lon, location_time: latest.location_time, point_source: latest.location_source || "vehicle" }]
      : []);
  renderOverviewMap(mapPts);
  renderLocateState();
}

function renderPriceTrendChart() {
  const types = state.data?.fuelio?.trends?.price_by_type || [];
  const chosen = types.find((t) => t.fuel_type === $("trendPriceTypeSelect").value) || types[0];
  const deltaEl = $("trendPriceDeltaPill");
  const hasPricePts = Boolean(chosen && (chosen.points || []).length);
  $("trendPriceWrap")?.classList.toggle("is-empty", !hasPricePts);
  if (!hasPricePts) {
    if ($("trendPriceMeta")) $("trendPriceMeta").textContent = "Awaiting priced fill-ups";
    deltaEl?.classList.add("hidden");
    $("trendPriceEmpty")?.classList.remove("hidden");
    destroyChart("trendPrice");
    return;
  }
  const pal = getChartPalette();
  $("trendPriceEmpty")?.classList.add("hidden");
  $("trendPriceMeta").textContent = `Last ${fmtPricePerVol(chosen.last)} · Avg ${fmtPricePerVol(chosen.avg)} · ${chosen.change_pct > 0 ? "+" : ""}${chosen.change_pct}%`;
  $("trendPriceChart")?.setAttribute("aria-label", `${chosen.fuel_type} fuel price trend: last ${fmtPricePerVol(chosen.last)}, average ${fmtPricePerVol(chosen.avg)}`);
  if (deltaEl && Number.isFinite(Number(chosen.last)) && Number.isFinite(Number(chosen.avg)) && Number(chosen.avg) > 0) {
    const diff = Number(chosen.last) - Number(chosen.avg);
    if (Math.abs(diff) >= 0.25) {
      deltaEl.textContent = diff < 0 ? `${fmtPricePerVol(Math.abs(diff))} below avg` : `+${fmtPricePerVol(diff)} vs avg`;
      deltaEl.className = `badge tabular-nums ${diff < 0 ? "badge-ok" : "badge-warn"}`;
    } else {
      deltaEl.classList.add("hidden");
    }
  } else {
    deltaEl?.classList.add("hidden");
  }
  renderLineChart("trendPrice", "trendPriceChart", chosen.points.map((p) => String(p.date || "").slice(5)), [{
    label: state.unit === "imperial" ? "₹/gal" : "₹/L",
    data: chosen.points.map((p) => state.unit === "imperial" ? Number((p.price / 0.264172).toFixed(1)) : p.price),
    borderColor: pal.ok,
    backgroundColor: pal.okSoft,
    fill: true,
    tension: 0.25,
    pointRadius: 3.5,
  }], false, { y: state.unit === "imperial" ? "₹/gal" : "₹/L" });
}

function renderMainChart() {
  if (!state.data) return;
  const metric = $("chartMetricSelect").value;
  const range = $("chartRangeSelect").value;
  const allSnaps = [...(state.data.snapshots || [])].sort((a, b) => (parseIstMs(a.vehicle_time) || 0) - (parseIstMs(b.vehicle_time) || 0));
  const hours = {"6h":6,"24h":24,"7d":168};
  let snaps = allSnaps;
  const lastSnapTs = allSnaps.length ? allSnaps[allSnaps.length - 1].vehicle_time : null;
  const end = parseIstMs(lastSnapTs);
  let windowStale = false;
  if (range !== "all" && snaps.length) {
    const h = hours[range];
    const nowCutoff = Date.now() - h * 3600 * 1000;
    const recentLive = snaps.filter((s) => {
      const ms = parseIstMs(s.vehicle_time);
      return Number.isFinite(ms) && ms >= nowCutoff;
    });
    if (recentLive.length) {
      snaps = recentLive;
    } else if (Number.isFinite(end)) {
      windowStale = true;
      snaps = snaps.filter((s) => {
        const ms = parseIstMs(s.vehicle_time);
        return Number.isFinite(ms) && ms >= end - h * 3600 * 1000;
      });
    }
  }
  const staleBanner = $("mainChartStaleBanner");
  if (staleBanner) {
    staleBanner.classList.toggle("hidden", !windowStale);
    if (windowStale && $("mainChartStaleText")) {
      $("mainChartStaleText").textContent = `No readings in last ${range} — showing last ${range} of data ending ${relativeAge(lastSnapTs)}.`;
    }
  }
  const metaEl = $("mainChartMeta");
  const emptyEl = $("mainChartEmpty");
  const fields = {
    fuel:["fuel_pct_smoothed","fuel_pct","range_km"], odometer:["odometer_km"],
    battery:["battery_12v_pct"], efficiency:["avg_drive_kml","avg_refuel_kml"],
    speed:["wheel_speed_kmh","gps_speed_kmh"], dust:["fine_dust_pm"]
  };
  const valid = snaps.filter(s => (fields[metric] || []).some(key=>Number.isFinite(s[key]))).length;
  const truncated = state.data.analytics.total_snapshots > allSnaps.length &&
    (range === "all" || parseIstMs(allSnaps[0]?.vehicle_time) > end - hours[range] * 3600000);
  const capNote = truncated ? ` · capped at last ${allSnaps.length} readings` : "";
  const staleEnd = Number.isFinite(end) && Date.now()-end > 1800000 ? ` · ending ${relativeAge(lastSnapTs)}` : "";
  const subMap = {
    fuel: "Smoothed fuel % filters tank slosh; raw readings shown dashed",
    odometer: "Cumulative odometer readings across stored snapshots",
    battery: "Auxiliary 12V battery state of charge over time",
    efficiency: "Vehicle MID drive average vs refuel-cycle average",
    speed: "Wheel speed vs GPS speed reported by vehicle",
    dust: "Cabin fine-dust particulate matter (PM) readings",
  };
  if ($("mainChartSubtitle")) $("mainChartSubtitle").textContent = subMap[metric] || subMap.fuel;
  metaEl.textContent = `(${valid} pts${capNote}${staleEnd})`;
  $("mainTelemetryChart")?.setAttribute("aria-label", `${$("chartMetricSelect").selectedOptions[0].textContent} chart over ${range}: ${valid} readings`);
  if (!valid) {
    destroyChart("main");
    emptyEl.textContent = "No readings for " + $("chartMetricSelect").selectedOptions[0].textContent;
    emptyEl.classList.remove("hidden");
    return;
  }
  emptyEl.classList.add("hidden");
  const labels = snaps.map((s) => String(s.vehicle_time || "").slice(5, 16));
  const distMul = state.unit === "imperial" ? 0.621371 : 1;
  const econMul = state.unit === "imperial" ? 2.35215 : 1;
  const pal = getChartPalette();
  const datasets = metric === "fuel" ? [
    { label: "Fuel % (smoothed)", data: snaps.map((s) => s.fuel_pct_smoothed ?? s.fuel_pct), borderColor: pal.ok, backgroundColor: pal.okSoft, fill: true, tension: 0.3, yAxisID: "y", pointRadius: 1.5 },
    { label: "Fuel % (raw)", data: snaps.map((s) => s.fuel_pct), borderColor: pal.muted, borderDash: [3, 3], pointRadius: 0, yAxisID: "y" },
    { label: state.unit === "imperial" ? "Range (mi)" : "Range (km)", data: snaps.map((s) => s.range_km != null ? Number((s.range_km * distMul).toFixed(0)) : null), borderColor: pal.accent, tension: 0.3, yAxisID: "y1", pointRadius: 1.5 },
  ] : metric === "odometer" ? [{ label: state.unit === "imperial" ? "Odometer (mi)" : "Odometer (km)", data: snaps.map((s) => s.odometer_km != null ? Number((s.odometer_km * distMul).toFixed(1)) : null), borderColor: pal.accent, fill: true, backgroundColor: pal.accentSoft }]
    : metric === "battery" ? [{ label: "12V %", data: snaps.map((s) => s.battery_12v_pct), borderColor: pal.warn, fill: true, backgroundColor: pal.warnSoft }]
    : metric === "efficiency" ? [
      { label: "Drive", data: snaps.map((s) => s.avg_drive_kml != null ? Number((s.avg_drive_kml * econMul).toFixed(1)) : null), borderColor: pal.ok },
      { label: "Refuel", data: snaps.map((s) => s.avg_refuel_kml != null ? Number((s.avg_refuel_kml * econMul).toFixed(1)) : null), borderColor: pal.accent },
    ] : metric === "speed" ? [
      { label: state.unit === "imperial" ? "Wheel mph" : "Wheel km/h", data: snaps.map((s) => s.wheel_speed_kmh != null ? Number((s.wheel_speed_kmh * distMul).toFixed(1)) : null), borderColor: pal.accent, fill: true, backgroundColor: pal.accentSoft },
      { label: state.unit === "imperial" ? "GPS mph" : "GPS km/h", data: snaps.map((s) => s.gps_speed_kmh != null ? Number((s.gps_speed_kmh * distMul).toFixed(1)) : null), borderColor: pal.ok },
    ] : [{ label: "Fine Dust PM", data: snaps.map((s) => s.fine_dust_pm), borderColor: pal.danger, fill: true, backgroundColor: "rgba(239,68,68,0.10)" }];
  const unitMap = {
    fuel: { y: "%", y1: state.unit === "imperial" ? " mi" : " km" },
    odometer: { y: state.unit === "imperial" ? " mi" : " km" },
    battery: { y: "%" },
    efficiency: { y: state.unit === "imperial" ? " mpg" : " km/L" },
    speed: { y: state.unit === "imperial" ? " mph" : " km/h" },
    dust: { y: " PM" },
  };
  renderLineChart("main", "mainTelemetryChart", labels, datasets, metric === "fuel", unitMap[metric] || null);
}

function refreshTimeline() {
  const qRaw = ($("tlSearchInput")?.value || "").trim();
  const hasQ = Boolean(qRaw);
  $("tlSearchClearBtn")?.classList.toggle("hidden", !hasQ);
  $("tlSearchKbd")?.classList.toggle("hidden", hasQ);
  const isTlFiltered = (state.timelineKind && state.timelineKind !== "all") || hasQ;
  $("tlClearFiltersBtn")?.classList.toggle("hidden", !isTlFiltered);
  const handleTlTab = (t, focusId = "") => {
    switchTab(t);
    if (focusId) setTimeout(() => { const el = $(focusId); el?.scrollIntoView?.({ behavior: "smooth", block: "center" }); if (el?.tagName === "INPUT") el.focus(); }, 100);
  };
  if (demoMode) {
    const host = $("timelineContainer");
    const count = host ? renderDemoTimeline(host, {
      groupBy: state.timelineGroup,
      kind: state.timelineKind || "all",
      q: $("tlSearchInput")?.value || "",
      onOpenTab: handleTlTab,
    }) : 0;
    if ($("timelineMeta")) $("timelineMeta").textContent = `Demo sample · ${count} event${count === 1 ? "" : "s"}`;
    if ($("tlPrevBtn")) $("tlPrevBtn").disabled = true;
    if ($("tlNextBtn")) $("tlNextBtn").disabled = true;
    return;
  }
  loadAndRenderTimeline({
    groupBy: state.timelineGroup,
    kind: state.timelineKind,
    q: $("tlSearchInput").value || "",
    offset: state.timelineOffset,
    limit: 50,
    vehicleId: state.vehicleId,
    onOpenTrip: (id, src) => { switchTab("journeys"); loadTripDetail(id, src); },
    onOpenFuel: (id) => {
      const row = (state.data?.fuelio?.refuels || []).find((x) => Number(x.id) === Number(id));
      if (row) openRefuelModal(row, false);
      else switchTab("fuel");
    },
    onOpenCost: (id) => {
      switchTab("costs");
      const c = (state.data?.fuelio?.costs || []).find((x) => Number(x.id) === Number(id));
      if (c) fillCostForm(c, false);
    },
    onOpenTab: handleTlTab,
    onResetPage: () => { state.timelineOffset = 0; refreshTimeline(); },
    onRetry: () => refreshTimeline(),
    onClearFilters: () => clearTimelineFilters((v) => document.querySelectorAll("[data-tl-kind]").forEach((p) => { const act = p.dataset.tlKind === v; p.classList.toggle("is-active", act); p.setAttribute("aria-pressed", String(act)); })),
  }).then(() => applyPrivacyMaskToDom()).catch(() => {});
}

function renderSmart() {
  const sm = state.data?.smart;
  if (!sm) return;
  const isBluelink = sm.is_bluelink_vehicle !== false;
  const priv = isPrivacyMode();
  const merges = sm.merge_suggestions || [];
  $("mergeSuggestBanner")?.classList.toggle("hidden", !merges.length || smMergeDismissed);
  if (merges.length) {
    const recGap = Math.max(6, Math.min(15, Math.ceil(Number(merges[0].gap_min || 6))));
    $("mergeSuggestText").textContent = `Detected ${merges.length} short-stop trip split(s) (${merges[0].gap_min}m gap → ${fmtDist(merges[0].combined_km, 1)}).`;
    if ($("applyQuickMergeBtn")) {
      $("applyQuickMergeBtn").dataset.gapMin = String(recGap);
      $("applyQuickMergeBtn").textContent = `Merge Stops (≤ ${recGap}m)`;
    }
  }

  const rc = sm.range_comparison || {};
  $("smRealDte").textContent = !isBluelink ? "N/A" : (rc.real_world_dte_km != null ? fmtDist(rc.real_world_dte_km, 0) : "—");
  const maxR = Math.max(rc.real_world_dte_km || 0, rc.mid_dte_km || 0, 1);
  const realPct = isBluelink ? Math.round(Math.min(100, ((rc.real_world_dte_km || 0) / maxR) * 100)) : 0;
  const midPct = isBluelink ? Math.round(Math.min(100, ((rc.mid_dte_km || 0) / maxR) * 100)) : 0;
  if ($("smRangeRealLbl")) $("smRangeRealLbl").textContent = isBluelink ? fmtDist(rc.real_world_dte_km, 0) : "Bluelink only";
  if ($("smRangeMidLbl")) $("smRangeMidLbl").textContent = isBluelink ? fmtDist(rc.mid_dte_km, 0) : "Bluelink only";
  if ($("smRangeRealBar")) {
    $("smRangeRealBar").style.width = `${realPct}%`;
    $("smRangeRealBar").setAttribute("aria-valuenow", String(realPct));
    $("smRangeRealBar").setAttribute("aria-valuetext", isBluelink ? fmtDist(rc.real_world_dte_km, 0) : "Unavailable");
  }
  if ($("smRangeMidBar")) {
    $("smRangeMidBar").style.width = `${midPct}%`;
    $("smRangeMidBar").setAttribute("aria-valuenow", String(midPct));
    $("smRangeMidBar").setAttribute("aria-valuetext", isBluelink ? fmtDist(rc.mid_dte_km, 0) : "Unavailable");
  }
  const gapBadge = $("smRangeGapBadge");
  if (gapBadge) {
    if (!isBluelink) {
      gapBadge.textContent = "Bluelink only";
      gapBadge.className = "badge tabular-nums";
    } else if (rc.delta_km != null) {
      gapBadge.textContent = `${rc.delta_km > 0 ? "+" : rc.delta_km < 0 ? "-" : ""}${fmtDist(Math.abs(rc.delta_km), 0)}`;
      gapBadge.className = `badge tabular-nums ${rc.delta_km < -40 ? "badge-warn" : "badge-ok"}`;
    } else {
      gapBadge.textContent = "—";
      gapBadge.className = "badge tabular-nums";
    }
  }
  const reachWrap = $("smQuickReachWrap");
  const reachSlider = $("smQuickReachSlider");
  const updateQuickReach = () => {
    const rDte = isBluelink ? Number(state.data?.smart?.range_comparison?.real_world_dte_km) : NaN;
    const show = Number.isFinite(rDte) && rDte > 0;
    reachWrap?.classList.toggle("hidden", !show);
    if (!show || !reachSlider) return;
    const distKm = Number(reachSlider.value || 150);
    if ($("smQuickReachKm")) $("smQuickReachKm").textContent = fmtDist(distKm, 0);
    const left = rDte - distKm;
    const resEl = $("smQuickReachRes");
    if (resEl) {
      if (left >= 60) {
        resEl.textContent = `+${fmtDist(left, 0)} left`;
        resEl.className = "badge badge-ok tabular-nums";
      } else if (left >= 0) {
        resEl.textContent = `Tight (+${fmtDist(left, 0)})`;
        resEl.className = "badge badge-warn tabular-nums";
      } else {
        resEl.textContent = `Short ${fmtDist(Math.abs(left), 0)}`;
        resEl.className = "badge badge-danger tabular-nums";
      }
    }
  };
  updateQuickReach();
  if (reachSlider && !reachSlider.dataset.bound) {
    reachSlider.dataset.bound = "1";
    reachSlider.addEventListener("input", updateQuickReach);
  }
  if ($("smFiPaneBlackbox") && !$("smFiPaneBlackbox").classList.contains("hidden") && !state.data?.feature_flags?.pump_blackbox) {
    $("smFiTabGrade")?.click();
  }
  const extrasBadge = $("smExtrasBadge");
  if (extrasBadge) {
    const fl = state.data?.feature_flags || {};
    const count = 1 + ["battery_forecast", "city_highway_split", "air_quality_compare", "seasonal_coach", "e20_breakeven", "arai_cab_gauge"]
      .filter((k) => fl[k] !== false && (k === "battery_forecast" || k === "city_highway_split" ? true : Boolean(fl[k]))).length;
    extrasBadge.textContent = `${count} modules`;
  }

  const dtr = rc.days_to_refuel;
  if (isBluelink && dtr != null && dtr <= 0) {
    $("smRefuelDays").textContent = "Refuel now";
    $("smRefuelDays").className = "hero-num text-[28px] text-danger";
  } else {
    $("smRefuelDays").textContent = isBluelink && dtr != null ? `~${dtr} days` : "—";
    $("smRefuelDays").className = "hero-num text-[28px] text-primary";
  }
  $("smRefuelSub").textContent = !isBluelink
    ? "Primary Bluelink vehicle only"
    : dtr != null && dtr <= 0
      ? "At or below 15% reserve"
      : rc.predicted_refuel_date
        ? `Reserve by ${rc.predicted_refuel_date}${sm.avg_km_per_day != null ? ` · ${fmtDist(sm.avg_km_per_day, 1)}/d` : ""}${sm.velocity_basis_days ? ` (${sm.velocity_basis_days}d basis)` : ""}`
        : "Need ≥3d odometer history";
  const tankCap = Number(state.data?.settings?.tank_capacity_l || 45);
  const fuelPctNow = state.data?.latest?.fuel_pct_smoothed ?? state.data?.latest?.fuel_pct;
  const lastPrice = Number(state.data?.fuelio?.stats?.last_fuel_price || 0);
  const needFillL = isBluelink && fuelPctNow != null ? Math.max(0, tankCap * (1 - Number(fuelPctNow) / 100)) : 0;
  if ($("smRefuelEst")) {
    const showEst = isBluelink && needFillL >= 2 && lastPrice > 0;
    $("smRefuelEst").classList.toggle("hidden", !showEst);
    if (showEst) $("smRefuelEst").textContent = `~${fmtVol(needFillL, 1)} to full ≈ ${fmtINR(needFillL * lastPrice)} at ${fmtPricePerVol(lastPrice)}`;
  }
  $("smRefuelLogBtn")?.classList.toggle("hidden", !(isBluelink && dtr != null && dtr <= 2));

  const pk = sm.parking;
  const parkTxt = !isBluelink ? "Bluelink only" : pk ? (pk.geofence && !priv ? `At ${pk.geofence}` : pk.is_parked ? "Parked" : "Moving") : "No GPS";
  $("smParkState").textContent = parkTxt;
  $("smParkState").title = priv ? "" : parkTxt;
  const lockTxt = pk ? (pk.locked === false ? "Unlocked" : (pk.locked === true ? "Locked" : "Lock unknown")) : "—";
  const pkLag = pk ? gpsLagMin(pk, state.data?.latest) : null;
  const pkStale = Boolean(pk) && stalePin(pk);
  const pkHint = pkLag != null
    ? ` · Cloud pin lagging ${fmtDur(pkLag)} behind car status — tap Bluelink Map icon to refresh GPS`
    : "";
  $("smParkSub").textContent = !isBluelink
    ? "Primary Bluelink vehicle only"
    : priv
      ? "Hidden in Privacy Mode"
      : pk
        ? `${pk.is_parked && pk.parked_duration_min != null ? `Parked ${fmtDur(pk.parked_duration_min)} · ` : ""}${pkStale ? "Stale" : (pkLag != null ? "Lagging" : "Vehicle GPS")} · ${relativeAge(pk.location_time)} · ${pk.location_time ? pk.location_time + " IST" : "Time unknown"} · ${lockTxt}${pkHint}`
        : "No GPS fix recorded yet";
  $("smParkMapLink").textContent = (pkStale || pkLag != null) ? "Review last vehicle location" : "Vehicle location →";
  $("smParkMapLink").classList.toggle("hidden", !isBluelink || !pk || priv);
  if (isBluelink && pk && !priv) $("smParkMapLink").href = pk.google_maps_url;
  else $("smParkMapLink").removeAttribute("href");
  $("saveParkHomeBtn")?.classList.toggle("hidden", !(isBluelink && pk?.is_parked && !stalePin(pk) && !stalePin({location_time: state.data.latest?.vehicle_time}) && pk.lat != null && pk.lon != null && !(state.data.geofences || []).length && !priv));

  const fa = sm.fetch_audit || {};
  const w24 = Number(fa.modem_wake_calls_24h ?? 0);
  const hasAudit = Boolean(fa.battery_drain_risk);
  $("smDrainRisk").textContent = fa.battery_drain_risk || "—";
  $("smDrainRisk").className = `text-base font-semibold ${!hasAudit ? "text-muted" : w24 >= 3 ? "text-warn" : "text-ok"}`;
  $("smWakeSub").textContent = `${fa.cached_polls ?? 0} cached readings · ${w24} wake attempts (24h)`;
  const safetyBadge = $("smSafetyBadge");
  if (safetyBadge) {
    if (!hasAudit) {
      safetyBadge.textContent = "Awaiting data";
      safetyBadge.className = "badge w-fit";
    } else if (w24 >= 3) {
      safetyBadge.textContent = "High wake activity";
      safetyBadge.className = "badge badge-warn w-fit";
    } else if (w24 > 0) {
      safetyBadge.textContent = "Low wake count";
      safetyBadge.className = "badge badge-ok w-fit";
    } else {
      safetyBadge.textContent = "Cloud-cached safe";
      safetyBadge.className = "badge badge-ok w-fit";
    }
  }
  const lagBadge = $("smLagBadge");
  if (lagBadge) {
    if (fa.vehicle_data_age_min == null && fa.gps_lag_vs_vehicle_min == null) {
      lagBadge.classList.add("hidden");
    } else {
      lagBadge.classList.remove("hidden");
      lagBadge.textContent = `Status ${fa.vehicle_data_age_min ?? "—"}m · GPS lag ${fa.gps_lag_vs_vehicle_min ?? "—"}m`;
    }
  }

  const bg = sm.budget || {};
  const hasLimit = Number(bg.budget_inr || 0) > 0;
  $("smBudgetPct").textContent = bg.used_pct != null ? `${bg.used_pct}%` : "No limit";
  $("smBudgetPct").className = `badge tabular-nums ${bg.used_pct >= 100 ? "badge-danger" : bg.used_pct >= 80 ? "badge-warn" : "badge-accent"}`;
  $("smBudgetVals").textContent = hasLimit
    ? `${fmtINR(bg.spent_inr)} / ${fmtINR(bg.budget_inr)}`
    : `${fmtINR(bg.spent_inr ?? 0)} spent this month · No budget set`;
  $("smBudgetTrackWrap")?.classList.toggle("hidden", !hasLimit);
  const bgPct = hasLimit ? Math.round(Math.min(100, bg.used_pct || 0)) : 0;
  $("smBudgetBar").style.width = `${bgPct}%`;
  $("smBudgetBar").style.background = bg.used_pct >= 100 ? "var(--danger)" : bg.used_pct >= 80 ? "var(--warn)" : "";
  $("smBudgetBar").setAttribute("aria-valuenow", String(bgPct));
  $("smBudgetBar").setAttribute("aria-valuetext", hasLimit ? `${bg.used_pct ?? 0}% of ${fmtINR(bg.budget_inr)}` : "No budget set");
  const overProj = hasLimit && Number(bg.projected_inr || 0) > Number(bg.budget_inr);
  if ($("smBudgetPace")) {
    const showPace = hasLimit && bg.projected_inr != null;
    $("smBudgetPace").classList.toggle("hidden", !showPace);
    if (showPace) {
      const delta = Number(bg.projected_inr) - Number(bg.budget_inr);
      $("smBudgetPace").textContent = delta > 0 ? `${fmtINR(delta)} over pace at current spend rate` : `On track · ${fmtINR(Math.abs(delta))} under pace`;
      $("smBudgetPace").className = `text-[11px] font-medium tabular-nums ${delta > 0 ? "text-danger" : "text-ok"}`;
    }
  }
  $("smBudgetProj").textContent = !hasLimit
    ? "Set a monthly cap to track pace & alerts"
    : bg.projected_inr == null
      ? "Early month — projecting after day 5"
      : `Projected: ${fmtINR(bg.projected_inr)}${bg.early_month ? " (early est.)" : ""}${overProj ? " (over budget)" : ""}`;
  $("smBudgetProj").className = overProj ? "text-danger font-medium" : "";
  if ($("openBudgetSettingsBtn")) $("openBudgetSettingsBtn").textContent = hasLimit ? "Edit budget" : "Set Monthly Budget";
  const projMarker = $("smBudgetProjMarker");
  if (projMarker) {
    if (hasLimit && bg.projected_inr > 0) {
      projMarker.classList.remove("hidden");
      projMarker.style.left = `${Math.min(100, (bg.projected_inr / bg.budget_inr) * 100)}%`;
      projMarker.title = `Projected month-end: ${fmtINR(bg.projected_inr)}`;
    } else {
      projMarker.classList.add("hidden");
    }
  }

  const wd = sm.work_deduction || {};
  const workFlagOn = Boolean(state.data?.feature_flags?.work_trips);
  const showWork = workFlagOn && ((wd.work_trips || 0) > 0 || Boolean(state.data.settings?.track_business_mileage));
  $("smWorkCard")?.classList.toggle("hidden", !showWork);
  const midRow = $("smMidRow");
  if (midRow) {
    midRow.classList.toggle("lg:grid-cols-3", showWork);
    midRow.classList.toggle("lg:grid-cols-2", !showWork);
  }
  $("smWorkVal").textContent = fmtINR(wd.deduction_inr);
  $("smWorkSub").textContent = `${wd.work_trips} Work ${wd.work_trips === 1 ? "trip" : "trips"} · ${fmtDist(wd.work_km, 1)} @ ${fmtCostPerDist(wd.rate_per_km)}`;

  const dr = sm.efficiency_drift;
  $("smDriftVal").textContent = dr ? `${fmtEcon(dr.recent_3_avg_kml)} (${dr.delta_pct > 0 ? "+" : ""}${dr.delta_pct}%)` : "—";
  $("smDriftSub").textContent = dr
    ? `vs ${fmtEcon(dr.baseline_kml)}${dr.baseline_includes_recent ? " (incl. recent)" : ""} · ${dr.status === "city_traffic_drag" ? "city traffic drag" : dr.status}${dr.avg_speed_kmh != null ? " (" + fmtSpeed(dr.avg_speed_kmh) + " avg)" : ""}`
    : "Need ≥ 3 full cycles";
  const score = sm.driving_score_avg;
  const scoreBand = score == null ? "No trips ≥1 km yet" : score >= 80 ? "Efficient" : score >= 60 ? "Balanced" : "Heavy / stop-go";
  if ($("smScoreVal")) $("smScoreVal").textContent = score != null ? `${score}` : "—";
  if ($("smScoreDetail")) {
    $("smScoreDetail").textContent = score == null
      ? "Log timed trips ≥1 km to compute your driving score."
      : `Band: ${scoreBand} · Avg across ${sm.driving_score_trips || 0} trip(s) ≥1 km${dr ? ` · Recent drift ${dr.delta_pct > 0 ? "+" : ""}${dr.delta_pct}% vs baseline` : ""}`;
  }
  const sRing = $("smScoreRing");
  if (sRing) {
    const sp = score != null ? Math.max(0, Math.min(100, score)) : 0;
    const scoreState = score == null ? "none" : sp >= 80 ? "ok" : sp >= 60 ? "accent" : "warn";
    sRing.setAttribute("stroke-dashoffset", String((SCORE_CIRC * (1 - sp / 100)).toFixed(2)));
    sRing.setAttribute("stroke", scoreState === "ok" ? "var(--ok)" : scoreState === "accent" ? "var(--accent-text)" : scoreState === "warn" ? "var(--warn)" : "var(--ring-track)");
    if (sRing.parentElement) sRing.parentElement.dataset.state = scoreState;
  }

  if ($("smGradePriceCol")) $("smGradePriceCol").textContent = state.unit === "imperial" ? "Avg ₹/gal" : "Avg ₹/L";
  if ($("smGradeEconCol")) $("smGradeEconCol").textContent = state.unit === "imperial" ? "Avg mpg" : "Avg km/L";
  if ($("smGradeCostCol")) $("smGradeCostCol").textContent = state.unit === "imperial" ? "Actual ₹/mi" : "Actual ₹/km";
  const grades = sm.grade_comparison || [];
  $("smGradeBody").innerHTML = grades.length ? grades.map((g) => {
    const tag = g.sample_status === "winner"
      ? '<span class="badge badge-ok">Best</span>'
      : g.sample_status === "tie"
        ? '<span class="badge badge-accent">Tie (±3%)</span>'
        : g.sample_status === "insufficient"
          ? `<span class="badge" title="Needs ≥2 measured full-tank cycles (measured: ${g.cycles_measured || 0})">Need ≥2 cycles</span>`
          : "";
    return `
    <tr>
      <td class="font-semibold text-primary">
        <span class="flex items-center gap-1.5 whitespace-nowrap">${esc(g.fuel_type)}${tag}</span>
      </td>
      <td class="num whitespace-nowrap">${g.fills} (${fmtVol(g.total_liters, 1)})</td>
      <td class="num whitespace-nowrap">${fmtPricePerVol(g.avg_price_l)}</td>
      <td class="num text-ok font-medium whitespace-nowrap">${fmtEcon(g.avg_kml)}</td>
      <td class="num font-semibold text-primary whitespace-nowrap">${g.cost_per_km != null ? fmtCostPerDist(g.cost_per_km) : "—"}</td>
    </tr>`;
  }).join("") : `<tr><td colspan="5" class="text-center text-muted py-5">Log fill-ups with fuel grade to compare real ₹/km.</td></tr>`;

  const rank = sm.station_ranking || [];
  $("smStationRank").innerHTML = rank.length ? rank.map((s, i) => `
    <div class="smart-rank-row ${i === 0 ? "is-top" : ""} ${priv ? "" : "sm-row-link"}" ${priv ? "" : `role="button" tabindex="0" data-sm-fuel-q="${esc(s.name)}" aria-label="Filter fuel log by ${esc(s.name)}"`}>
      <div class="flex items-center justify-between gap-2 min-w-0 w-full">
        <div class="flex items-center gap-1.5 min-w-0">
          <span class="badge ${i === 0 ? "badge-ok" : ""} tabular-nums shrink-0">#${i + 1}</span>
          <span class="truncate font-medium text-primary" title="${priv ? "" : esc(s.name)}">${esc(maskStation(s.name))}</span>
        </div>
        <span class="font-semibold tabular-nums text-ok shrink-0">${fmtPricePerVol(s.last_price_l)}</span>
      </div>
      <div class="flex flex-wrap items-center justify-between gap-1.5 text-[11px]">
        <div class="flex items-center gap-1.5">
          ${s.brand && s.brand !== "Other" ? `<span class="badge">${esc(s.brand)}</span>` : ""}
          ${i === 0 ? '<span class="badge badge-ok">Lowest</span>' : ""}
        </div>
        ${s.burned_avg_kml != null ? `<span class="text-muted tabular-nums">${fmtEcon(s.burned_avg_kml)}</span>` : ""}
      </div>
    </div>`).join("") : '<div class="text-muted py-3 text-center">No priced stations logged yet.</div>';
  $("smStationRank").querySelectorAll("[data-sm-fuel-q]").forEach((el) => {
    el.onclick = () => jumpToFuelFilter(el.dataset.smFuelQ);
    el.onkeydown = (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); jumpToFuelFilter(el.dataset.smFuelQ); } };
  });

  // Pump & Brand Mileage Ranking (physics-correct: credits fuel actually burned)
  const renderPumpBrandTable = () => {
    const tbody = $("smPumpBrandBody");
    if (!tbody) return;
    const setSeg = (id, active) => {
      const el = $(id);
      if (!el) return;
      el.classList.toggle("active", active);
      el.setAttribute("aria-pressed", String(active));
    };
    setSeg("smPumpModeBrand", smPumpMode === "brand");
    setSeg("smPumpModePump", smPumpMode === "pump");
    setSeg("smPumpSortKml", smPumpSort === "kml");
    setSeg("smPumpSortCost", smPumpSort === "cost");
    const isImp = state.unit === "imperial";
    if ($("smPumpNameCol")) $("smPumpNameCol").textContent = smPumpMode === "brand" ? "Brand" : "Pump & Grade";
    if ($("smPumpPriceCol")) $("smPumpPriceCol").textContent = isImp ? "Avg ₹/gal" : "Avg ₹/L";
    if ($("smPumpEconCol")) $("smPumpEconCol").textContent = isImp ? "Avg mpg" : "Avg km/L";
    if ($("smPumpCostCol")) $("smPumpCostCol").textContent = isImp ? "Cost / mi" : "Cost / km";
    const src = (smPumpMode === "brand" ? (sm.brand_comparison || []) : (sm.pump_mileage_ranking || [])).slice();
    src.sort((a, b) => smPumpSort === "cost"
      ? (a.cost_per_km == null) - (b.cost_per_km == null) || ((a.cost_per_km ?? 9999) - (b.cost_per_km ?? 9999)) || (b.fills - a.fills)
      : (a.avg_kml == null) - (b.avg_kml == null) || ((b.avg_kml ?? 0) - (a.avg_kml ?? 0)) || ((a.cost_per_km ?? 9999) - (b.cost_per_km ?? 9999)));
    const winner = src.find((r) => (smPumpSort === "cost" ? r.cost_status : r.sample_status) === "winner");
    const hasTie = src.some((r) => (smPumpSort === "cost" ? r.cost_status : r.sample_status) === "tie");
    if ($("smPumpVerdict")) {
      $("smPumpVerdict").textContent = winner
        ? `${smPumpSort === "cost" ? "Lowest ₹/km" : "Best real mileage"}: ${smPumpMode === "brand" ? winner.brand : maskStation(winner.name)} (${smPumpSort === "cost" ? fmtCostPerDist(winner.cost_per_km) : fmtEcon(winner.avg_kml)})`
        : hasTie
          ? "Top options are tied within ±3% · ≥2 pure cycles for winner"
          : "Matched to the previous full tank you actually burned · ≥2 pure cycles for winner";
    }
    tbody.innerHTML = src.length ? src.map((r) => {
      const statusKey = smPumpSort === "cost" ? r.cost_status : r.sample_status;
      const badge = statusKey === "winner"
        ? `<span class="badge badge-ok">${smPumpSort === "cost" ? "Lowest ₹" : "Best"}</span>`
        : statusKey === "tie"
          ? '<span class="badge badge-accent">Tie ±3%</span>'
          : statusKey === "insufficient"
            ? `<span class="badge">Need ≥2 (${r.cycles_measured || 0})</span>`
            : "";
      const title = smPumpMode === "brand"
        ? `${esc(r.brand)}`
        : `${esc(maskStation(r.name))} <span class="text-muted">(${esc(r.brand)} · ${esc(r.fuel_type)})</span>`;
      const cycTxt = `${r.cycles_measured || 0} pure${r.mixed_cycles ? ` · ${r.mixed_cycles} mix` : ""}`;
      const filterQ = smPumpMode === "brand" ? r.brand : r.name;
      const isRowLink = !priv && !(smPumpMode === "brand" && (!r.brand || r.brand === "Other" || r.brand === "Unknown"));
      return `<tr class="${isRowLink ? "sm-row-link" : ""}" ${isRowLink ? `role="button" tabindex="0" aria-label="Filter fuel log by ${esc(filterQ)}" data-sm-fuel-q="${esc(filterQ)}"` : ""}>
        <td class="font-semibold text-primary"><span class="flex flex-wrap items-center gap-1.5">${title}${badge}</span></td>
        <td class="num whitespace-nowrap">${cycTxt}</td>
        <td class="num whitespace-nowrap">${r.avg_price_l != null ? fmtPricePerVol(r.avg_price_l) : "—"}</td>
        <td class="num font-semibold whitespace-nowrap ${statusKey === "winner" && smPumpSort === "kml" ? "text-ok" : ""}">${r.avg_kml != null ? fmtEcon(r.avg_kml) : "—"}</td>
        <td class="num whitespace-nowrap ${statusKey === "winner" && smPumpSort === "cost" ? "text-ok" : ""}">${r.cost_per_km != null ? fmtCostPerDist(r.cost_per_km) : "—"}</td>
      </tr>`;
    }).join("") : '<tr><td colspan="5" class="text-center text-muted py-4">Log ≥2 full tanks with station names to compare pump &amp; brand mileage.</td></tr>';
    tbody.querySelectorAll("[data-sm-fuel-q]").forEach((el) => {
      el.onclick = () => jumpToFuelFilter(el.dataset.smFuelQ);
      el.onkeydown = (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); jumpToFuelFilter(el.dataset.smFuelQ); } };
    });
  };
  if (!smPumpBound) {
    smPumpBound = true;
    const bind = (id, fn) => $(id)?.addEventListener("click", () => { fn(); smRenderPumpFn?.(); });
    bind("smPumpModeBrand", () => { smPumpMode = "brand"; });
    bind("smPumpModePump", () => { smPumpMode = "pump"; });
    bind("smPumpSortKml", () => { smPumpSort = "kml"; });
    bind("smPumpSortCost", () => { smPumpSort = "cost"; });
  }
  smRenderPumpFn = renderPumpBrandTable;
  renderPumpBrandTable();

  const svcs = sm.service_forecasts || [];
  $("smServiceForecasts").innerHTML = svcs.length ? svcs.map((m) => `
    <div class="smart-item-row sm-row-link" role="button" tabindex="0" data-sm-go-tab="health">
      <div class="min-w-0"><div class="font-medium text-primary truncate">${esc(m.item_name)}</div><div class="text-[11px] text-muted tabular-nums">${fmtDist(m.remaining_km, 0)} remaining</div></div>
      <div class="text-right tabular-nums shrink-0"><div class="text-primary font-semibold">${esc(m.est_due_date || "—")}</div><div class="text-[11px] text-muted">${m.est_days_left != null ? "~" + m.est_days_left + "d" : ""}</div></div>
    </div>`).join("") : '<div class="text-muted py-3 text-center">No active service schedules yet.</div>';
  $("smServiceForecasts").querySelectorAll("[data-sm-go-tab]").forEach((el) => {
    el.onclick = () => switchTab(el.dataset.smGoTab);
    el.onkeydown = (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); switchTab(el.dataset.smGoTab); } };
  });

  const gfs = priv ? [] : state.data.geofences || [];
  $("smGeofenceList").innerHTML = priv
    ? '<div class="text-muted py-2">Hidden in Privacy Mode.</div>'
    : gfs.length
      ? gfs.map((g) => `<div class="smart-item-row"><span class="text-primary font-medium truncate">${esc(g.name)} <span class="text-muted font-normal">(${g.radius_m}m)</span></span><div class="sm-gf-actions"><button type="button" data-edit-gf="${g.id}" class="btn btn-sm btn-ghost">Edit</button><button type="button" data-del-gf="${g.id}" class="btn btn-sm btn-ghost btn-ghost-danger">Delete</button></div></div>`).join("")
      : '<div class="text-muted py-2">No saved places yet.</div>';
  $("smGeofenceList").querySelectorAll("[data-edit-gf]").forEach((b) => b.onclick = () => {
    if (demoMode) return showToast("Exit Demo Mode to edit saved places.", "info");
    const gf = gfs.find((x) => String(x.id) === String(b.dataset.editGf));
    if (!gf) return;
    smEditingGfId = gf.id;
    if ($("gfEditId")) $("gfEditId").value = String(gf.id);
    if ($("gfName")) $("gfName").value = gf.name || "";
    if ($("gfLat")) $("gfLat").value = gf.lat != null ? String(gf.lat) : "";
    if ($("gfLon")) $("gfLon").value = gf.lon != null ? String(gf.lon) : "";
    if ($("gfRadius")) $("gfRadius").value = String(gf.radius_m || 250);
    if ($("gfSubmitBtn")) $("gfSubmitBtn").textContent = "Save";
    $("gfCancelEditBtn")?.classList.remove("hidden");
    $("gfName")?.focus();
  });
  $("smGeofenceList").querySelectorAll("[data-del-gf]").forEach((b) => b.onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to edit saved places.", "info");
    if (!await confirmDialog({ title: "Remove saved place?", body: "This geofence will be moved to Trash and can be restored.", confirmText: "Remove", destructive: true })) return;
    if (b.disabled) return;
    b.disabled = true;
    try {
      const r = await fetch(`/api/geofences/${b.dataset.delGf}`, { method: "DELETE" });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) {
        applyDashboard(j.dashboard);
        undoDeleteToast("Saved place removed.", "geofences", b.dataset.delGf);
      } else {
        showToast(j.error || `Failed to remove saved place (HTTP ${r.status}).`, "warning");
      }
    } catch {
      showToast("Network error while removing saved place.", "danger");
    } finally {
      b.disabled = false;
    }
  });

  const truthRows = fa.truth_matrix || [];
  $("smTruthBody").innerHTML = truthRows.length ? truthRows.map((row) => `
    <tr>
      <td class="font-medium text-primary">${esc(row.metric)}</td>
      <td><span class="badge ${row.source === "LIVE" ? "badge-ok" : row.source.includes("LAGGED") ? "badge-warn" : row.source === "N/A" ? "" : "badge-accent"}">${esc(row.source)}</span></td>
      <td class="text-muted">${esc(row.detail)}</td>
    </tr>`).join("") : `<tr><td colspan="3" class="text-center text-muted py-4">No telemetry truth rows recorded yet.</td></tr>`;

  if (sm.heatmap) {
    $("smPeakHour").textContent = sm.heatmap.peak_hour != null ? `Peak ${String(sm.heatmap.peak_hour).padStart(2, "0")}:00` : "";
    $("smPeakDay").textContent = sm.heatmap.peak_day ? `Peak ${sm.heatmap.peak_day}` : "";
    if ($("smHeatmapDetails")?.open) renderSmartHeatmaps(sm);
  }
}

function renderSmartHeatmaps(sm) {
  if (!sm?.heatmap) return;
  const pal = getChartPalette();
  const totalHourTrips = (sm.heatmap.by_hour || []).reduce((s, h) => s + Number(h.trips || 0), 0);
  const totalDayDist = (sm.heatmap.by_day || []).reduce((s, d) => s + Number(d.distance_km || 0), 0);
  $("smHourEmpty")?.classList.toggle("hidden", totalHourTrips > 0);
  $("smDayEmpty")?.classList.toggle("hidden", totalDayDist > 0);
  if (totalHourTrips > 0) {
    renderBarChart("smHour", "smHourChart", sm.heatmap.by_hour.map((h) => String(h.hour).padStart(2, "0")), [{ label: "Trips", data: sm.heatmap.by_hour.map((h) => h.trips), backgroundColor: pal.accent, borderRadius: 4 }], false, false, { y: " trips" });
  }
  if (totalDayDist > 0) {
    renderBarChart("smDay", "smDayChart", sm.heatmap.by_day.map((d) => d.day), [{ label: state.unit === "imperial" ? "mi" : "km", data: sm.heatmap.by_day.map((d) => state.unit === "imperial" ? Number((d.distance_km * 0.621371).toFixed(1)) : d.distance_km), backgroundColor: pal.ok, borderRadius: 5 }], false, false, { y: state.unit === "imperial" ? " mi" : " km" });
  }
}

function renderFuel() {
  const f = state.data.fuelio;
  const priv = isPrivacyMode();
  const activeFilter = state.fuelFilter || "all";
  document.querySelectorAll("[data-fuel-filter]").forEach((b) => b.classList.toggle("is-active", b.dataset.fuelFilter === activeFilter));
  if ($("fuelCsvExportLink")) {
    $("fuelCsvExportLink").href = fuelExportUrl();
    $("fuelCsvExportLink").textContent = priv ? "Private CSV" : "Full CSV";
  }
  const allRefuels = f.refuels || [];
  const q = ($("fuelSearchInput").value || "").trim().toLowerCase();
  const refuels = getFilteredFuelRows(allRefuels);
  const isFiltered = Boolean(q || activeFilter !== "all");
  $("fuelCsvFilteredBtn")?.classList.toggle("hidden", !isFiltered || !refuels.length || demoMode);
  const fBar = $("fuelFilteredBar");
  if (fBar) {
    if (isFiltered || (priv && q)) {
      const fLit = refuels.reduce((s, r) => s + Number(r.liters_actual || 0), 0);
      const fSpend = refuels.reduce((s, r) => s + Number(r.effective_cost_inr ?? r.cost_inr ?? 0), 0);
      const privNote = priv && q ? ' <span class="text-warn">· Privacy Mode: station &amp; note search paused</span>' : "";
      fBar.innerHTML = `<span>Filtered: <strong class="text-primary">${refuels.length}</strong> of ${allRefuels.length} fills · ${fmtVol(fLit, 1)} · ${fmtINR(fSpend)}${privNote}</span>`;
      fBar.classList.remove("hidden");
    } else {
      fBar.classList.add("hidden");
    }
  }
  const groups = {};
  refuels.forEach((r) => { const m = String(r.event_time || "").slice(0, 7); (groups[m] = groups[m] || []).push(r); });
  const badges = {
    baseline: ["", "Baseline", "Starting full tank anchor for mileage calculations", "neutral"],
    full: ["badge-ok", "Full", "Closed full-to-full cycle", "full"],
    partial: ["badge-warn", "Partial", "Counted on the next full tank", "partial"],
    missed_prev: ["badge-danger", "Missed prev", "Chain reset to avoid skewed mileage", "danger"],
    first_full_after_missed: ["badge-accent", "First full after missed", "New clean full-tank baseline", "accent"],
    invalid_delta: ["badge-danger", "Invalid odo", "Odometer did not advance since previous anchor", "danger"],
    incomplete: ["badge-warn", "Incomplete", "Missing liters or odometer", "partial"],
  };

  const st = f.stats || {};
  const econFactor = state.unit === "imperial" ? 2.35215 : 1;
  const econUnit = state.unit === "imperial" ? " mpg" : " km/L";
  const avgPriceL = st.total_fuel_liters > 0 ? st.total_fuel_spend / st.total_fuel_liters : null;
  if ($("fuelHeroAvg")) $("fuelHeroAvg").textContent = fmtEcon(st.weighted_avg_kml);
  if ($("fuelHeroLast")) $("fuelHeroLast").textContent = fmtEcon(st.last_kml);
  if ($("fuelHeroLastSub")) {
    if (st.weighted_avg_kml != null && st.last_kml != null) {
      const diff = (st.last_kml - st.weighted_avg_kml) * econFactor;
      const cls = diff >= 0 ? "badge-ok" : (st.last_kml - st.weighted_avg_kml) < -1 ? "badge-warn" : "";
      $("fuelHeroLastSub").innerHTML = `<span class="badge ${cls} fuel-disc-pill tabular-nums">${diff >= 0 ? "+" : ""}${diff.toFixed(state.unit === "imperial" ? 1 : 2)}${econUnit} vs avg</span>`;
    } else {
      $("fuelHeroLastSub").textContent = "Awaiting 2 full fills";
    }
  }
  if ($("fuelHeroSpend")) $("fuelHeroSpend").textContent = fmtINR(st.total_fuel_spend);
  if ($("fuelHeroSpendSub")) $("fuelHeroSpendSub").textContent = avgPriceL != null ? `Avg ${fmtPricePerVol(avgPriceL)}` : "—";
  if ($("fuelHeroCpk")) $("fuelHeroCpk").textContent = st.fuel_cost_per_km != null ? fmtCostPerDist(st.fuel_cost_per_km) : "—";
  if ($("fuelHeroCountSub")) $("fuelHeroCountSub").textContent = `${st.fill_count ?? 0} fills · ${fmtVol(st.total_fuel_liters, 1)}`;

  const matchBar = "";
  const validPrices = allRefuels.map((r) => Number(r.price_per_l)).filter((n) => Number.isFinite(n) && n > 0).sort((a, b) => a - b);
  const medPrice = validPrices.length ? validPrices[Math.floor(validPrices.length / 2)] : null;
  const meanKml = Number(st.weighted_avg_kml || 0);
  const allSortedAsc = [...allRefuels].sort((a, b) => String(a.event_time || "").localeCompare(String(b.event_time || "")));
  const prevPriceById = new Map();
  const lastGradePrice = new Map();
  for (const x of allSortedAsc) {
    const p = Number(x.price_per_l);
    const ftKey = String(x.fuel_type || "").toLowerCase();
    if (Number.isFinite(p) && p > 0) {
      if (lastGradePrice.has(ftKey)) prevPriceById.set(x.id, lastGradePrice.get(ftKey));
      lastGradePrice.set(ftKey, p);
    }
  }

  // Clean 3-zone Fuel Log card anatomy with semantic accent rail & deduplicated station text
  const monthsHtml = Object.keys(groups).sort().reverse().map((m) => {
    const mRows = groups[m];
    const mSpend = mRows.reduce((s, r) => s + Number(r.effective_cost_inr ?? r.cost_inr ?? 0), 0);
    const mLit = mRows.reduce((s, r) => s + Number(r.liters_actual ?? 0), 0);
    return `
    <div class="space-y-3">
      <div class="fuel-month-hdr">
        <div class="micro-label">${esc(monthLabel(m))}</div>
        <div class="fuel-month-pill">${mRows.length} fill${mRows.length === 1 ? "" : "s"} · ${fmtVol(mLit, 1)} · ${fmtINR(mSpend)}</div>
      </div>
      <div class="grid grid-cols-1 md:grid-cols-2 fuel-card-grid">${mRows.map((r) => {
        const [bc, bt, bTitle, tone] = badges[r.status_badge] || badges.full;
        const cleanNotes = maskText(dedupeStationNotes(r.notes, r.station));
        const stDisplay = r.station ? maskStation(r.station) : "";
        const disc = Number(r.discount || 0);
        const kmlAnomaly = meanKml > 0 && r.computed_kml != null && Math.abs(Number(r.computed_kml) - meanKml) / meanKml > 0.25;
        const priceAnomaly = medPrice != null && r.price_per_l != null && Math.abs(Number(r.price_per_l) - medPrice) > 10;
        const prevP = prevPriceById.get(r.id);
        const curP = Number(r.price_per_l);
        const pDelta = (prevP != null && Number.isFinite(curP) && curP > 0 && Math.abs(curP - prevP) >= 0.1) ? (curP - prevP) : null;
        const pDeltaHtml = pDelta != null
          ? `<span class="badge ${pDelta > 0 ? "badge-warn" : "badge-ok"} fuel-disc-pill tabular-nums" title="Compared to previous ${esc(r.fuel_type)} fill">${pDelta > 0 ? "+" : "−"}${fmtPricePerVol(Math.abs(pDelta))}</span>`
          : "";
        const rowLbl = `${String(r.event_time || "").slice(0, 10)} ${fmtINR(r.effective_cost_inr ?? r.cost_inr)}`;
        return `
        <article class="card card-hover fuel-card p-4 pl-5 flex flex-col gap-3 text-xs" data-tone="${tone}">
          <!-- Zone 1: Cost & Volume Left | Odometer & Delta Right -->
          <div class="flex items-start justify-between gap-3">
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-1.5">
                <div class="fuel-card-cost">${fmtINR(r.effective_cost_inr ?? r.cost_inr)}</div>
                ${disc > 0 ? `<span class="badge badge-ok tabular-nums fuel-disc-pill">−${fmtINR(disc)} disc</span>` : ""}
                ${pDeltaHtml}
              </div>
              <div class="fuel-card-meta">${fmtVol(r.liters_actual, 2)} @ ${fmtPricePerVol(r.price_per_l)} · ${esc(String(r.event_time || "").slice(0, 16))}</div>
            </div>
            <div class="text-right tabular-nums shrink-0">
              <div class="fuel-card-odo">${r.odometer_km != null ? `${(Number(r.odometer_km) * (state.unit === "imperial" ? 0.621371 : 1)).toLocaleString("en-IN", { maximumFractionDigits: 0 })} ${state.unit === "imperial" ? "mi" : "km"}` : "—"}</div>
              ${r.distance_since_prev_km != null ? `<span class="badge mt-1">+${fmtDist(r.distance_since_prev_km, 0)}</span>` : ""}
            </div>
          </div>

          <!-- Zone 2: Deduplicated Station + Grade + Fill-Chain Status + Anomaly Flags -->
          <div class="flex flex-wrap items-center gap-1.5">
            ${stDisplay ? `<span class="inline-flex items-center gap-1.5 font-medium text-primary mr-1">${icon("pin", 12, "text-muted")}${esc(stDisplay)}</span>` : ""}
            <span class="badge">${esc(r.fuel_type)}</span>
            <span class="badge ${bc}" title="${esc(bTitle)}">${bt}</span>
            ${r.computed_kml != null ? `<span class="badge badge-ok tabular-nums">${fmtEcon(r.computed_kml)}</span>` : ""}
            ${kmlAnomaly ? `<span class="badge badge-warn" title="Mileage differs >25% from weighted average — check liters/odometer">Check km/L</span>` : ""}
            ${priceAnomaly ? `<span class="badge badge-warn" title="Price differs >₹10/L from median — verify pump rate">Check ₹/L</span>` : ""}
            ${r.weather_temp_c !== null && r.weather_temp_c !== undefined ? `<span class="badge tabular-nums">${icon("cloudSun", 11)} ${r.weather_temp_c}°C</span>` : ""}
            ${r.attachments?.length ? `<button type="button" class="badge tabular-nums cursor-pointer" data-view-receipts="${r.id}" aria-label="Preview ${r.attachments.length} receipt attachment(s) for ${esc(rowLbl)}">${icon("paperclip", 11)} ${r.attachments.length}</button>` : ""}
          </div>

          <!-- Zone 3: Structured Metadata Left | Quiet Ghost Actions Right -->
          <div class="flex flex-wrap items-center justify-between gap-2 fuel-card-foot border-t">
            <div class="fuel-card-notes min-w-0 flex-1">${cleanNotes ? esc(cleanNotes) : "—"}</div>
            <div class="flex items-center gap-1 shrink-0">
              ${!demoMode && !priv ? `<button type="button" class="btn btn-sm btn-ghost" data-repeat-refuel="${r.id}" aria-label="Repeat fill-up ${esc(rowLbl)}">Repeat</button>` : ""}
              <button type="button" class="btn btn-sm btn-ghost" data-edit-refuel="${r.id}" aria-label="Edit fill-up ${esc(rowLbl)}">Edit / Receipt</button>
              <button type="button" class="btn btn-sm btn-ghost btn-ghost-danger" data-revision="${r.edit_revision ?? 0}" data-del-refuel="${r.id}" aria-label="Delete fill-up ${esc(rowLbl)}">Delete</button>
            </div>
          </div>
        </article>`;
      }).join("")}</div>
    </div>`;
  }).join("");

  $("fuelSub-list").innerHTML = monthsHtml
    ? matchBar + monthsHtml
    : `${matchBar}<div class="card p-8 text-center space-y-3 text-xs text-muted">
        <div>${(q || activeFilter !== "all") ? "No fill-ups match your filter." : "No fill-ups logged yet."}</div>
        <div class="flex flex-wrap justify-center gap-2">
          <button type="button" class="btn btn-primary btn-sm" id="emptyAddFuelBtn">+ Add Fill-Up</button>
          ${(!q && activeFilter === "all") ? '<button type="button" class="btn btn-sm" id="emptyImportFuelBtn">Import CSV Backup</button>' : ""}
        </div>
      </div>`;
  $("emptyAddFuelBtn")?.addEventListener("click", () => openRefuelModal(null, false));
  $("emptyImportFuelBtn")?.addEventListener("click", () => {
    switchTab("reports");
    setTimeout(() => $("fuelioCsvFile")?.closest(".card")?.scrollIntoView({ behavior: "smooth", block: "center" }), 60);
  });

  $("fuelSub-list").querySelectorAll("[data-repeat-refuel]").forEach((b) => b.onclick = () => {
    const src = f.refuels.find((x) => x.id === Number(b.dataset.repeatRefuel));
    if (!src) return;
    openRefuelModal(null, false);
    if ($("refuelModal")?.classList.contains("hidden")) return;
    applyRepeatFill(src);
  });
  $("fuelSub-list").querySelectorAll("[data-edit-refuel]").forEach((b) => b.onclick = () => openRefuelModal(f.refuels.find((x) => x.id === Number(b.dataset.editRefuel))));
  $("fuelSub-list").querySelectorAll("[data-view-receipts]").forEach((b) => b.onclick = () => openReceiptLightbox(f.refuels.find((x) => x.id === Number(b.dataset.viewReceipts))));
  $("fuelSub-list").querySelectorAll("[data-del-refuel]").forEach((b) => b.onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to delete fill-ups.", "info");
    if (!await confirmDialog({ title: "Delete fill-up?", body: "This fill-up will be moved to Trash. You can undo right away.", confirmText: "Move to Trash", destructive: true })) return;
    if (b.disabled) return;
    b.disabled = true;
    try {
        const r = await fetch(`/api/refuels/${b.dataset.delRefuel}?revision=${b.dataset.revision}`, { method: "DELETE" });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) { applyDashboard(j.dashboard); undoDeleteToast("Fill-up moved to Trash.", "refuel_events", b.dataset.delRefuel); }
      else showToast(j.error || `Delete failed (HTTP ${r.status}).`, "warning");
    } catch {
      showToast("Network error while deleting fill-up.", "danger");
    } finally {
      b.disabled = false;
    }
  });

  const fuelStatCard = (label, value, sub = "") => `
    <div class="fuel-stat-tile">
      <div class="micro-label">${esc(label)}</div>
      <div class="fuel-stat-val">${esc(value)}</div>
      ${sub ? `<div class="text-[11px] text-muted mt-1 tabular-nums">${esc(sub)}</div>` : ""}
    </div>`;
  const lastDiffTxt = st.weighted_avg_kml != null && st.last_kml != null
    ? `${(st.last_kml - st.weighted_avg_kml) >= 0 ? "+" : ""}${((st.last_kml - st.weighted_avg_kml) * econFactor).toFixed(state.unit === "imperial" ? 1 : 2)}${econUnit} vs avg`
    : "—";
  const sharedBrands = state.data?.smart?.brand_comparison;
  const useShared = Array.isArray(sharedBrands) && sharedBrands.length > 0;
  const brandRows = useShared
    ? sharedBrands.map((b) => ({
        brand: b.brand,
        fills: b.cycles_measured ? `${b.cycles_measured} pure${b.mixed_cycles ? ` · ${b.mixed_cycles} mix` : ""}` : `${b.fills || 0} fills`,
        avgKml: b.avg_kml,
        avgPrice: b.avg_price_l,
        cpk: b.cost_per_km,
        status: b.sample_status,
      }))
    : (() => {
        const brandMap = {};
        for (const r of allRefuels) {
          if (!r.station && priv) continue;
          const brand = priv ? "Masked" : detectFuelBrand(r.station);
          const b = (brandMap[brand] = brandMap[brand] || { brand, fills: 0, dist: 0, liters: 0, spend: 0, priceSum: 0, priceCnt: 0, pricedKm: 0 });
          b.fills += 1;
          if (Number(r.price_per_l) > 0) { b.priceSum += Number(r.price_per_l); b.priceCnt += 1; }
        }
        for (const r of allRefuels) {
          const brandsUsed = new Set((r.cycle_stations || []).map(s => detectFuelBrand(s || "")));
          if (brandsUsed.size !== 1 || !r.cycle_distance_km || !r.cycle_liters) continue;
          const b = brandMap[[...brandsUsed][0]];
          if (!b) continue;
          b.dist += r.cycle_distance_km;
          b.liters += r.cycle_liters;
          if (r.cycle_cost_inr != null) { b.pricedKm += r.cycle_distance_km; b.spend += r.cycle_cost_inr; }
        }
        return Object.values(brandMap)
          .filter((b) => b.brand !== "Unknown")
          .map((b) => ({
            brand: b.brand,
            fills: b.fills,
            avgKml: b.liters > 0 && b.dist > 0 ? b.dist / b.liters : null,
            avgPrice: b.priceCnt > 0 ? b.priceSum / b.priceCnt : null,
            cpk: b.pricedKm > 0 ? b.spend / b.pricedKm : null,
            status: "",
          }))
          .sort((a, b) => (b.avgKml ?? -1) - (a.avgKml ?? -1));
      })();
  const brandHtml = !priv && brandRows.length
    ? `<div class="card fuel-brand-card p-5 space-y-2.5">
        <div class="fuel-chart-head"><h3 class="text-sm font-semibold text-primary">Mileage by Petrol Brand</h3><button type="button" id="fuelOpenSmartBrandsBtn" class="btn btn-sm btn-ghost text-accent">View in Smart →</button></div>
        <div class="overflow-x-auto"><table class="data-table data-table-compact"><thead><tr><th>Brand</th><th class="num">${useShared ? "Cycles" : "Fills"}</th><th class="num">Weighted Avg</th><th class="num">Avg Price</th><th class="num">${state.unit === "imperial" ? "₹/mi" : "₹/km"}</th></tr></thead>
        <tbody>${brandRows.map((b) => {
          const badge = b.status === "winner" ? ' <span class="badge badge-ok">Best</span>' : b.status === "tie" ? ' <span class="badge badge-accent">Tie ±3%</span>' : "";
          return `<tr><td class="font-semibold text-primary">${esc(b.brand)}${badge}</td><td class="num whitespace-nowrap">${esc(b.fills)}</td><td class="num text-ok font-semibold">${b.avgKml != null ? esc(fmtEcon(b.avgKml)) : "—"}</td><td class="num">${b.avgPrice != null ? esc(fmtPricePerVol(b.avgPrice)) : "—"}</td><td class="num">${b.cpk != null ? esc(fmtCostPerDist(b.cpk)) : "—"}</td></tr>`;
        }).join("")}</tbody></table></div>
      </div>`
    : (priv ? `<div class="card fuel-brand-card p-4 text-xs text-muted">Brand mileage leaderboard hidden in Privacy Mode.</div>` : "");

  $("fuelSub-stats").innerHTML = [
    fuelStatCard("Best Cycle", fmtEcon(st.best_kml), `Worst ${fmtEcon(st.worst_kml)}`),
    fuelStatCard("Fill-Ups", `${st.fill_count ?? 0}`, `${fmtVol(st.total_fuel_liters, 1)} total`),
    fuelStatCard("Avg Fuel Price", avgPriceL != null ? fmtPricePerVol(avgPriceL) : "—", st.last_fuel_price != null ? `Last ${fmtPricePerVol(st.last_fuel_price)}` : "—"),
    fuelStatCard("Measured Cycles", `${st.priced_cycles ?? 0} / ${st.measured_cycles ?? 0}`, "With known fuel cost"),
    `<button type="button" id="fuelCompareGradesBtn" class="fuel-compare-cta"><div><div class="micro-label">Fuel Grade Comparison</div><div class="font-semibold text-sm text-accent mt-1">Compare 91 vs 95 vs E20</div><div class="text-[11px] text-muted mt-0.5">Real-world economy &amp; ₹/km in Smart Insights</div></div><span class="text-accent font-semibold text-base shrink-0" aria-hidden="true">→</span></button>`,
    brandHtml,
  ].join("");
  $("fuelOpenSmartBrandsBtn")?.addEventListener("click", () => {
    switchTab("smart");
    $("smFiTabPump")?.click();
    setTimeout(() => $("smAnchorFuel")?.scrollIntoView({ behavior: "smooth", block: "start" }), 60);
  });
  $("fuelCompareGradesBtn")?.addEventListener("click", () => {
    switchTab("smart");
    $("smFiTabGrade")?.click();
    setTimeout(() => $("smAnchorFuel")?.scrollIntoView({ behavior: "smooth", block: "start" }), 60);
  });
  if (state.activeFuelSub === "charts") renderFuelCharts(refuels);
  if (state.activeFuelSub === "map") renderFuelMap(refuels);
}

function fuelExportUrl() {
  return `/api/export/csv/refuels?vehicle_id=${encodeURIComponent(state.vehicleId || 1)}&private=${isPrivacyMode() ? 1 : 0}`;
}

function renderFuelCharts(filteredRows = null) {
  const pal = getChartPalette();
  const isFiltered = Boolean(($("fuelSearchInput")?.value || "").trim() || (state.fuelFilter && state.fuelFilter !== "all"));
  const rows = filteredRows || getFilteredFuelRows(state.data?.fuelio?.refuels || []);
  const pts = isFiltered
    ? rows.filter((r) => r.computed_kml != null).slice().reverse().map((r) => ({ date: r.event_time, kml: r.computed_kml }))
    : (state.data?.fuelio?.trends?.consumption_points || []);
  if (pts.length) {
    $("fuelEffFullEmpty")?.classList.add("hidden");
    $("fuelEffFullChart")?.setAttribute("aria-label", `Consumption per fill-up chart with ${pts.length} cycles`);
    renderBarChart("fuelEffFull", "fuelEffFullChart", pts.map((p) => String(p.date || "").slice(5, 10)), [{
      label: state.unit === "imperial" ? "mpg" : "km/L",
      data: pts.map((p) => state.unit === "imperial" ? Number((p.kml * 2.35215).toFixed(1)) : p.kml),
      backgroundColor: pal.accent,
      borderRadius: 5,
    }], false, false, { y: state.unit === "imperial" ? " mpg" : " km/L" });
  } else {
    $("fuelEffFullEmpty")?.classList.remove("hidden");
    destroyChart("fuelEffFull");
  }
  const monthly = new Map(), prices = new Map();
  if (isFiltered) for (const r of [...rows].reverse()) {
    const key = r.event_time.slice(0,7);
    if (!monthly.has(key)) monthly.set(key, {month:key, fuel_spend:0, fuel_liters:0});
    const month = monthly.get(key);
    month.fuel_spend += r.effective_cost_inr ?? 0;
    month.fuel_liters += r.liters_actual ?? 0;
    if (r.price_per_l != null) {
      if (!prices.has(r.fuel_type)) prices.set(r.fuel_type, {fuel_type:r.fuel_type, points:[]});
      prices.get(r.fuel_type).points.push({date:r.event_time, price:r.price_per_l});
    }
  }
  const mo = isFiltered ? [...monthly.values()] : state.data?.fuelio?.trends?.monthly || [];
  if (mo.length) {
    $("fuelMonthlyEmpty")?.classList.add("hidden");
    $("fuelMonthlyChart")?.setAttribute("aria-label", `Monthly fuel spend and liters chart across ${mo.length} months`);
    renderBarChart("fuelMonthly", "fuelMonthlyChart", mo.map((m) => monthLabel(m.month)), [
      { label: "Spend ₹", data: mo.map((m) => m.fuel_spend), backgroundColor: pal.accent, borderRadius: 4, yAxisID: "y" },
      { label: state.unit === "imperial" ? "gal" : "Liters", data: mo.map((m) => state.unit === "imperial" ? Number((m.fuel_liters * 0.264172).toFixed(1)) : m.fuel_liters), type: "line", borderColor: pal.ok, yAxisID: "y1" },
    ], false, true, { y: "₹", y1: state.unit === "imperial" ? " gal" : " L" });
  } else {
    $("fuelMonthlyEmpty")?.classList.remove("hidden");
    destroyChart("fuelMonthly");
  }
  // Upgrade #11: Multi-grade price overlay chart
  const pTypes = isFiltered ? [...prices.values()] : (state.data?.fuelio?.trends?.price_by_type || []).filter(t => t.points?.length);
  if (pTypes.length) {
    const allDates = [...new Set(pTypes.flatMap((t) => t.points.map((p) => String(p.date || "").slice(0, 10))))].sort();
    const colors = [pal.accent, pal.ok, pal.warn, "#ec4899", "#06b6d4"];
    const datasets = pTypes.slice(0, 5).map((t, idx) => {
      const byDate = new Map(t.points.map((p) => [String(p.date || "").slice(0, 10), p.price]));
      return {
        label: t.fuel_type,
        data: allDates.map((d) => {
          const v = byDate.get(d);
          return v != null ? (state.unit === "imperial" ? Number((v / 0.264172).toFixed(1)) : v) : null;
        }),
        borderColor: colors[idx % colors.length],
        spanGaps: true,
        tension: 0.25,
        pointRadius: 2.5,
      };
    });
    $("fuelGradeOverlayEmpty")?.classList.add("hidden");
    renderLineChart("fuelGradeOverlay", "fuelGradeOverlayChart", allDates.map((d) => d.slice(5)), datasets, false, { y: state.unit === "imperial" ? "₹/gal" : "₹/L" });
  } else {
    $("fuelGradeOverlayEmpty")?.classList.remove("hidden");
    destroyChart("fuelGradeOverlay");
  }
  // Upgrade #11: Spend by Station horizontal/vertical bar chart
  const stPriv = isPrivacyMode();
  const stSpend = {};
  if (!stPriv) {
    for (const r of rows) {
      const name = String(r.station || "").trim();
      if (!name) continue;
      stSpend[name] = (stSpend[name] || 0) + Number(r.effective_cost_inr ?? r.cost_inr ?? 0);
    }
  }
  const topSt = Object.entries(stSpend).sort((a, b) => b[1] - a[1]).slice(0, 6);
  if (topSt.length) {
    $("fuelStationCostEmpty")?.classList.add("hidden");
    renderBarChart("fuelStationCost", "fuelStationCostChart", topSt.map(([n]) => n.length > 14 ? `${n.slice(0, 13)}…` : n), [{
      label: "Spend ₹",
      data: topSt.map(([, v]) => Number(v.toFixed(0))),
      backgroundColor: pal.ok,
      borderRadius: 5,
    }], false, false, { y: "₹" });
  } else {
    $("fuelStationCostEmpty")?.classList.remove("hidden");
    destroyChart("fuelStationCost");
  }
}

function resetCostForm() {
  if (!$("costForm")) return;
  $("costEditId").value = "";
  if ($("costFormTitle")) $("costFormTitle").textContent = "Add Cost / Income";
  if ($("costSubmitBtn")) $("costSubmitBtn").textContent = "Save Entry";
  $("costForm").reset();
  const det = $("costForm").querySelector("details");
  if (det) det.open = false;
  $("costCancelBtn")?.classList.add("hidden");
}

function renderCosts() {
  const f = state.data.fuelio, st = f.stats;
  const priv = isPrivacyMode();
  $("cStatFuel").textContent = fmtINR(st.total_fuel_spend);
  $("cStatOther").textContent = fmtINR(st.total_other_expense);
  $("cStatIncome").textContent = fmtINR(st.total_income);
  const netSpend = Number(st.total_fuel_spend || 0) + Number(st.total_other_expense || 0) - Number(st.total_income || 0);
  if ($("cStatNetSub")) {
    $("cStatNetSub").textContent = `Net ${fmtINR(netSpend)}`;
    $("cStatNetSub").title = "Net = Fuel + Other Costs − Income";
  }
  if ($("cStatTcoLabel")) $("cStatTcoLabel").textContent = state.unit === "imperial" ? "Total Cost / mi" : "Total Cost / km";
  $("cStatTco").textContent = st.tco_per_km != null ? fmtCostPerDist(st.tco_per_km) : "—";
  $("cStatTcoSub").textContent = `over ${fmtDist(st.odo_span_km, 0)}`;
  if ($("costCsvExportLink")) {
    $("costCsvExportLink").href = `/api/export/csv/costs?vehicle_id=${encodeURIComponent(state.vehicleId || 1)}`;
  }
  const cats = f.cost_categories || [];
  const catColorMap = Object.fromEntries(cats.map((c) => [String(c.id), c.color || "var(--accent)"]));
  const catSig = cats.map((c) => `${c.id}:${c.name}`).join("|");
  const catSel = $("costCategory");
  if (catSel && catSel.dataset.optSig !== catSig) {
    const prevCat = catSel.value;
    catSel.innerHTML = cats.map((c) => `<option value="${c.id}">${esc(c.name)}</option>`).join("");
    catSel.dataset.optSig = catSig;
    if (prevCat && cats.some((c) => String(c.id) === prevCat)) catSel.value = prevCat;
  }
  const typeFilter = state.costTypeFilter || "all";
  document.querySelectorAll("[data-cost-type]").forEach((b) => {
    const active = b.dataset.costType === typeFilter;
    b.classList.toggle("is-active", active);
    b.setAttribute("aria-pressed", String(active));
  });
  $("costCatFilterChips").innerHTML = [`<button type="button" class="subtab-btn ${state.costCatFilter === "all" ? "active" : ""}" aria-pressed="${state.costCatFilter === "all"}" data-cf="all">All</button>`, ...cats.map((c) => `<button type="button" class="subtab-btn ${state.costCatFilter === String(c.id) ? "active" : ""}" aria-pressed="${state.costCatFilter === String(c.id)}" data-cf="${c.id}">${esc(c.name)}</button>`)].join("");
  $("costCatFilterChips").querySelectorAll("[data-cf]").forEach((b) => b.onclick = () => { state.costCatFilter = b.dataset.cf; renderCosts(); });
  const q = ($("costSearchInput")?.value || "").trim().toLowerCase();
  const allCosts = f.costs || [];
  const rows = getFilteredCosts(allCosts);
  const filtered = Boolean(q || state.costCatFilter !== "all" || typeFilter !== "all");
  const filteredTotal = rows.reduce((sum, c) => sum + (c.is_income ? -Number(c.amount || 0) : Number(c.amount || 0)), 0);
  if ($("costMatchCount")) $("costMatchCount").textContent = filtered ? `${rows.length} of ${allCosts.length}` : (allCosts.length ? `${allCosts.length} total` : "");
  $("costFilteredBar")?.classList.toggle("hidden", !filtered);
  if (filtered && $("costFilteredText")) $("costFilteredText").textContent = `${rows.length} matching · Net ${fmtINR(filteredTotal)}${priv ? " · Search excludes masked titles" : ""}`;
  $("costCsvFilteredBtn")?.classList.toggle("hidden", !filtered || !rows.length || demoMode);
  $("costsTableBody").innerHTML = rows.map((c) => {
    const remParts = [];
    if (c.remind_date) remParts.push(esc(c.remind_date));
    if (c.remind_odo != null) remParts.push(esc(fmtDist(c.remind_odo, 0)));
    const isRecurring = Boolean(c.repeat_odo || c.repeat_months);
    const dotCol = /^#[0-9a-fA-F]{3,8}$/.test(String(catColorMap[String(c.category_id)] || "")) ? catColorMap[String(c.category_id)] : "var(--accent)";
    const titleTxt = priv ? maskText(c.title || "") : (c.title || "");
    const noteTxt = !priv && c.notes ? String(c.notes).trim() : "";
    const attCnt = (c.attachments || []).length;
    return `
    <tr>
      <td>
        <div class="flex flex-wrap items-center gap-1.5"><strong class="text-primary font-medium">${esc(titleTxt)}</strong>${isRecurring ? '<span class="badge badge-accent">Recurring</span>' : ""}${attCnt ? `<span class="badge tabular-nums">${icon("paperclip", 10)} ${attCnt}</span>` : ""}</div>
        <div class="text-[11px] text-muted tabular-nums">${esc(c.event_time)}${noteTxt ? ` · ${esc(noteTxt)}` : ""}</div>
      </td>
      <td><button type="button" class="badge cursor-pointer" data-cost-cat-jump="${c.category_id}" aria-label="Filter by ${esc(c.category_name)}"><span class="cost-cat-dot" style="background:${dotCol}"></span>${esc(c.category_name)}</button></td>
      <td class="num">${c.odometer_km != null ? fmtDist(c.odometer_km, 0) : "—"}</td>
      <td class="num font-semibold ${c.is_income ? "text-ok" : "text-primary"}">${c.is_income ? `<span class="badge badge-ok tabular-nums">+${fmtINR(c.amount)}</span>` : fmtINR(c.amount)}</td>
      <td class="text-[11px] text-muted tabular-nums">${remParts.length ? `<span class="badge tabular-nums">${remParts.join(" · ")}</span>` : "—"}</td>
      <td class="num whitespace-nowrap">
        <button type="button" data-dup-cost="${c.id}" class="btn btn-sm btn-ghost" aria-label="Duplicate ${esc(titleTxt)}">Dup</button>
        <button type="button" data-edit-cost="${c.id}" class="btn btn-sm btn-ghost" aria-label="Edit ${esc(titleTxt)}">Edit</button>
        <button type="button" data-del-cost="${c.id}" class="btn btn-sm btn-ghost btn-ghost-danger" aria-label="Delete ${esc(titleTxt)}">Delete</button>
      </td>
    </tr>`;
  }).join("") || `<tr><td colspan="6" class="py-8 text-center text-muted">${!filtered ? "No cost entries yet." : "No matching cost entries."}</td></tr>`;
  $("costsTableBody").querySelectorAll("[data-cost-cat-jump]").forEach((b) => b.onclick = () => {
    const cid = String(b.dataset.costCatJump);
    state.costCatFilter = state.costCatFilter === cid ? "all" : cid;
    renderCosts();
  });
  const fillCostForm = (c, isDup) => {
    if (isPrivacyMode()) return showToast("Exit Privacy Mode to edit or duplicate cost entries.", "info");
    $("costEditId").value = isDup ? "" : c.id;
    $("costEditId").dataset.revision = isDup ? "0" : (c.edit_revision ?? 0);
    if ($("costFormTitle")) $("costFormTitle").textContent = isDup ? "Duplicate Cost" : `Edit Cost #${c.id}`;
    if ($("costSubmitBtn")) $("costSubmitBtn").textContent = isDup ? "Save Entry" : "Update Entry";
    $("costTitle").value = c.title || "";
    $("costCategory").value = c.category_id || 1;
    $("costIsIncome").value = c.is_income ? "1" : "0";
    $("costAmount").value = c.amount ?? "";
    $("costOdo").value = isDup ? (state.data?.latest?.odometer_km ?? "") : (c.odometer_km ?? "");
    $("costTime").value = isDup ? "" : toLocalInputVal(c.event_time);
    $("costRepeatOdo").value = c.repeat_odo || 0;
    $("costRepeatMonths").value = c.repeat_months || 0;
    $("costRemindOdo").value = c.remind_odo ?? "";
    $("costRemindDate").value = c.remind_date || "";
    $("costNotes").value = c.notes || "";
    const hasMore = Boolean(c.repeat_odo || c.repeat_months || c.remind_odo != null || c.remind_date || c.notes);
    $("costMoreBadge")?.classList.toggle("hidden", !hasMore);
    const det = $("costMoreDetails") || $("costForm")?.querySelector("details");
    if (det && hasMore) det.open = true;
    $("costCancelBtn").classList.remove("hidden");
    $("costTitle").focus();
  };
  $("costsTableBody").querySelectorAll("[data-dup-cost]").forEach((b) => b.onclick = () => {
    const c = f.costs.find((x) => x.id === Number(b.dataset.dupCost));
    if (c) fillCostForm(c, true);
  });
  $("costsTableBody").querySelectorAll("[data-edit-cost]").forEach((b) => b.onclick = () => {
    const c = f.costs.find((x) => x.id === Number(b.dataset.editCost));
    if (c) fillCostForm(c, false);
  });
  $("costsTableBody").querySelectorAll("[data-del-cost]").forEach((b) => b.onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to delete cost entries.", "info");
    if (!await confirmDialog({ title: "Delete cost entry?", body: "This expense will be moved to Trash.", confirmText: "Move to Trash", destructive: true })) return;
    if (b.disabled) return;
    b.disabled = true;
    try {
      const r = await fetch(`/api/costs/${b.dataset.delCost}`, { method: "DELETE" });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) { applyDashboard(j.dashboard); undoDeleteToast("Cost moved to Trash.", "costs", b.dataset.delCost); }
      else showToast(j.error || `Delete failed (HTTP ${r.status}).`, "warning");
    } catch {
      showToast("Network error while deleting cost.", "danger");
    } finally {
      b.disabled = false;
    }
  });
  const cd = f.trends.cost_by_category || [];
  if (cd.length) {
    $("costDonutEmpty")?.classList.add("hidden");
    renderDonutChart("costDonut", "costDonutChart", cd.map((x) => x.name), cd.map((x) => x.total), cd.map((x) => x.color), "₹");
  } else {
    $("costDonutEmpty")?.classList.remove("hidden");
    destroyChart("costDonut");
  }
  const mo = f.trends.monthly || [];
  if (mo.length) {
    const pal = getChartPalette();
    $("costStackedEmpty")?.classList.add("hidden");
    renderBarChart("costStacked", "costStackedChart", mo.map((m) => monthLabel(m.month)), [
      { label: "Fuel", data: mo.map((m) => m.fuel_spend), backgroundColor: pal.accent, borderRadius: 4 },
      { label: "Costs", data: mo.map((m) => m.other_cost), backgroundColor: pal.warn, borderRadius: 4 },
    ], true, false, { y: "₹" });
  } else {
    $("costStackedEmpty")?.classList.remove("hidden");
    destroyChart("costStacked");
  }
}

function resetFavStationForm() {
  if (!$("favStationForm")) return;
  if ($("favEditId")) $("favEditId").value = "";
  if ($("favSubmitBtn")) $("favSubmitBtn").textContent = "+ Save Favorite";
  $("favCancelBtn")?.classList.add("hidden");
  $("favStationForm").reset();
}

function stationLatestGps() {
  return state.data?.smart?.is_bluelink_vehicle !== false ? state.data?.latest : null;
}

function isStationFavorited(name) {
  const key = String(name || "").trim().toLowerCase();
  if (!key) return false;
  return (state.data?.fuelio?.fav_stations || []).some((f) => String(f.name || "").trim().toLowerCase() === key);
}

function getFilteredOsmResults(list) {
  if (!Array.isArray(list) || !list.length) return [];
  if (stPoiCategory !== "fuel" || stBrandFilter === "all") return list;
  return list.filter((s) => detectFuelBrand(`${s.name || ""} ${s.brand || ""}`) === stBrandFilter);
}

function syncStationViewUi() {
  document.querySelectorAll("[data-st-cat]").forEach((b) => {
    const act = b.dataset.stCat === stPoiCategory;
    b.classList.toggle("is-active", act);
    b.setAttribute("aria-pressed", String(act));
  });
  document.querySelectorAll("[data-st-view]").forEach((b) => {
    const act = b.dataset.stView === stViewMode;
    b.classList.toggle("active", act);
    b.setAttribute("aria-pressed", String(act));
  });
  $("stMapStage")?.classList.toggle("hidden", stViewMode === "list");
  $("osmResultsList")?.classList.toggle("st-list-expanded", stViewMode === "list");
}

function renderOsmResultsList(list, isRoute = false) {
  const host = $("osmResultsList");
  const nearCard = $("stNearestCard");
  const brandRow = $("stBrandFilterRow");
  const seeMoreBtn = $("stSeeMoreBtn");
  if (!host) return;
  syncStationViewUi();
  const isPriv = isPrivacyMode();
  const showBrand = !isPriv && !isRoute && stPoiCategory === "fuel" && list.length > 0;
  if (brandRow) {
    brandRow.classList.toggle("hidden", !showBrand);
    if (showBrand) {
      const brands = Array.from(new Set(list.map((s) => detectFuelBrand(`${s.name || ""} ${s.brand || ""}`))));
      const ordered = ["all", ...brands.filter((b) => b !== "Unknown").sort()];
      if (stBrandFilter !== "all" && !ordered.includes(stBrandFilter)) stBrandFilter = "all";
      brandRow.innerHTML = ordered.map((b) => `<button type="button" class="trip-filter-chip ${stBrandFilter === b ? "is-active" : ""}" data-st-brand="${esc(b)}">${b === "all" ? "All" : esc(b)}</button>`).join("");
      brandRow.querySelectorAll("[data-st-brand]").forEach((btn) => btn.onclick = () => {
        stBrandFilter = btn.dataset.stBrand || "all";
        renderOsmResultsList(lastOsmResults, lastOsmIsRoute);
        if (state.activeTab === "stations") {
          renderStationsMap(state.data?.fuelio?.visited_stations, state.data?.fuelio?.fav_stations, stationLatestGps(), getFilteredOsmResults(lastOsmResults), lastOsmRouteCoords);
        }
      });
    } else {
      brandRow.innerHTML = "";
    }
  }
  const filtered = isRoute ? list : getFilteredOsmResults(list);
  if (seeMoreBtn) {
    const canExpand = !isPriv && !demoMode && !isRoute && stRadiusM < 30000;
    seeMoreBtn.classList.toggle("hidden", !canExpand);
    const nextKm = stRadiusM < 15000 ? 15 : 30;
    seeMoreBtn.textContent = `See more (${nextKm} km)`;
  }
  if (nearCard) {
    if (isPriv || !filtered.length) {
      nearCard.classList.add("hidden");
      nearCard.innerHTML = "";
    } else {
      const top = filtered[0];
      const topDist = isRoute ? (top.distance_from_route_km ?? top.distance_km) : top.distance_km;
      const hasCoords = Number.isFinite(Number(top.lat)) && Number.isFinite(Number(top.lon));
      const mapsUrl = hasCoords ? `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(`${top.lat},${top.lon}`)}` : "";
      const saved = isStationFavorited(top.name);
      nearCard.classList.remove("hidden");
      nearCard.innerHTML = `
        <div class="min-w-0">
          <div class="micro-label">Nearest · ${esc(ST_POI_LABELS[stPoiCategory] || "Place")}</div>
          <div class="text-sm font-semibold text-primary truncate mt-0.5">${esc(top.name)}</div>
          <div class="text-[11px] text-muted tabular-nums">${topDist != null ? esc(isRoute ? `${fmtDist(topDist, 2)} off route` : fmtDist(topDist, 1)) : "—"}${top.brand && top.brand !== top.name ? ` · ${esc(top.brand)}` : ""}${top.open_24_7 ? " · 24/7" : ""}</div>
        </div>
        <div class="flex items-center gap-1.5 shrink-0">
          ${mapsUrl ? `<a href="${esc(mapsUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-primary btn-sm">Navigate →</a>` : ""}
          <button type="button" class="btn btn-sm" id="stNearSaveBtn" ${saved ? "disabled" : ""}>${saved ? "Saved" : "+ Fav"}</button>
        </div>`;
      $("stNearSaveBtn")?.addEventListener("click", () => {
        host.querySelector('[data-osm-fav="0"]')?.click();
      });
    }
  }
  if (!filtered.length) {
    host.innerHTML = isRoute
      ? '<div class="text-muted p-2">No stations found along this route.</div>'
      : `<div class="text-muted p-2">No ${esc((ST_POI_LABELS[stPoiCategory] || "places").toLowerCase())} found within ${Math.round(stRadiusM / 1000)} km.</div>`;
    return;
  }
  host.innerHTML = filtered.map((s, idx) => {
    const hasCoords = Number.isFinite(Number(s.lat)) && Number.isFinite(Number(s.lon));
    const mapsUrl = hasCoords ? `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(`${s.lat},${s.lon}`)}` : "";
    const distRaw = isRoute ? (s.distance_from_route_km ?? s.distance_km) : s.distance_km;
    const distLbl = distRaw != null ? (isRoute ? `${fmtDist(distRaw, 2)} off route` : fmtDist(distRaw, 1)) : "—";
    const saved = isStationFavorited(s.name);
    return `<div class="st-row-card flex-wrap">
      <div class="min-w-0">
        <div class="text-primary font-medium truncate">${esc(s.name)}</div>
        <div class="text-[11px] text-muted tabular-nums mt-0.5">${esc(distLbl)}${s.open_24_7 ? " · 24/7" : ""}${s.address ? ` · ${esc(s.address)}` : ""}</div>
      </div>
      <div class="flex items-center gap-1.5 shrink-0">
        ${mapsUrl ? `<a href="${esc(mapsUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-sm">Maps →</a>` : ""}
        <button type="button" class="btn btn-sm" data-osm-fav="${idx}" ${saved ? "disabled" : ""}>${saved ? "Saved" : "+ Fav"}</button>
      </div>
    </div>`;
  }).join("");
  host.querySelectorAll("[data-osm-fav]").forEach((b) => b.onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to save favorite stations.", "info");
    const st = filtered[Number(b.dataset.osmFav)];
    if (!st || b.disabled) return;
    b.disabled = true;
    try {
      const r = await fetch("/api/stations", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: st.name, brand: st.brand || "", lat: st.lat ?? null, lon: st.lon ?? null }),
      });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) { applyDashboard(j.dashboard); showToast(`Saved ${st.name} to favorites.`, "success"); }
      else { b.disabled = false; showToast(j.error || `Could not save favorite (HTTP ${r.status}).`, "warning"); }
    } catch {
      b.disabled = false;
      showToast("Network error while saving favorite.", "danger");
    }
  });
}

function renderStations() {
  const f = state.data.fuelio;
  const priv = isPrivacyMode();
  const favs = f.fav_stations || [];
  const visitedSorted = (f.visited_stations || []).slice();
  if (visitedSort === "price") {
    visitedSorted.sort((a, b) => (a.last_price_l == null) - (b.last_price_l == null) || ((a.last_price_l ?? 9999) - (b.last_price_l ?? 9999)));
  } else if (visitedSort === "kml") {
    visitedSorted.sort((a, b) => (a.avg_kml == null) - (b.avg_kml == null) || ((b.avg_kml ?? 0) - (a.avg_kml ?? 0)));
  } else {
    visitedSorted.sort((a, b) => Number(b.visits || 0) - Number(a.visits || 0));
  }
  $("visitedStationsList").innerHTML = visitedSorted.length
    ? visitedSorted.map((s) => {
      const hasPin = !priv && s.lat != null && s.lon != null;
      return `
    <div class="st-row-card ${hasPin ? "is-clickable" : ""}" ${hasPin ? `data-pan-lat="${s.lat}" data-pan-lon="${s.lon}"` : ""}>
      <div class="min-w-0">
        <div class="font-medium text-primary truncate">${esc(maskStation(s.name))}${s.is_favorite ? ' <span class="badge badge-warn">Fav</span>' : ""}</div>
        <div class="text-[11px] text-muted tabular-nums mt-0.5">${s.visits}× · ${fmtVol(s.total_liters, 1)}${s.avg_kml != null ? ` · ${fmtEcon(s.avg_kml)}` : ""}</div>
      </div>
      <div class="flex items-center gap-1.5 shrink-0">
        <span class="badge ${s.last_price_l != null ? "badge-ok" : ""} tabular-nums">${fmtPricePerVol(s.last_price_l)}</span>
        ${priv ? "" : `<button type="button" class="btn btn-sm btn-ghost" data-st-fill="${esc(s.name)}" data-st-price="${s.last_price_l ?? ""}" aria-label="Log fill-up at ${esc(s.name)}">+ Fill</button>`}
      </div>
    </div>`;
    }).join("")
    : '<div class="text-muted py-2">No visited stations yet.</div>';
  $("favStationsList").innerHTML = favs.map((s) => {
    const hasPin = !priv && s.lat != null && s.lon != null;
    const meta = [s.brand ? esc(s.brand) : "", s.last_price_l != null ? esc(fmtPricePerVol(s.last_price_l)) : "", (s.lat == null || s.lon == null) ? "No GPS pin" : ""].filter(Boolean).join(" · ");
    const maskedName = maskStation(s.name);
    return `
    <div class="st-row-card ${hasPin ? "is-clickable" : ""}" ${hasPin ? `data-pan-lat="${s.lat}" data-pan-lon="${s.lon}"` : ""}>
      <div class="min-w-0">
        <div class="font-medium text-primary truncate">${esc(maskedName)}</div>
        ${meta ? `<div class="text-[11px] text-muted tabular-nums mt-0.5 truncate">${meta}</div>` : ""}
      </div>
      <div class="flex items-center gap-1 shrink-0">
        ${priv ? "" : `<button type="button" class="btn btn-sm btn-ghost" data-st-fill="${esc(s.name)}" data-st-price="${s.last_price_l ?? ""}" aria-label="Log fill-up at ${esc(maskedName)}">+ Fill</button>`}
        <button type="button" data-edit-fav="${s.id}" class="btn btn-sm btn-ghost" aria-label="Edit ${esc(maskedName)}">Edit</button>
        <button type="button" data-del-fav="${s.id}" class="btn btn-sm btn-ghost btn-ghost-danger" aria-label="Delete ${esc(maskedName)}">Delete</button>
      </div>
    </div>`;
  }).join("") || '<div class="text-muted py-2">No favorites yet.</div>';
  ["visitedStationsList", "favStationsList"].forEach((hostId) => {
    $(hostId)?.querySelectorAll("[data-st-fill]").forEach((b) => b.onclick = (e) => {
      e.stopPropagation();
      if (isPrivacyMode()) return showToast("Exit Privacy Mode to prefill station details.", "info");
      openRefuelModal(null, false);
      if ($("refuelStation")) $("refuelStation").value = b.dataset.stFill || "";
      if (b.dataset.stPrice && $("refuelPrice")) $("refuelPrice").value = b.dataset.stPrice;
    });
    $(hostId)?.querySelectorAll("[data-pan-lat]").forEach((el) => el.onclick = (e) => {
      if (e.target.closest?.("button")) return;
      focusStationOnMap(el.dataset.panLat, el.dataset.panLon);
    });
  });
  $("favStationsList").querySelectorAll("[data-edit-fav]").forEach((b) => b.onclick = () => {
    if (isPrivacyMode()) return showToast("Exit Privacy Mode to edit favorite stations.", "info");
    const s = favs.find((x) => String(x.id) === String(b.dataset.editFav));
    if (!s) return;
    if ($("favEditId")) $("favEditId").value = s.id;
    if ($("favSubmitBtn")) $("favSubmitBtn").textContent = "Update Favorite";
    $("favName").value = s.name || "";
    $("favBrand").value = s.brand || "";
    $("favPrice").value = s.last_price_l ?? "";
    $("favLat").value = s.lat ?? "";
    $("favLon").value = s.lon ?? "";
    $("favCancelBtn")?.classList.remove("hidden");
    $("favName").focus();
  });
  $("favStationsList").querySelectorAll("[data-del-fav]").forEach((b) => b.onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to edit favorite stations.", "info");
    if (!await confirmDialog({ title: "Remove favorite station?", body: "You can restore it anytime from Trash.", confirmText: "Remove", destructive: true })) return;
    if (b.disabled) return;
    b.disabled = true;
    try {
      const r = await fetch(`/api/stations/${b.dataset.delFav}`, { method: "DELETE" });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) {
        if ($("favEditId")?.value === String(b.dataset.delFav)) resetFavStationForm();
        applyDashboard(j.dashboard);
        undoDeleteToast("Favorite removed.", "fav_stations", b.dataset.delFav);
      }
      else showToast(j.error || `Delete failed (HTTP ${r.status}).`, "warning");
    } catch {
      showToast("Network error while removing favorite.", "danger");
    } finally {
      b.disabled = false;
    }
  });
  const rts = (f.trips || []).filter((t) => t.start_lat != null || t.point_count > 0);
  const rtSel = $("onRouteTripSelect");
  if (rtSel) {
    const rtSig = `${priv ? "P" : "U"}|` + rts.map((t) => `${t.uid}:${t.start_time}:${t.title}`).join("|");
    if (rtSel.dataset.optSig !== rtSig) {
      const prevRt = rtSel.value;
      rtSel.innerHTML = rts.length
        ? rts.map((t) => `<option value="${esc(t.uid)}">${esc(String(t.start_time || "").slice(0, 10))} — ${esc(priv ? maskText(t.title) : t.title)}</option>`).join("")
        : '<option value="">No GPS trips available</option>';
      rtSel.dataset.optSig = rtSig;
      if (prevRt && rts.some((t) => t.uid === prevRt)) rtSel.value = prevRt;
    }
  }
  syncStationViewUi();
  if (priv) {
    $("osmResultsBox")?.classList.add("hidden");
    $("stNearestCard")?.classList.add("hidden");
  } else if (lastOsmResults.length && !$("osmResultsBox")?.classList.contains("hidden")) {
    renderOsmResultsList(lastOsmResults, lastOsmIsRoute);
  }
  if (state.activeTab === "stations") {
    renderStationsMap(f.visited_stations, favs, stationLatestGps(), priv ? [] : getFilteredOsmResults(lastOsmResults), priv ? [] : lastOsmRouteCoords);
  }
}

let comparisonSignature, editor, comparisonVersion = 0, resultScroll = 0, listScroll = 0;

function clearComparison() {
  comparisonVersion++;
  $("compareResultGrid").replaceChildren();
}

function sourceName(source) {
  return source === "bluelink" ? "Bluelink" : source === "manual" ? "Manual" : "Imported";
}

function clearSelectedTrip() {
  clearComparison();
  tripDetailAbort?.abort();
  editor = null;
  if (!$("tripModal").classList.contains("hidden")) void closeOverlay("tripModal", {force:true, silent:true});
  $("tripForm").reset();
  $("tripEditId").value = "";
  for (const id of ["journeyLabelInput", "journeyNotesInput"]) $(id).value = "";
  $("saveJourneyMetaBtn").disabled = true;
  $("journeySnapshotsMini").replaceChildren();
  for (const id of ["journeyExportGpx", "journeyExportJson"]) $(id).removeAttribute("href");
  stopPlayback();
  currentRoutePoints = [];
  currentRouteMetaPts = [];
  currentTripSnaps = [];
  currentTripDetail = null;
  state.selectedTrip = null;
  $("journeyDetailPanel")?.classList.add("hidden");
  $("journeyDetailLoading")?.classList.add("hidden");
  $("playbackBar")?.classList.add("hidden");
  $("journeyExportLinks")?.classList.add("hidden");
  $("tripCmpPrevBtn")?.classList.add("hidden");
  $("editTripBtn")?.classList.add("hidden");
  $("deleteTripBtn")?.classList.add("hidden");
  $("journeyDetailEmpty")?.classList.remove("hidden");
}

function toLocalInputVal(ts) {
  if (!ts) return "";
  return String(ts).trim().replace(" ", "T").slice(0, 19);
}

function fromLocalInputVal(val) {
  const s = String(val || "").trim();
  if (!s) return undefined;
  return s.replace("T", " ") + (s.length === 16 ? ":00" : "");
}

// The hub stores naive timestamps in IST regardless of the browser timezone.
function hubNow() {
  return new Date(Date.now() + 330 * 60000).toISOString();
}

function tripFields() {
  const num = id => $(id).value.trim() === "" ? null : Number($(id).value);
  return {
    vehicle_id: state.vehicleId, title: $("tripTitle").value.trim(),
    start_name: $("tripStartName").value, end_name: $("tripEndName").value,
    start_time: fromLocalInputVal($("tripStartTime").value),
    end_time: fromLocalInputVal($("tripEndTime").value) || null,
    distance_km: num("tripDistKm"), duration_min: num("tripDurMin"),
    trip_cost: num("tripCost"), category_id: num("tripCategory"), notes: $("tripNotes").value,
    start_lat: num("tripStartLat"), start_lon: num("tripStartLon"),
    end_lat: num("tripEndLat"), end_lon: num("tripEndLon")
  };
}

function openTripEditor() {
  const baseline = JSON.stringify(tripFields());
  openOverlay("tripModal", {
    origin: editor.trip ? $("editTripBtn") : $("openAddTripBtn"),
    focusEl: $("tripTitle"), dirtyForms: ["tripForm"],
    isDirty: () => JSON.stringify(tripFields()) !== baseline,
    onClose: () => { editor = null; $("tripForm").reset(); }
  });
}

function openAddTripModal(prefill = null) {
  if (!state.data || pendingSelection || demoMode || isPrivacyMode()) return showToast("Leave demo or privacy mode to add trips.", "info");
  $("tripEditId").value = "";
  $("tripForm").reset();
  $("tripModalTitle").textContent = prefill ? "Log Details for Drive Gap" : "Add Manual Trip";
  if ($("tripSubmitBtn")) $("tripSubmitBtn").textContent = "Save Trip";
  $("tripStartTime").value = prefill?.start_time ? toLocalInputVal(prefill.start_time) : hubNow().slice(0, 16);
  if (prefill) {
    if (prefill.title) $("tripTitle").value = prefill.title;
    if (prefill.end_time) $("tripEndTime").value = toLocalInputVal(prefill.end_time);
    if (prefill.distance_km != null && Number.isFinite(Number(prefill.distance_km))) $("tripDistKm").value = Number(prefill.distance_km).toFixed(2);
    if (prefill.notes) $("tripNotes").value = prefill.notes;
  }
  const det = $("tripForm").querySelector(".trip-coord-details");
  if (det) det.open = false;
  editor = { vehicle: state.vehicleId, selection: state.selectedTrip };
  openTripEditor();
}

function findPrevCompareTrip(cur) {
  if (!cur) return null;
  const uid = cur.uid || `${cur.source || "bluelink"}:${cur.id}`;
  const all = (state.data?.fuelio?.trips || []).filter((t) => t.uid && t.uid !== uid);
  if (!all.length) return null;
  const curMs = parseIstMs(cur.start_time);
  const earlier = all.filter((t) => {
    const ms = parseIstMs(t.start_time);
    return Number.isFinite(curMs) && Number.isFinite(ms) ? ms <= curMs : false;
  }).sort((a, b) => parseIstMs(b.start_time) - parseIstMs(a.start_time));
  const pool = earlier.length ? earlier : all;
  const norm = (s) => String(s || "").trim().toLowerCase();
  const sameRoute = cur.start_name && cur.end_name
    ? pool.find((t) => norm(t.start_name) === norm(cur.start_name) && norm(t.end_name) === norm(cur.end_name))
    : null;
  if (sameRoute) return sameRoute;
  const curDist = Number(cur.distance_km || 0);
  if (curDist >= 1) {
    const similar = pool.find((t) => t.status !== "recovered" && Number(t.distance_km || 0) >= 1 && Math.abs(Number(t.distance_km) - curDist) / curDist <= 0.25);
    if (similar) return similar;
  }
  return pool[0] || null;
}

function openEditTripModal(j) {
  if (!j || j.source === "bluelink") return;
  if (isPrivacyMode() || pendingSelection || demoMode || j.id !== state.selectedTrip?.id || j.source !== state.selectedTrip?.source) return;
  $("tripForm").reset();
  $("tripEditId").value = String(j.id);
  $("tripModalTitle").textContent = "Edit Trip";
  if ($("tripSubmitBtn")) $("tripSubmitBtn").textContent = "Update Trip";
  $("tripTitle").value = j.title || j.label || "";
  $("tripStartName").value = j.start_name || "";
  $("tripEndName").value = j.end_name || "";
  $("tripStartTime").value = toLocalInputVal(j.start_time);
  $("tripEndTime").value = toLocalInputVal(j.end_time);
  $("tripDistKm").value = j.distance_km != null ? j.distance_km : "";
  $("tripDurMin").value = j.duration_min != null ? j.duration_min : "";
  $("tripCost").value = j.trip_cost != null && !j.trip_cost_estimated ? j.trip_cost : "";
  if (j.category_id != null && $("tripCategory")) $("tripCategory").value = String(j.category_id);
  $("tripNotes").value = j.notes || "";
  $("tripStartLat").value = j.start_lat != null ? j.start_lat : "";
  $("tripStartLon").value = j.start_lon != null ? j.start_lon : "";
  $("tripEndLat").value = j.end_lat != null ? j.end_lat : "";
  $("tripEndLon").value = j.end_lon != null ? j.end_lon : "";
  const hasCoords = [j.start_lat, j.start_lon, j.end_lat, j.end_lon].some((v) => v != null);
  const det = $("tripForm").querySelector(".trip-coord-details");
  if (det) det.open = hasCoords;
  editor = { trip:j, selection:state.selectedTrip, vehicle:state.vehicleId, initial:tripFields() };
  openTripEditor();
}

function renderTrips() {
  const f = state.data.fuelio, st = f.stats;
  const priv = isPrivacyMode();
  $("jHeroDist").textContent = fmtDist(st.all_trips_dist_km, 0);
  if ($("jHeroDistSub")) {
    const gap = Number(st.recovered_gap_km || 0);
    const sparseKm = Number(st.sparse_gap_km || 0);
    const hasGap = gap > 0 || sparseKm > 0 || st.missing_cost_count > 0;
    $("jHeroDistSub").classList.toggle("hidden", !hasGap);
    if (hasGap) {
      const parts = [`${fmtDist(st.live_timed_km ?? 0, 1)} timed`];
      if (sparseKm > 0) parts.push(`${fmtDist(sparseKm, 1)} sparse`);
      if (gap > 0) parts.push(`${fmtDist(gap, 1)} Poll Gap`);
      if (st.missing_cost_count) parts.push(st.missing_cost_count + " without cost");
      $("jHeroDistSub").textContent = parts.join(" · ");
    }
  }
  $("jHeroCount").textContent = st.all_trips_count;
  $("jHeroTime").textContent = fmtDur(st.all_trips_min);
  $("jHeroSpeed").textContent = fmtSpeed(st.all_trips_avg_speed);
  const tripCats = f.trip_categories || [];
  const tcSig = tripCats.map((c) => `${c.id}:${c.name}`).join("|");
  const tcSel = $("tripCategory");
  if (tcSel && tcSel.dataset.optSig !== tcSig) {
    const prevCat = tcSel.value;
    tcSel.innerHTML = tripCats.map((c) => `<option value="${c.id}">${esc(c.name)}</option>`).join("");
    tcSel.dataset.optSig = tcSig;
    if (prevCat && tripCats.some((c) => String(c.id) === prevCat)) tcSel.value = prevCat;
  }
  const prevCmpA = $("cmpTripA").value, prevCmpB = $("cmpTripB").value;
  const allTrips = f.trips || [];
  const cmpSig = JSON.stringify([state.vehicleId, priv, allTrips]);
  if (comparisonSignature !== cmpSig) {
    clearComparison();
    const tripOpts = allTrips.map((t) => `<option value="${esc(t.uid)}">${esc(String(t.start_time || "").slice(0, 10))} — ${esc(priv ? maskText(t.title) : t.title)} (${fmtDist(t.distance_km, 1)})</option>`).join("");
    $("cmpTripA").innerHTML = tripOpts;
    $("cmpTripB").innerHTML = tripOpts;
    comparisonSignature = cmpSig;
    if (prevCmpA && allTrips.some((t) => t.uid === prevCmpA)) $("cmpTripA").value = prevCmpA;
    if (prevCmpB && allTrips.some((t) => t.uid === prevCmpB)) $("cmpTripB").value = prevCmpB;
    else if (allTrips.length > 1) $("cmpTripB").selectedIndex = 1;
  }
  if (allTrips.length < 2 && $("compareResultGrid")) {
    $("compareResultGrid").innerHTML = '<div class="trip-empty-state trip-cmp-empty"><span class="text-xs text-muted">Need at least 2 trips to compare.</span></div>';
  }
  if ($("runCompareBtn")) $("runCompareBtn").disabled = allTrips.length < 2;

  const rawFilter = state.tripFilter || "all";
  const activeFilter = (!state.data?.feature_flags?.work_trips && (rawFilter === "work" || rawFilter === "private")) ? "all" : rawFilter;
  document.querySelectorAll("[data-trip-filter]").forEach((b) => b.classList.toggle("is-active", b.dataset.tripFilter === activeFilter));
  const q = ($("tripSearchInput").value || "").trim().toLowerCase();
  const trips = getFilteredTrips(allTrips);
  if (state.selectedTrip && !trips.some(t => t.id === state.selectedTrip.id && t.source === state.selectedTrip.source)) clearSelectedTrip();
  const isFiltered = Boolean(q || activeFilter !== "all" || tripPeriodFilter);
  if ($("tripMatchCount")) {
    const privNote = priv && q ? " · Privacy: place/note search paused" : "";
    $("tripMatchCount").textContent = (isFiltered ? `${trips.length} of ${allTrips.length}` : (allTrips.length ? `${allTrips.length} total` : "")) + privNote;
  }
  $("tripCsvFilteredBtn")?.classList.toggle("hidden", !trips.length || demoMode);
  const tBar = $("tripFilteredBar");
  if (tBar) {
    if (isFiltered) {
      const fDist = trips.reduce((s, x) => s + Number(x.distance_km || 0), 0);
      const fMin = trips.reduce((s, x) => s + Number(x.duration_min || 0), 0);
      const fCost = trips.reduce((s, x) => s + Number(x.trip_cost || 0), 0);
      const fAvgSpd = fMin >= 1 && fDist > 0 ? fDist / (fMin / 60) : null;
      const pTxt = tripPeriodFilter ? ` · Period: ${tripPeriodFilter}` : "";
      $("tripFilteredText").textContent = `Filtered: ${trips.length} drive${trips.length === 1 ? "" : "s"} · ${fmtDist(fDist, 1)} · ${fmtDur(fMin)}${fAvgSpd ? ` · avg ${fmtSpeed(fAvgSpd)}` : ""}${fCost > 0 ? ` · ${fmtINR(fCost)}` : ""}${pTxt}`;
      $("tripClearPeriodBtn")?.classList.toggle("hidden", !tripPeriodFilter);
      tBar.classList.remove("hidden");
    } else {
      tBar.classList.add("hidden");
    }
  }
  const grouped = {};
  trips.forEach((t) => { const d = String(t.start_time || "").slice(0, 10) || "Unknown"; (grouped[d] = grouped[d] || []).push(t); });

  const emptyMsg = allTrips.length === 0
    ? "No trips logged yet — add a manual trip or wait for your next drive."
    : "No matching trips found.";
  const isMinorGapTrip = (t) => t.status === "recovered" && Number(t.distance_km || 0) < 1.0;
  const collapseMinor = activeFilter !== "recovered";
  const renderTripCardHtml = (t) => {
    const selected = state.selectedTrip?.id === t.id && state.selectedTrip?.source === t.source;
    const isRec = t.status === "recovered";
    const isSparse = t.quality === "sparse";
    const isPhone = t.quality === "phone_fused" || t.quality === "phone_only";
    const isEst = t.quality === "estimated";
    const isGap = isRec || isSparse;
    const tone = isGap ? "recovered" : t.source === "bluelink" ? "bluelink" : "manual";
    const badgeCls = isGap ? "badge-warn" : isPhone ? "badge-accent" : t.source === "bluelink" ? "badge-ok" : "";
    const badgeTxt = isRec ? "Poll Gap" : isSparse ? "Sparse" : t.quality === "phone_only" ? "Phone Only" : isPhone ? "Phone GPS" : isEst ? "Est" : sourceName(t.source);
    const fromTxt = priv ? "Hidden" : (t.start_name || "Start");
    const toTxt = priv ? "Hidden" : (t.end_name || "End");
    const metaParts = isRec
      ? ["<span>Estimated from odometer delta while offline</span>"]
      : isSparse
        ? ["<span>Sparse poll interval</span>"]
        : [
            `<span>${t.duration_min != null ? fmtDur(t.duration_min) : "—"}</span>`,
            t.avg_speed_kmh ? `<span>avg ${fmtSpeed(t.avg_speed_kmh)}</span>` : "",
            t.max_speed_kmh
              ? (t.avg_speed_kmh && Number(t.max_speed_kmh) < Number(t.avg_speed_kmh)
                ? `<span title="5-min polling missed the peak speed (sampled ${esc(fmtSpeed(t.max_speed_kmh))})">peak missed</span>`
                : `<span>max ${fmtSpeed(t.max_speed_kmh)}</span>`)
              : "",
          ].filter(Boolean);
    const workFlagOn = Boolean(state.data?.feature_flags?.work_trips);
    const catName = workFlagOn ? getTripCategoryName(t) : "Private";
    const isMinorGap = isMinorGapTrip(t);
    const clusterDelta = t.cluster_delta_min != null
      ? (t.cluster_delta_min > 0 ? `+${t.cluster_delta_min}m` : t.cluster_delta_min < 0 ? `−${Math.abs(t.cluster_delta_min)}m` : "avg")
      : "";
    const clusterBadge = t.cluster_count >= 2
      ? `<span class="badge" title="Repeat run vs average duration">${t.cluster_count}×${clusterDelta ? ` · ${clusterDelta}` : ""}</span>`
      : "";
    const canQuickTag = workFlagOn && !isGap && !priv && !demoMode;
    const canLogGap = isGap && !priv && !demoMode;
    const padRight = canLogGap ? 'style="padding-right:96px"' : canQuickTag ? 'style="padding-right:64px"' : "";
    return `
        <div class="trip-card-shell">
        <button type="button" aria-pressed="${selected}" class="trip-card ${selected ? "is-selected" : ""} ${isMinorGap ? "is-minor-gap" : ""} text-xs" data-tid="${t.id}" data-tsrc="${esc(t.source)}" data-tone="${tone}">
          <div class="flex justify-between items-center gap-2">
            <div class="flex items-center gap-2 min-w-0">
              <span class="text-muted tabular-nums font-semibold">${esc(String(t.start_time || "").slice(11, 16))}</span>
              <span class="badge ${badgeCls}">${esc(isMinorGap ? "Minor gap" : badgeTxt)}</span>
              ${t.status === "active" ? '<span class="badge badge-ok">Live</span>' : ""}
              ${catName && catName !== "Private" ? `<span class="badge badge-accent">${esc(catName)}</span>` : ""}
              ${clusterBadge}
            </div>
            <span class="badge badge-accent tabular-nums shrink-0">${fmtDist(t.distance_km, 1)}</span>
          </div>
          <div class="font-semibold text-primary text-[13px] mt-1.5 flex justify-between items-center gap-2">
            <span class="truncate">${esc(priv ? maskText(t.title) : t.title)}</span>
            ${t.trip_cost != null ? `<span class="text-xs font-semibold text-secondary tabular-nums shrink-0">${fmtINR(t.trip_cost)}${t.trip_cost_estimated ? " est" : ""}</span>` : ""}
          </div>
          ${(t.start_name || t.end_name) ? `<div class="trip-route-track"><div class="trip-route-stop">${esc(fromTxt)}</div><div class="trip-route-stop is-end">${esc(toTxt)}</div></div>` : ""}
          <div class="trip-meta-row" ${padRight}>${metaParts.join("")}</div>
        </button>
        ${canQuickTag ? `<button type="button" class="trip-quick-cat ${catName === "Work" ? "is-work" : ""}" data-quick-cat-tid="${t.id}" data-quick-cat-src="${esc(t.source)}" data-quick-cat-cur="${esc(catName)}" title="Toggle Work / Private">${catName === "Work" ? "Work" : "Private"}</button>` : ""}
        ${canLogGap ? `<button type="button" class="trip-quick-cat trip-log-gap-btn" data-log-gap-tid="${t.id}" data-log-gap-src="${esc(t.source)}" aria-label="Log manual details for gap (+${fmtDist(t.distance_km, 1)})">Log Details</button>` : ""}
        </div>`;
  };
  $("tripsGroupedList").innerHTML = Object.keys(grouped).sort().reverse().map((day) => {
    const dRows = grouped[day];
    const dDist = dRows.reduce((sum, x) => sum + Number(x.distance_km || 0), 0);
    const items = [];
    for (let i = 0; i < dRows.length; ) {
      if (collapseMinor && isMinorGapTrip(dRows[i])) {
        const run = [];
        while (i < dRows.length && isMinorGapTrip(dRows[i])) { run.push(dRows[i]); i += 1; }
        const gDist = run.reduce((sum, x) => sum + Number(x.distance_km || 0), 0);
        const hasSel = run.some((x) => state.selectedTrip?.id === x.id && state.selectedTrip?.source === x.source);
        items.push(`<details class="trip-gap-group"${hasSel ? " open" : ""}><summary class="trip-gap-summary"><span class="tabular-nums">${run.length} minor gap${run.length === 1 ? "" : "s"} · ${fmtDist(gDist, 1)}</span><span class="trip-gap-hint">Show</span></summary><div class="space-y-2 mt-2">${run.map(renderTripCardHtml).join("")}</div></details>`);
      } else {
        items.push(renderTripCardHtml(dRows[i]));
        i += 1;
      }
    }
    return `
    <div class="space-y-2">
      <div class="trip-day-hdr">
        <div class="micro-label">${esc(day)}</div>
        <div class="trip-day-pill">${dRows.length} drive${dRows.length === 1 ? "" : "s"} · ${fmtDist(dDist, 1)}</div>
      </div>
      ${items.join("")}
    </div>`;
  }).join("") || `<div class="trip-empty-state"><span class="text-xs text-muted">${emptyMsg}</span></div>`;
  $("tripsGroupedList").querySelectorAll("[data-log-gap-tid]").forEach((btn) => btn.onclick = (ev) => {
    ev.stopPropagation();
    const tid = Number(btn.dataset.logGapTid);
    const tsrc = btn.dataset.logGapSrc;
    const gap = (state.data?.fuelio?.trips || []).find((x) => x.id === tid && x.source === tsrc);
    if (!gap) return;
    openAddTripModal({
      title: `Drive (+${fmtDist(gap.distance_km, 1)})`,
      start_time: gap.start_time,
      end_time: gap.end_time,
      distance_km: gap.distance_km,
      notes: `Logged from ${gap.quality === "sparse" ? "sparse poll" : "poll gap"} (${Number(gap.distance_km || 0).toFixed(2)} km odometer delta).`,
    });
  });
  $("tripsGroupedList").querySelectorAll("[data-tid]").forEach(el => el.onclick = () => {
    listScroll = $("tripsGroupedList").scrollTop;
    resultScroll = window.scrollY;
    loadTripDetail(Number(el.dataset.tid), el.dataset.tsrc, true);
  });
  $("tripsGroupedList").querySelectorAll("[data-quick-cat-tid]").forEach((btn) => btn.onclick = async (ev) => {
    ev.stopPropagation();
    const tid = Number(btn.dataset.quickCatTid);
    const tsrc = btn.dataset.quickCatSrc;
    const nextCat = btn.dataset.quickCatCur === "Work" ? "Private" : "Work";
    if (tsrc === "bluelink") {
      setBluelinkTripCat(tid, nextCat);
      if (state.selectedTrip?.id === tid && state.selectedTrip?.source === "bluelink") syncDetailCategoryButtons(nextCat);
      renderTrips();
      showToast(`Tagged as ${nextCat} (local).`, "success");
      return;
    }
    const cats = state.data?.fuelio?.trip_categories || [];
    const target = cats.find((c) => c.name.toLowerCase() === nextCat.toLowerCase());
    if (!target || btn.disabled) return;
    btn.disabled = true;
    try {
      const r = await fetch(`/api/journeys/${tid}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ source: tsrc, category_id: target.id }) });
      const res = await r.json().catch(() => ({}));
      if (r.ok && res.dashboard) { applyDashboard(res.dashboard); showToast(`Tagged as ${nextCat}.`, "success"); }
      else showToast(res.error || "Could not update tag.", "warning");
    } catch { showToast("Network error updating tag.", "danger"); }
    finally { btn.disabled = false; }
  });
  const hiddenBar = $("hiddenTripsBar");
  const hiddenRows = f.hidden_trips || [];
  if (hiddenBar) {
    hiddenBar.classList.toggle("hidden", !hiddenRows.length);
    if (hiddenRows.length) {
      hiddenBar.innerHTML = `<div class="flex items-center justify-between gap-2"><span>${hiddenRows.length} hidden trip${hiddenRows.length === 1 ? "" : "s"}</span></div>` +
        hiddenRows.map((h) => `<div class="flex items-center justify-between gap-2"><span class="truncate">${esc(String(h.start_time || "").slice(0, 16))} · ${esc(priv ? maskText(h.label || "Hidden drive") : (h.label || "Hidden drive"))} (${fmtDist(h.distance_km, 1)})</span><button type="button" class="btn btn-sm" data-unhide-tid="${h.id}">Restore</button></div>`).join("");
      hiddenBar.querySelectorAll("[data-unhide-tid]").forEach((btn) => btn.onclick = async () => {
        if (demoMode) return showToast("Exit Demo Mode to restore trips.", "info");
        if (btn.disabled) return;
        btn.disabled = true;
        try {
          const r = await fetch(`/api/journeys/${btn.dataset.unhideTid}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ source: "bluelink", hidden: false }) });
          const j = await r.json().catch(() => ({}));
          if (r.ok && j.dashboard) { applyDashboard(j.dashboard); showToast("Trip restored to Trip Log.", "success"); }
          else showToast(j.error || "Could not restore trip.", "warning");
        } catch { showToast("Network error while restoring trip.", "danger"); }
        finally { btn.disabled = false; }
      });
    } else {
      hiddenBar.innerHTML = "";
    }
  }

  const wkRows = f.trends?.weekly_trips || [];
  $("weeklyTripsBody").innerHTML = wkRows.length
    ? wkRows.map((w) => `<tr class="trip-drill-row" data-drill-period="${esc(w.week)}" title="Click to filter trips to ${esc(w.week)}"><td class="font-medium text-primary tabular-nums">${esc(w.week)}</td><td class="num">${w.trips}</td><td class="num font-semibold text-primary">${fmtDist(w.distance_km, 1)}</td><td class="num">${fmtDur(w.duration_min)}</td><td class="num">${fmtINR(w.cost)}</td></tr>`).join("")
    : '<tr><td colspan="5" class="py-6 text-center text-muted">No weekly trips yet.</td></tr>';
  const moRows = (f.trends?.monthly || []).slice().reverse();
  $("monthlyTripsBody").innerHTML = moRows.length
    ? moRows.map((m) => `<tr class="trip-drill-row" data-drill-period="${esc(m.month)}" title="Click to filter trips to ${esc(monthLabel(m.month))}"><td class="font-medium text-primary">${esc(monthLabel(m.month))}</td><td class="num">${m.trip_count}</td><td class="num font-semibold text-primary">${fmtDist(m.trip_dist_km, 1)}</td><td class="num">${fmtDur(m.trip_min)}</td><td class="num">${fmtINR(m.fuel_spend)}</td></tr>`).join("")
    : '<tr><td colspan="5" class="py-6 text-center text-muted">No monthly trip data yet.</td></tr>';
  document.querySelectorAll("[data-drill-period]").forEach((tr) => {
    tr.onclick = () => {
      tripPeriodFilter = tr.dataset.drillPeriod;
      switchTripSub("list");
      renderTrips();
      showToast(`Filtered trips to ${tripPeriodFilter}.`, "info");
    };
  });
  if (state.activeTripSub === "monthly") renderMonthlyTripsChart();
}

function renderMonthlyTripsChart() {
  const pal = getChartPalette();
  const mo = state.data?.fuelio?.trends?.monthly || [];
  if (!mo.length) {
    $("monthlyTripsEmpty")?.classList.remove("hidden");
    destroyChart("monthlyTrips");
    return;
  }
  $("monthlyTripsEmpty")?.classList.add("hidden");
  $("monthlyTripsChart")?.setAttribute("aria-label", `Monthly trip distance and fuel spend chart across ${mo.length} months`);
  renderBarChart("monthlyTrips", "monthlyTripsChart", mo.map((m) => monthLabel(m.month)), [
    { label: state.unit === "imperial" ? "mi" : "km", data: mo.map((m) => state.unit === "imperial" ? Number((m.trip_dist_km * 0.621371).toFixed(1)) : m.trip_dist_km), backgroundColor: pal.accent, borderRadius: 5, yAxisID: "y" },
    { label: "Fuel ₹", data: mo.map((m) => m.fuel_spend || 0), type: "line", borderColor: pal.ok, yAxisID: "y1" },
  ], false, true, { y: state.unit === "imperial" ? " mi" : " km", y1: "₹" });
}

function demoTrip(uid) {
  const trip = state.data.fuelio.trips.find(t => t.uid === uid);
  const points = ["start", "end"].filter(k => trip[k + "_lat"] != null && trip[k + "_lon"] != null)
    .map(k => ({ lat:trip[k + "_lat"], lon:trip[k + "_lon"] }));
  return {...trip, points, snapshots: [], route_kind: "endpoints"};
}

function syncSelectedTripCard() {
  document.querySelectorAll("#tripsGroupedList [data-tid]").forEach((el) => {
    const sel = state.selectedTrip?.id === Number(el.dataset.tid) && state.selectedTrip?.source === el.dataset.tsrc;
    el.classList.toggle("is-selected", sel);
    el.setAttribute("aria-pressed", String(sel));
  });
}

async function loadTripDetail(id, source = "bluelink", explicit = false) {
  tripDetailAbort?.abort();
  const controller = new AbortController();
  tripDetailAbort = controller;
  const selection = state.selectedTrip = { id, source };
  stopPlayback();
  currentRoutePoints = [];
  currentRouteMetaPts = [];
  currentTripDetail = null;
  $("journeyDetailEmpty").classList.add("hidden");
  $("journeyDetailPanel").classList.add("hidden");
  $("journeyDetailLoading").classList.remove("hidden");
  $("playbackBar").classList.add("hidden");
  $("journeyExportLinks").classList.add("hidden");
  $("tripRouteSourceBadge")?.classList.add("hidden");
  syncSelectedTripCard();
  let j;
  try {
    const res = demoMode ? {ok:true, json:()=>demoTrip(source + ':' + id)} : await fetch(`/api/journeys/${id}?source=${encodeURIComponent(source)}`, { signal: controller.signal });
    if (res.status === 401 && !demoMode) { window.location.href = "/login"; return; }
    if (!res.ok) {
      if (selection === state.selectedTrip) {
        $("journeyDetailLoading").classList.add("hidden");
        $("journeyDetailEmpty").classList.remove("hidden");
      }
      showToast(`Could not load trip details (HTTP ${res.status}).`, "warning");
      return;
    }
    j = await res.json();
  } catch (err) {
    if (err?.name === "AbortError") return;
    if (selection === state.selectedTrip) {
      $("journeyDetailLoading").classList.add("hidden");
      $("journeyDetailEmpty").classList.remove("hidden");
    }
    showToast("Network error while loading trip details.", "danger");
    return;
  } finally {
    if (tripDetailAbort === controller) tripDetailAbort = null;
  }
  if (selection !== state.selectedTrip) return;
  const priv = isPrivacyMode();
  currentTripDetail = { ...j, source };
  $("journeyDetailLoading").classList.add("hidden");
  $("journeyDetailEmpty").classList.add("hidden");
  $("journeyDetailPanel").classList.remove("hidden");
  renderIndiaTripExtras(currentTripDetail, state.data);
  if (explicit && matchMedia("(max-width: 1279px)").matches) {
    $("tripBackToListBtn")?.focus({ preventScroll: true });
    $("journeyDetailCard")?.scrollIntoView({ block: "start", behavior: "smooth" });
  }
  $("journeyExportLinks").classList.toggle("hidden", priv || demoMode);
  const cmpPrev = findPrevCompareTrip({ ...j, id, source });
  const cmpPrevBtn = $("tripCmpPrevBtn");
  if (cmpPrevBtn) {
    cmpPrevBtn.classList.toggle("hidden", priv || demoMode || !cmpPrev);
    if (cmpPrev) cmpPrevBtn.title = `Compare against ${String(cmpPrev.start_time || "").slice(0, 10)} — ${cmpPrev.title || "previous drive"}`;
  }
  $("editTripBtn").classList.toggle("hidden", source === "bluelink" || priv || demoMode);
  const gpxBtn = $("journeyExportGpx");
  const hasGps = source === "bluelink" && (j.points || []).length >= 2;
  gpxBtn.classList.toggle("hidden", source !== "bluelink");
  gpxBtn.classList.toggle("is-disabled", source === "bluelink" && !hasGps);
  gpxBtn.setAttribute("aria-disabled", String(source === "bluelink" && !hasGps));
  gpxBtn.title = hasGps ? "Download GPX track" : "No GPS breadcrumbs recorded for this drive";
  if (!priv && !demoMode) {
    gpxBtn.href = hasGps ? `/api/journeys/${id}/export.gpx` : "#";
    $("journeyExportJson").href = `/api/journeys/${id}/export.json?source=${encodeURIComponent(source)}`;
  }
  $("deleteTripBtn").classList.toggle("hidden", source === "bluelink" || priv || demoMode);
  $("journeyLabelInput").value = priv ? "" : (j.label || j.title || "");
  $("journeyNotesInput").value = priv ? "" : (j.notes || "");
  $("journeyNotesInput").placeholder = priv ? "Hidden in privacy mode" : "Trip notes…";
  $("saveJourneyMetaBtn").disabled = priv || demoMode;
  $("journeyNotesInput").readOnly = $("journeyLabelInput").readOnly = priv || demoMode;
  $("hideTripBtn")?.classList.toggle("hidden", source !== "bluelink" || priv || demoMode);
  syncDetailCategoryButtons(getTripCategoryName({ ...j, id, source }));
  const estRate = state.data?.fuelio?.stats?.est_cost_per_km;
  const avgKml = Number(state.data?.fuelio?.stats?.weighted_avg_kml || 0);
  const distKm = Number(j.distance_km || 0);
  const hasCost = j.trip_cost != null;
  const tripCostVal = hasCost ? j.trip_cost : (j.distance_km != null && estRate ? j.distance_km * estRate : null);
  const cpkVal = (tripCostVal != null && distKm > 0) ? (Number(tripCostVal) / distKm) : null;
  const rawFuelL = Number(j.fuel_used_l_est || 0);
  const impliedKml = rawFuelL > 0 && distKm > 0 ? distKm / rawFuelL : null;
  const useRawFuel = j.status !== "active" && distKm >= 30 && impliedKml != null && impliedKml >= 4 && impliedKml <= 30;
  const refKml = Number(j.trip_avg_kml) > 0 ? Number(j.trip_avg_kml) : avgKml;
  const estLiters = useRawFuel ? rawFuelL : (refKml > 0 && distKm > 0 ? distKm / refKml : null);
  const co2Kg = estLiters != null ? estLiters * 2.31 : null;
  const isEst = j.trip_cost_estimated === true || (!hasCost && tripCostVal != null);
  const tripCostSub = [isEst ? "est" : "", cpkVal != null ? fmtCostPerDist(cpkVal) : ""].filter(Boolean).join(" · ");
  const isRec = j.status === "recovered";
  const isSparse = j.quality === "sparse";
  const isGap = isRec || isSparse;
  const distSub = isRec ? "Poll gap" : isSparse ? "sparse poll" : j.quality === "phone_only" ? "phone GPS only" : j.quality === "phone_fused" ? "phone GPS + odo" : j.quality === "estimated" ? `${source} · est` : sourceName(source);
  const tripMetric = (label, value, sub = "") => `
    <div class="trip-metric-tile">
      <div class="micro-label">${esc(label)}</div>
      <div class="trip-metric-val">${esc(value)}</div>
      ${sub ? `<div class="text-[10.5px] text-muted mt-0.5 tabular-nums">${esc(sub)}</div>` : ""}
    </div>`;
  const listTrip = (state.data?.fuelio?.trips || []).find((x) => x.id === id && x.source === source) || {};
  $("journeyMetricsGrid").innerHTML = [
    tripMetric("Distance", fmtDist(j.distance_km, 2), distSub),
    tripMetric("Duration", isGap ? "Gap span" : (j.duration_min != null ? fmtDur(j.duration_min) : "—")),
    tripMetric("Avg / Max", isGap ? "—" : fmtSpeed(j.avg_speed_kmh), isGap ? "" : fmtMaxSpeedLabel(j.avg_speed_kmh, j.max_speed_kmh)),
    tripMetric("Cost", tripCostVal != null ? fmtINR(tripCostVal) : "—", tripCostSub),
    tripMetric("MID / Fuel", j.trip_avg_kml ? fmtEcon(j.trip_avg_kml) : "—", estLiters != null ? `~${fmtVol(estLiters, 2)}${useRawFuel ? "" : " est"} · ${co2Kg.toFixed(1)} kg CO₂` : ""),
    tripMetric(source === "bluelink" ? "GPS fixes" : "Endpoints", `${(j.points || []).length}`, j.route_source === "phone" ? "phone track" : ""),
    ...(listTrip.cluster_count >= 2 ? [tripMetric("Repeat Run", `${listTrip.cluster_count}× · ${listTrip.cluster_avg_min != null ? fmtDur(listTrip.cluster_avg_min) : "—"}`, [listTrip.cluster_delta_min != null ? (listTrip.cluster_delta_min > 0 ? `+${listTrip.cluster_delta_min}m slower` : listTrip.cluster_delta_min < 0 ? `${listTrip.cluster_delta_min}m faster` : "right on avg") : "", listTrip.cluster_avg_kml ? `avg ${fmtEcon(listTrip.cluster_avg_kml)}` : ""].filter(Boolean).join(" · "))] : []),
  ].join("");
  currentTripSnaps = j.snapshots || [];
  $("journeySnapshotsWrap").classList.toggle("hidden", priv || !currentTripSnaps.length);
  $("journeySnapshotsMini").innerHTML = priv ? "" : currentTripSnaps.map((s) => `<div class="trip-snap-row"><span>${esc(String(s.vehicle_time || "").slice(11))}</span><span>${fmtDist(s.odometer_km, 1)}</span><span>${s.fuel_pct_smoothed ?? s.fuel_pct ?? "—"}%</span><span>${fmtSpeed(s.wheel_speed_kmh ?? 0)}</span></div>`).join("");
  $("routeEvidence").textContent = "";
  if (demoMode || priv) {
    $("routeEvidence").textContent = priv ? "Location hidden" : "Demo trip - map unavailable";
    return;
  }
  const points = j.points?.length ? j.points : (j.endpoints || []);
  const recorded = j.route_kind === "recorded" && (j.points || []).length >= 2;
  const srcTag = j.route_source === "phone" ? "Phone" : "Vehicle";
  const singleFix = !recorded && (j.points || []).length === 1;
  $("routeEvidence").textContent = recorded ? `Recorded GPS (${srcTag})` : singleFix ? `Single fix (${srcTag})` : points.length ? "Endpoints only" : "No GPS track";
  const renderedPoints = await renderJourneyPlaybackMap(id, source, points, (pts, est, metaPts, fallback) => {
    if (selection !== state.selectedTrip || isPrivacyMode()) return;
    currentRouteMetaPts = metaPts || [];
    const pb = $("playbackBar");
    if (pts.length) $("routeEvidence").textContent = (est ? (recorded ? `Estimated road - replay uses recorded ${srcTag.toLowerCase()} fixes` : "Estimated road route") :
      recorded ? `Recorded GPS (${srcTag})` : singleFix ? `Single fix (${srcTag})` : "Endpoints only") + (fallback ? " - Road estimate unavailable" : "");
    pb.classList.toggle("hidden", pts.length < 2 || !recorded);
    $("playSpeedLegend")?.classList.toggle("hidden", !(recorded && !est && metaPts?.some((p) => Number.isFinite(Number(p.gps_speed_kmh)))));
    $("playSlider").max = Math.max(0, pts.length - 1);
    $("playSlider").value = 0;
    $("playStatusLabel").textContent = recorded ? pts.length + (srcTag === "Phone" ? " Phone GPS fixes" : " GPS fixes") : "";
    const badge = $("tripRouteSourceBadge");
    if (badge) {
      badge.textContent = est ? "Estimated road" : recorded ? (srcTag === "Phone" ? "Phone GPS" : "GPS") : singleFix ? "Single fix" : "Endpoints";
      badge.className = `badge ${est ? "badge-warn" : (recorded && srcTag === "Phone") ? "badge-accent" : pts.length >= 2 ? "badge-ok" : ""}`;
      badge.classList.toggle("hidden", pts.length < 1);
    }
  }, recorded);
  if (selection === state.selectedTrip && !isPrivacyMode()) {
    currentRoutePoints = renderedPoints;
    renderSpeedSparkline(0);
  }
}

const TYRE_EVENT_LABELS = {
  inspection: "PSI Check",
  air_check: "Air Top-Up",
  rotation: "Rotation",
  alignment: "Alignment & Balance",
  balancing: "Wheel Balancing",
  puncture: "Puncture Repair",
  replacement: "Replacement",
};

function resetDocForm() {
  if (!$("docForm")) return;
  if ($("docEditId")) $("docEditId").value = "";
  if ($("docFormTitle")) $("docFormTitle").textContent = "Add Document";
  if ($("docSubmitBtn")) $("docSubmitBtn").textContent = "+ Save to Glovebox";
  $("docCancelBtn")?.classList.add("hidden");
  $("docFileWrap")?.classList.remove("hidden");
  if ($("docExpiry")) $("docExpiry").min = "";
  $("docForm").reset();
}

function renderVault() {
  const priv = isPrivacyMode();
  const allDocs = state.data.documents || [];
  const expCnt = allDocs.filter((d) => d.status === "expired").length;
  const soonCnt = allDocs.filter((d) => d.status === "expiring_soon").length;
  const sumBadge = $("docSummaryBadge");
  if (sumBadge) {
    if (expCnt || soonCnt) {
      const parts = [];
      if (expCnt) parts.push(`${expCnt} expired`);
      if (soonCnt) parts.push(`${soonCnt} expiring soon`);
      sumBadge.textContent = parts.join(" · ");
      sumBadge.className = `badge tabular-nums ${expCnt ? "badge-danger" : "badge-warn"}`;
    } else {
      sumBadge.className = "hidden badge tabular-nums";
    }
  }
  document.querySelectorAll("[data-doc-filter]").forEach((b) => {
    const act = b.dataset.docFilter === docStatusFilter;
    b.classList.toggle("is-active", act);
    b.setAttribute("aria-pressed", String(act));
  });
  const docQ = ($("docSearchInput")?.value || "").trim().toLowerCase();
  const docs = allDocs.filter((d) => {
    if (docStatusFilter !== "all" && (d.status || "valid") !== docStatusFilter) return false;
    if (!docQ) return true;
    const hay = `${priv ? "" : `${d.title || ""} ${d.doc_number || ""} ${d.notes || ""}`} ${d.doc_type || ""}`.toLowerCase();
    return hay.includes(docQ);
  });
  $("documentsGrid").innerHTML = docs.length ? docs.map((d) => {
    const expiryTxt = d.expiry_date
      ? (d.days_until_expiry != null && d.days_until_expiry < 0
          ? `Expired ${Math.abs(d.days_until_expiry)}d ago (${esc(d.expiry_date)})`
          : d.days_until_expiry === 0
            ? `Expires today (${esc(d.expiry_date)})`
            : `Expires ${esc(d.expiry_date)}${d.days_until_expiry != null ? ` (in ${d.days_until_expiry}d)` : ""}`)
      : "";
    const metaDates = [d.issue_date ? `Issued ${esc(d.issue_date)}` : "", expiryTxt].filter(Boolean).join(" · ");
    const titleTxt = priv ? maskText(d.title || "") : (d.title || "");
    const noteTxt = !priv && d.notes ? String(d.notes).trim() : "";
    const needsRenew = d.status === "expired" || d.status === "expiring_soon";
    return `
    <div class="vault-doc-card" data-status="${esc(d.status || "valid")}">
      <div class="flex justify-between items-start gap-2">
        <div class="min-w-0">
          <div class="font-semibold text-primary truncate">${esc(titleTxt)}</div>
          <span class="badge mt-1 ${d.status === "expired" ? "badge-danger" : d.status === "expiring_soon" ? "badge-warn" : "badge-ok"}">${esc(d.doc_type)} · ${esc(String(d.status || "valid").replace("_", " "))}</span>
        </div>
        <div class="flex items-center gap-1 shrink-0">
          ${needsRenew ? `<button type="button" data-renew-doc="${d.id}" class="btn btn-sm btn-ghost" aria-label="Renew ${esc(titleTxt)}">Renew</button>` : ""}
          <button type="button" data-edit-doc="${d.id}" class="btn btn-sm btn-ghost" aria-label="Edit ${esc(titleTxt)}">Edit</button>
          <button type="button" data-del-doc="${d.id}" class="btn btn-sm btn-ghost btn-ghost-danger" aria-label="Delete ${esc(titleTxt)}">Delete</button>
        </div>
      </div>
      ${d.doc_number ? `<div class="text-[11px] text-secondary tabular-nums">No: ${esc(priv ? "••••••" : d.doc_number)}</div>` : ""}
      ${metaDates ? `<div class="text-[11px] text-muted tabular-nums">${metaDates}</div>` : ""}
      ${noteTxt ? `<div class="text-[11px] text-muted leading-snug">${esc(noteTxt)}</div>` : ""}
      ${d.filename ? (priv ? '<div class="text-[11px] text-muted">Attachment hidden (Privacy Mode)</div>' : `<div class="flex flex-wrap items-center gap-2 pt-0.5"><a href="/api/documents/file/${esc(d.filename)}" target="_blank" rel="noopener noreferrer" aria-label="Open attachment for ${esc(titleTxt)}" class="inline-flex items-center gap-1 text-[11.5px] font-semibold text-accent">Open attachment →</a>${cachedDocUrls.has(`/api/documents/file/${d.filename}`) ? '<span class="badge badge-ok">Offline ready</span>' : ""}</div>`) : ""}
    </div>`;
  }).join("") : `<div class="trip-empty-state vault-empty-span"><span class="text-xs text-muted">${allDocs.length ? "No documents match your filter." : "No documents stored yet — add RC, Insurance, PUC, Warranty, or Service Bills."}</span></div>`;
  const openDocEdit = (id, focusExpiry = false) => {
    if (isPrivacyMode()) return showToast("Exit Privacy Mode to edit documents.", "info");
    const d = allDocs.find((x) => String(x.id) === String(id));
    if (!d) return;
    if ($("docEditId")) $("docEditId").value = d.id;
    if ($("docFormTitle")) $("docFormTitle").textContent = focusExpiry ? `Renew Document #${d.id}` : `Edit Document #${d.id}`;
    if ($("docSubmitBtn")) $("docSubmitBtn").textContent = "Update Document";
    $("docTitle").value = d.title || "";
    $("docType").value = d.doc_type || "Other";
    $("docNumber").value = d.doc_number || "";
    $("docIssue").value = d.issue_date || "";
    $("docExpiry").value = d.expiry_date || "";
    if ($("docExpiry")) $("docExpiry").min = d.issue_date || "";
    $("docNotes").value = d.notes || "";
    $("docFileWrap")?.classList.add("hidden");
    $("docCancelBtn")?.classList.remove("hidden");
    (focusExpiry ? $("docExpiry") : $("docTitle"))?.focus();
  };
  $("documentsGrid").querySelectorAll("[data-edit-doc]").forEach((b) => b.onclick = () => openDocEdit(b.dataset.editDoc, false));
  $("documentsGrid").querySelectorAll("[data-renew-doc]").forEach((b) => b.onclick = () => openDocEdit(b.dataset.renewDoc, true));
  $("documentsGrid").querySelectorAll("[data-del-doc]").forEach((b) => b.onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to delete documents.", "info");
    if (!await confirmDialog({ title: "Delete document?", body: "This document will be moved to Trash.", confirmText: "Move to Trash", destructive: true })) return;
    if (b.disabled) return;
    b.disabled = true;
    const docObj = allDocs.find((x) => String(x.id) === String(b.dataset.delDoc));
    try {
      const r = await fetch(`/api/documents/${b.dataset.delDoc}`, { method: "DELETE" });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) {
        if (docObj?.filename) {
          forgetPack();
        }
        if ($("docEditId")?.value === String(b.dataset.delDoc)) resetDocForm();
        applyDashboard(j.dashboard);
        undoDeleteToast("Document moved to Trash.", "documents", b.dataset.delDoc);
      } else {
        showToast(j.error || `Delete failed (HTTP ${r.status}).`, "warning");
      }
    } catch {
      showToast("Network error while deleting document.", "danger");
    } finally {
      b.disabled = false;
    }
  });

  const tyres = state.data.tyre_logs || [];
  const latestVal = (key) => {
    for (const row of tyres) {
      if (row?.[key] != null) return row[key];
    }
    return null;
  };
  $("tyreDiagram").innerHTML = [
    ["Front Left (Pass)", latestVal("fl_psi"), latestVal("fl_tread_mm"), 33],
    ["Front Right (Drv)", latestVal("fr_psi"), latestVal("fr_tread_mm"), 33],
    ["Rear Left", latestVal("rl_psi"), latestVal("rl_tread_mm"), 32],
    ["Rear Right", latestVal("rr_psi"), latestVal("rr_tread_mm"), 32],
  ].map(([l, psi, mm, target]) => {
    const delta = psi != null ? Number((Number(psi) - target).toFixed(1)) : null;
    const lowPsi = psi != null && (psi < target - 3 || psi > target + 5);
    const critTread = mm != null && mm < 2.0;
    const watchTread = mm != null && mm >= 2.0 && mm < 3.0;
    const tState = (lowPsi || critTread) ? "warn" : (psi == null && mm == null) ? "none" : "ok";
    const treadCls = critTread ? "font-semibold tyre-val-danger" : watchTread ? "font-medium tyre-val-warn" : "";
    const deltaTxt = delta == null ? "" : delta === 0 ? ` (spec ${target})` : ` (${delta > 0 ? "+" : ""}${delta} vs ${target})`;
    const treadTxt = mm != null ? `Tread ${esc(mm)} mm${critTread ? " (Replace)" : watchTread ? " (Low)" : ""}` : "—";
    return `
    <div class="tyre-wheel-card" data-state="${tState}">
      <div class="micro-label">${esc(l)}</div>
      <div class="tyre-wheel-val ${lowPsi ? "is-danger" : ""}">${psi != null ? `${esc(psi)} PSI` : "No log"}</div>
      <div class="text-[10.5px] text-muted mt-0.5 tabular-nums">${esc(deltaTxt.trim() || `Target ${target} PSI`)}</div>
      <div class="text-[10.5px] text-muted mt-0.5 tabular-nums ${treadCls}">${treadTxt}</div>
    </div>`;
  }).join("");
  const latestSpare = latestVal("spare_psi");
  const spareRow = $("tyreSpareRow");
  if (spareRow) {
    spareRow.classList.toggle("hidden", latestSpare == null);
    if (latestSpare != null) {
      spareRow.innerHTML = `<span class="badge ${latestSpare < 30 || latestSpare > 42 ? "badge-warn" : ""}">Spare tyre: ${esc(latestSpare)} PSI</span>`;
    }
  }
  $("tyreHistoryList").innerHTML = tyres.map((t) => {
    const spare = t.spare_psi != null ? ` · Spare ${t.spare_psi} PSI` : "";
    const psiSum = [t.fl_psi, t.fr_psi, t.rl_psi, t.rr_psi].some((v) => v != null)
      ? ` · ${t.fl_psi ?? "—"}/${t.fr_psi ?? "—"}/${t.rl_psi ?? "—"}/${t.rr_psi ?? "—"} PSI`
      : "";
    const treadSum = [t.fl_tread_mm, t.fr_tread_mm, t.rl_tread_mm, t.rr_tread_mm].some((v) => v != null)
      ? ` · Tread ${t.fl_tread_mm ?? "—"}/${t.fr_tread_mm ?? "—"}/${t.rl_tread_mm ?? "—"}/${t.rr_tread_mm ?? "—"} mm`
      : "";
    const evLabel = TYRE_EVENT_LABELS[t.event_type] || t.event_type;
    const noteTxt = !priv && t.notes ? String(t.notes).trim() : "";
    const dateShort = String(t.event_time || "").slice(0, 10);
    return `
    <div class="tyre-history-row">
      <div class="min-w-0 truncate"><strong class="text-primary font-medium">${esc(evLabel)}</strong> <span class="text-muted tabular-nums">· ${esc(dateShort)}${t.odometer_km != null ? ` · ${fmtDist(t.odometer_km, 0)}` : ""}${esc(psiSum)}${esc(spare)}${esc(treadSum)}</span>${noteTxt ? `<div class="text-[10.5px] text-muted truncate">${esc(noteTxt)}</div>` : ""}</div>
      <div class="flex items-center gap-1 shrink-0">
        <button type="button" data-edit-tyre="${t.id}" class="btn btn-sm btn-ghost" aria-label="Edit ${esc(evLabel)} on ${esc(dateShort)}">Edit</button>
        <button type="button" data-del-tyre="${t.id}" class="btn btn-sm btn-ghost btn-ghost-danger" aria-label="Delete ${esc(evLabel)} on ${esc(dateShort)}">Delete</button>
      </div>
    </div>`;
  }).join("") || '<div class="text-muted py-2">No tyre inspections logged yet.</div>';
  $("tyreHistoryList").querySelectorAll("[data-edit-tyre]").forEach((b) => b.onclick = () => {
    if (isPrivacyMode()) return showToast("Exit Privacy Mode to edit tyre logs.", "info");
    const t = tyres.find((x) => String(x.id) === String(b.dataset.editTyre));
    if (!t) return;
    if ($("tyreEditId")) $("tyreEditId").value = t.id;
    if ($("tyreFormTitle")) $("tyreFormTitle").textContent = `Edit Tyre Log #${t.id}`;
    if ($("tyreSubmitBtn")) $("tyreSubmitBtn").textContent = "Update Tyre Log";
    $("tyreCancelBtn")?.classList.remove("hidden");
    $("tyreEventType").value = t.event_type || "inspection";
    $("tyreOdo").value = t.odometer_km ?? "";
    $("tyreFL").value = t.fl_psi ?? ""; $("tyreFR").value = t.fr_psi ?? ""; $("tyreRL").value = t.rl_psi ?? ""; $("tyreRR").value = t.rr_psi ?? "";
    $("tyreSpare").value = t.spare_psi ?? "";
    $("treadFL").value = t.fl_tread_mm ?? ""; $("treadFR").value = t.fr_tread_mm ?? ""; $("treadRL").value = t.rl_tread_mm ?? ""; $("treadRR").value = t.rr_tread_mm ?? "";
    if ($("tyreTime")) $("tyreTime").value = toLocalInputVal(t.event_time);
    $("tyreNotes").value = t.notes || "";
    const det = $("tyreForm")?.querySelector("details");
    if (det && (t.spare_psi != null || t.fl_tread_mm != null || t.fr_tread_mm != null || t.rl_tread_mm != null || t.rr_tread_mm != null || t.notes)) det.open = true;
    $("tyreFL")?.focus();
  });
  $("tyreHistoryList").querySelectorAll("[data-del-tyre]").forEach((b) => b.onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to delete tyre logs.", "info");
    if (!await confirmDialog({ title: "Delete tyre log?", body: "This inspection entry will be moved to Trash.", confirmText: "Move to Trash", destructive: true })) return;
    if (b.disabled) return;
    b.disabled = true;
    try {
      const r = await fetch(`/api/tyres/${b.dataset.delTyre}`, { method: "DELETE" });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) {
        if ($("tyreEditId")?.value === String(b.dataset.delTyre)) resetTyreForm();
        applyDashboard(j.dashboard);
        undoDeleteToast("Tyre log moved to Trash.", "tyre_logs", b.dataset.delTyre);
      }
      else showToast(j.error || `Delete failed (HTTP ${r.status}).`, "warning");
    } catch {
      showToast("Network error while deleting tyre log.", "danger");
    } finally {
      b.disabled = false;
    }
  });
}

function resetReminderForm() {
  if (!$("reminderForm")) return;
  if ($("remEditId")) $("remEditId").value = "";
  if ($("remFormTitle")) $("remFormTitle").textContent = "Add Reminder";
  if ($("remSubmitBtn")) $("remSubmitBtn").textContent = "+ Create Reminder";
  $("remCancelBtn")?.classList.add("hidden");
  $("reminderForm").reset();
}

function renderHealth() {
  const priv = isPrivacyMode();
  const isBluelink = state.data?.smart?.is_bluelink_vehicle !== false;
  const latest = isBluelink ? state.data.latest : null;
  const healthTile = (label, value, st = "ok", sub = "") => `
    <div class="health-tile" data-state="${st}">
      <div class="micro-label">${esc(label)}</div>
      <div class="health-tile-val">${esc(value)}</div>
      ${sub ? `<div class="text-[10.5px] text-muted mt-0.5 tabular-nums">${esc(sub)}</div>` : ""}
    </div>`;
  const flagTile = (label, flag, badText, okText) => (
    flag == null
      ? healthTile(label, "Unknown", "unknown", "No data")
      : healthTile(label, flag ? badText : okText, flag ? "danger" : "ok")
  );
  if (latest) {
    const doors = latest.doors || {}, wins = latest.windows || {};
    const names = [["front_left", "Front Left (Passenger)"], ["front_right", "Front Right (Driver)"], ["rear_left", "Rear Left"], ["rear_right", "Rear Right"]];
    $("doorsWindowsGrid").innerHTML = [
      ...names.map(([k, l]) => {
        const d = doors[k] || {}, w = wins[k] || {};
        const winTxt = w.level != null && w.level > 0 ? `${w.level}%` : (w.open ? "Open" : "Shut");
        const doorState = (d.open || w.open) ? "danger" : d.locked === false ? "warn" : d.open == null ? "unknown" : "ok";
        return healthTile(l, `${d.open == null ? "Unknown" : d.open ? "OPEN" : "Closed"} · ${d.locked == null ? "—" : d.locked ? "Locked" : "Unlocked"}`, doorState, `Win: ${winTxt}`);
      }),
      flagTile("Trunk", latest.trunk_open, "OPEN", "Closed"),
      flagTile("Hood", latest.hood_open, "OPEN", "Closed"),
      flagTile("Sunroof", latest.sunroof_open, "OPEN", "Closed"),
      latest.all_locked == null
        ? healthTile("All Locks", "Unknown", "unknown", "No data")
        : healthTile("All Locks", latest.all_locked ? "Locked" : "UNLOCKED", latest.all_locked ? "ok" : "danger", latest.doors_ok === false ? "Door open" : "All doors"),
    ].join("");
    const t = latest.tires || {}, obd = state.data.obd;
    const sysTiles = [
      flagTile("FL Tire", t.front_left?.low, "LOW", "OK"), flagTile("FR Tire", t.front_right?.low, "LOW", "OK"),
      flagTile("RL Tire", t.rear_left?.low, "LOW", "OK"), flagTile("RR Tire", t.rear_right?.low, "LOW", "OK"),
      flagTile("Oil", latest.oil_level_warning, "LOW", "OK"), flagTile("Brake Fluid", latest.brake_fluid_warning, "LOW", "OK"),
      flagTile("Washer", latest.washer_fluid_low, "LOW", "OK"), flagTile("Key FOB", latest.fob_low_battery, "LOW", "OK"),
    ];
    if (obd?.count) sysTiles.push(healthTile("OBD-II", `${obd.count} pts`, "ok", obd.latest?.voltage_v != null ? `${obd.latest.voltage_v}V` : "Live"));
    $("systemsHealthGrid").innerHTML = sysTiles.join("");
    const climEl = $("climateDefrostGrid");
    if (climEl) {
      const acTxt = latest.ac_on == null ? "Unknown" : latest.ac_on ? "On" : "Off";
      const tempSub = latest.hvac_temp_c != null ? `Set ${Number(latest.hvac_temp_c).toFixed(1)}°C` : "No set temp";
      const fanTxt = latest.hvac_blower == null ? "Unknown" : latest.hvac_blower > 0 ? `Level ${latest.hvac_blower}` : "Off";
      const carOff = latest.ignition1 !== 1 && latest.driving_ready !== true && !(latest.hvac_blower > 0);
      const purifierTxt = latest.air_cleaning == null ? "Unknown" : (carOff && latest.air_cleaning ? "Off (parked)" : latest.air_cleaning ? "Active" : "Standby");
      const purifierSub = (!carOff && latest.fine_dust_pm != null) ? `PM ${latest.fine_dust_pm}` : (latest.fine_dust_pm != null && latest.fine_dust_pm > 0 ? `Last PM ${latest.fine_dust_pm}` : "");
      climEl.innerHTML = [
        healthTile("A/C", acTxt, latest.ac_on == null ? "unknown" : "ok", tempSub),
        healthTile("Fan", fanTxt, latest.hvac_blower == null ? "unknown" : "ok", latest.hvac_blower != null && latest.hvac_blower > 0 ? "Running" : ""),
        healthTile("Front Defogger", latest.front_defrost == null ? "Unknown" : latest.front_defrost ? "ON" : "Off", latest.front_defrost == null ? "unknown" : latest.front_defrost ? "warn" : "ok"),
        healthTile("Rear Heating", latest.rear_defrost == null ? "Unknown" : latest.rear_defrost ? "ON" : "Off", latest.rear_defrost == null ? "unknown" : latest.rear_defrost ? "warn" : "ok"),
        healthTile("Air Purifier", purifierTxt, latest.air_cleaning == null ? "unknown" : "ok", purifierSub),
      ].join("");
    }
    const lampsEl = $("exteriorLampsGrid");
    if (lampsEl) {
      const lw = latest.lamp_warnings || {};
      lampsEl.innerHTML = [
        flagTile("Headlamp", lw.headlamp_system, "FAULT", "OK"),
        flagTile("FL Low", lw.fl_low, "WARN", "OK"),
        flagTile("FR Low", lw.fr_low, "WARN", "OK"),
        flagTile("RL Stop", lw.rl_stop, "WARN", "OK"),
        flagTile("RR Stop", lw.rr_stop, "WARN", "OK"),
        flagTile("Tail Alert", lw.tail_alert, "ALERT", "OK"),
        flagTile("Hazard", lw.hazard_alert, "ON", "Off"),
        flagTile("Discharge", lw.discharge_alert, "ALERT", "OK"),
      ].join("");
    }
  } else {
    const emptyMsg = isBluelink ? "Waiting for vehicle telemetry…" : "Primary Bluelink vehicle only.";
    $("doorsWindowsGrid").innerHTML = `<div class="text-muted col-span-2 py-4 text-center">${emptyMsg}</div>`;
    $("systemsHealthGrid").innerHTML = `<div class="text-muted col-span-2 sm:col-span-3 py-4 text-center">${emptyMsg}</div>`;
    if ($("climateDefrostGrid")) $("climateDefrostGrid").innerHTML = `<div class="text-muted col-span-2 sm:col-span-3 py-4 text-center">${emptyMsg}</div>`;
    if ($("exteriorLampsGrid")) $("exteriorLampsGrid").innerHTML = `<div class="text-muted col-span-2 sm:col-span-4 py-4 text-center">${emptyMsg}</div>`;
  }
  const allRems = state.data.fuelio.reminders || [];
  const remFilter = state.remFilter || "all";
  const remCounts = {
    all: allRems.length,
    overdue: allRems.filter((r) => (r.status || "ok") === "overdue").length,
    due_soon: allRems.filter((r) => (r.status || "ok") === "due_soon").length,
    done: allRems.filter((r) => (r.status || "ok") === "done").length,
  };
  const remLabels = { all: "All", overdue: "Overdue", due_soon: "Due soon", done: "Done" };
  document.querySelectorAll("[data-rem-filter]").forEach((b) => {
    const k = b.dataset.remFilter;
    const act = k === remFilter;
    b.classList.toggle("is-active", act);
    b.setAttribute("aria-pressed", String(act));
    b.textContent = `${remLabels[k] || k} (${remCounts[k] ?? 0})`;
  });
  const rems = remFilter === "all" ? allRems : allRems.filter((r) => (r.status || "ok") === remFilter);
  if ($("remMatchCount")) {
    $("remMatchCount").textContent = remFilter === "all" ? (allRems.length ? `${allRems.length} total` : "") : `${rems.length} of ${allRems.length}`;
  }
  $("unifiedRemindersGrid").innerHTML = rems.length ? rems.map((r) => {
    const dueParts = [];
    if (r.remaining_km != null) dueParts.push(r.remaining_km <= 0 ? `Overdue ${fmtDist(Math.abs(r.remaining_km), 0)}` : `Due in ${fmtDist(r.remaining_km, 0)}`);
    else if (r.due_odo_km != null) dueParts.push(`At ${fmtDist(r.due_odo_km, 0)}`);
    if (r.remaining_days != null) dueParts.push(r.remaining_days < 0 ? `Overdue ${Math.abs(r.remaining_days)}d` : (r.remaining_days === 0 ? "Due today" : `in ${r.remaining_days}d`));
    else if (r.due_date) dueParts.push(`Due ${esc(r.due_date)}`);
    const rTitle = priv ? maskText(r.title || "") : (r.title || "");
    const noteTxt = !priv && r.notes ? String(r.notes).trim() : "";
    const actions = r.source === "custom"
      ? `<div class="flex items-center gap-1 shrink-0">
          <button type="button" data-toggle-rem="${r.id}" data-done="${r.completed ? "1" : "0"}" class="btn btn-sm btn-ghost" aria-label="${r.completed ? "Reopen" : "Mark done"} ${esc(rTitle)}">${r.completed ? "Reopen" : "Done"}</button>
          <button type="button" data-edit-rem="${r.id}" class="btn btn-sm btn-ghost" aria-label="Edit ${esc(rTitle)}">Edit</button>
          <button type="button" data-del-rem="${r.id}" class="btn btn-sm btn-ghost btn-ghost-danger" aria-label="Delete ${esc(rTitle)}">Delete</button>
        </div>`
      : r.source === "bluelink"
        ? `<button type="button" data-maint-reset="${esc(r.title)}" class="btn btn-sm shrink-0" aria-label="Set ${esc(rTitle)} serviced">Set Serviced</button>`
        : "";
    return `
    <div class="rem-card" data-status="${esc(r.status || "ok")}">
      <div class="flex justify-between items-start gap-2">
        <div class="min-w-0"><div class="font-semibold text-primary truncate">${esc(rTitle)}</div><div class="text-[10.5px] text-muted uppercase tracking-wide mt-0.5">${esc(r.category)} · ${esc(r.source)}</div></div>
        ${actions}
      </div>
      <div class="text-[11px] tabular-nums text-secondary">${dueParts.length ? dueParts.join(" · ") : "—"}</div>
      ${noteTxt ? `<div class="text-[10.5px] text-muted leading-snug">${esc(noteTxt)}</div>` : ""}
    </div>`;
  }).join("") : `<div class="text-muted col-span-2 py-4 text-center">${remFilter === "all" ? "No reminders yet — add one or load India defaults." : "No reminders match this filter."}</div>`;
  $("unifiedRemindersGrid").querySelectorAll("[data-toggle-rem]").forEach((b) => b.onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to update reminders.", "info");
    if (b.disabled) return;
    b.disabled = true;
    const nextDone = b.dataset.done !== "1";
    try {
      const r = await fetch(`/api/reminders/${b.dataset.toggleRem}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ completed: nextDone }),
      });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) { applyDashboard(j.dashboard); showToast(nextDone ? "Reminder marked done." : "Reminder reopened.", "success"); }
      else showToast(j.error || `Update failed (HTTP ${r.status}).`, "warning");
    } catch {
      showToast("Network error while updating reminder.", "danger");
    } finally {
      b.disabled = false;
    }
  });
  $("unifiedRemindersGrid").querySelectorAll("[data-edit-rem]").forEach((b) => b.onclick = () => {
    if (isPrivacyMode()) return showToast("Exit Privacy Mode to edit reminders.", "info");
    const r = allRems.find((x) => x.source === "custom" && String(x.id) === String(b.dataset.editRem));
    if (!r) return;
    if ($("remEditId")) $("remEditId").value = r.id;
    if ($("remFormTitle")) $("remFormTitle").textContent = `Edit Reminder #${r.id}`;
    if ($("remSubmitBtn")) $("remSubmitBtn").textContent = "Update Reminder";
    $("remTitle").value = r.title || "";
    $("remCategory").value = r.category || "Service";
    $("remDueOdo").value = r.due_odo_km ?? "";
    $("remDueDate").value = r.due_date || "";
    $("remRepKm").value = r.repeat_km || 0;
    $("remRepMo").value = r.repeat_months || 0;
    $("remNotes").value = r.notes || "";
    $("remCancelBtn")?.classList.remove("hidden");
    $("remTitle").focus();
  });
  $("unifiedRemindersGrid").querySelectorAll("[data-del-rem]").forEach((b) => b.onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to delete reminders.", "info");
    if (!await confirmDialog({ title: "Delete reminder?", body: "This reminder will be moved to Trash.", confirmText: "Move to Trash", destructive: true })) return;
    if (b.disabled) return;
    b.disabled = true;
    try {
      const r = await fetch(`/api/reminders/${b.dataset.delRem}`, { method: "DELETE" });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) {
        if ($("remEditId")?.value === String(b.dataset.delRem)) resetReminderForm();
        applyDashboard(j.dashboard);
        undoDeleteToast("Reminder moved to Trash.", "reminders", b.dataset.delRem);
      }
      else showToast(j.error || `Delete failed (HTTP ${r.status}).`, "warning");
    } catch {
      showToast("Network error while deleting reminder.", "danger");
    } finally {
      b.disabled = false;
    }
  });
  $("unifiedRemindersGrid").querySelectorAll("[data-maint-reset]").forEach((b) => b.onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to update service baselines.", "info");
    const val = await promptDialog({
      title: "Update service baseline",
      label: "Odometer (km) when serviced",
      body: b.dataset.maintReset,
      inputType: "number",
      min: 0,
      step: 1,
      defaultValue: String(state.data.latest?.odometer_km ?? 0),
      confirmText: "Update",
    });
    if (val === null) return;
    const km = Number(val);
    if (!Number.isFinite(km) || km < 0) return showToast("Enter a valid non-negative odometer value.", "warning");
    if (b.disabled) return;
    b.disabled = true;
    try {
      const r = await fetch("/api/maintenance", { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ item_name: b.dataset.maintReset, last_service_km: km }) });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) { applyDashboard(j.dashboard); showToast("Service baseline updated.", "success"); }
      else showToast(j.error || `Update failed (HTTP ${r.status}).`, "warning");
    } catch {
      showToast("Network error while updating service baseline.", "danger");
    } finally {
      b.disabled = false;
    }
  });
  $("vehiclesListGrid").innerHTML = (state.data.fuelio.vehicles || []).map((v, idx) => {
    const isActive = Number(v.id) === Number(state.vehicleId || 1);
    const vLbl = priv ? maskText(v.name || "") : (v.name || "");
    return `
    <div class="veh-card" data-active="${isActive}">
      <div class="min-w-0">
        <div class="font-semibold text-primary text-[15px] flex flex-wrap items-center gap-1.5">
          <span>${esc(vLbl)} ${esc(priv ? maskText(v.model || "") : (v.model || ""))}</span>
          ${idx === 0 ? '<span class="badge badge-ok">Bluelink</span>' : ""}
          ${isActive ? '<span class="badge badge-accent">Active</span>' : ""}
        </div>
        <div class="text-secondary text-xs mt-1 tabular-nums">${priv ? "Plate masked" : esc(v.plate || "—")} · ${v.year}</div>
        <div class="mt-2"><span class="badge tabular-nums">Tank ${fmtVol(v.tank_capacity_l, 1)}</span></div>
      </div>
      <div class="flex flex-col gap-1 shrink-0">
        ${!isActive ? `<button type="button" class="btn btn-sm btn-primary" data-switch-veh="${v.id}" aria-label="Switch to ${esc(vLbl)}">Switch</button>` : ""}
        <button type="button" class="btn btn-sm btn-ghost" data-edit-veh="${v.id}" aria-label="Edit ${esc(vLbl)}">Edit</button>
      </div>
    </div>`;
  }).join("");
  $("vehiclesListGrid").querySelectorAll("[data-switch-veh]").forEach((b) => b.onclick = () => {
    const sel = $("vehicleSelect");
    if (sel) { sel.value = String(b.dataset.switchVeh); sel.dispatchEvent(new Event("change")); }
  });
  $("vehiclesListGrid").querySelectorAll("[data-edit-veh]").forEach((b) => b.onclick = () => {
    if (isPrivacyMode()) return showToast("Exit Privacy Mode to edit vehicle details.", "info");
    const v = (state.data.fuelio.vehicles || []).find((x) => x.id === Number(b.dataset.editVeh));
    if (!v) return;
    $("vehEditId").value = v.id;
    $("vehicleModalTitle").textContent = "Edit Vehicle";
    $("vehName").value = v.name || "";
    $("vehMake").value = v.make || "Hyundai";
    $("vehModel").value = v.model || "";
    $("vehYear").value = v.year || 2026;
    $("vehPlate").value = v.plate || "";
    $("vehTank").value = v.tank_capacity_l || 45;
    openOverlay("vehicleModal", { focusEl: $("vehName"), dirtyForms: ["vehicleForm"] });
  });
}

function syncReportExportLinks() {
  if (demoMode) return;
  const vid = state.vehicleId ? String(state.vehicleId) : "";
  const fuelLink = $("rptFuelCsvLink");
  if (fuelLink) fuelLink.href = fuelExportUrl();
  const costsLink = $("rptCostsCsvLink");
  if (costsLink) costsLink.href = vid ? `/api/export/csv/costs?vehicle_id=${encodeURIComponent(vid)}` : "/api/export/csv/costs";
  const tripsTile = $("rptTripsCsvTile");
  if (tripsTile) {
    const qs = new URLSearchParams();
    const start = $("rptStart")?.value || "";
    const end = $("rptEnd")?.value || "";
    if (start) qs.set("start", start);
    if (end) qs.set("end", end);
    if (vid) qs.set("vehicle_id", vid);
    tripsTile.href = `/api/reports/generate/trips_csv${qs.toString() ? `?${qs.toString()}` : ""}`;
  }
}

function renderReports() {
  const yir = state.data.fuelio.year_in_review;
  const isBluelink = state.data?.smart?.is_bluelink_vehicle !== false;
  const pMin = yir.cheapest_price_l;
  const pMax = yir.priciest_price_l;
  const priceRange = (pMin == null && pMax == null)
    ? "—"
    : (pMin != null && pMax != null && pMin !== pMax)
      ? `${fmtPricePerVol(pMin)}–${fmtPricePerVol(pMax)}`
      : fmtPricePerVol(pMin ?? pMax);
  $("yirFullTitle").textContent = `${yir.year} Year in Review`;
  const yirChips = $("yirYearChips");
  if (yirChips) {
    const yrs = Array.isArray(yir.available_years) && yir.available_years.length ? yir.available_years : [String(yir.year || new Date().getFullYear())];
    yirChips.innerHTML = yrs.length > 1
      ? yrs.map((yr) => {
        const active = String(yr) === String(yir.year);
        return `<button type="button" class="btn btn-sm ${active ? "btn-primary" : "hero-ghost-btn"}" data-yir-year="${esc(yr)}" aria-pressed="${active}">${esc(yr)}</button>`;
      }).join("")
      : "";
    yirChips.querySelectorAll("[data-yir-year]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const picked = btn.dataset.yirYear;
        if (!picked || picked === String(yir.year)) return;
        state.yirYear = picked;
        if (demoMode) return;
        void fetchDashboard(true);
      });
    });
  }
  $("yirStatsGrid").innerHTML = [
    ["Distance", fmtDist(yir.odo_distance_km, 0)], ["Fill-Ups", `${yir.fill_count}`], ["Fuel", fmtVol(yir.total_liters, 1)],
    ["Fuel Spend", fmtINR(yir.fuel_spend_inr)], ["Other Costs", fmtINR(yir.other_spend_inr)], ["Avg Economy", fmtEcon(yir.avg_kml)],
    ["Best Economy", fmtEcon(yir.best_kml)], ["Trips", `${yir.trip_count}`], ["Price Range", priceRange],
    ["Longest Trip", yir.longest_trip ? fmtDist(yir.longest_trip.distance_km, 1) : "—"],
  ].map(([l, v]) => `<div class="rounded-xl p-3" style="background:rgba(255,255,255,0.06);border:1px solid rgba(255,255,255,0.10)"><div class="text-[10px] uppercase tracking-wider text-slate-400 font-semibold">${esc(l)}</div><div class="text-base font-semibold text-white tabular-nums mt-0.5">${esc(v)}</div></div>`).join("");
  const bk = state.data.backups || {};
  $("backupStatusSummary").textContent = bk.storage === "turso" ? `Schema v${bk.schema_version} · Storage: Turso Cloud (${bk.integrity})` : `Schema v${bk.schema_version} · Integrity: ${bk.integrity} · DB: ${(bk.db_size_bytes / 1024).toFixed(1)} KB · Daily: ${bk.daily_count} · Weekly ZIP: ${bk.weekly_count}`;
  if (bk.storage === "turso") {
    const verified = Date.parse(bk.verified_at);
    const late = !Number.isFinite(verified) || Date.now() - verified > 8 * 86400000;
    $("backupStatusSummary").textContent += Number.isFinite(verified)
      ? ` · Last verified restore and archive ${new Date(verified).toLocaleString()}${late ? " · Overdue" : ""}`
      : " · No verified restore recorded";
    $("backupStatusSummary").classList.toggle("text-warn", late);
  } else {
    $("backupStatusSummary").classList.remove("text-warn");
  }
  syncReportExportLinks();
  runMultiCalc();
  const evList = isBluelink ? (state.data.events || []) : [];
  $("eventsTimeline").innerHTML = !isBluelink
    ? '<div class="text-muted py-4 text-center">Primary Bluelink vehicle only.</div>'
    : evList.length
      ? evList.map((ev) => `
    <div class="card-subtle px-3 py-2">
      <div class="flex justify-between text-[10.5px] text-muted"><span class="uppercase font-semibold tracking-wide">${esc(String(ev.event_type || "").replace(/^fuelio_import$/i, "csv_import"))}</span><span class="tabular-nums">${esc(ev.event_time)}</span></div>
      <div class="text-primary mt-0.5 leading-snug">${esc(maskText(String(ev.message || "").replace(/\bFuelio\b/gi, "CSV")))}</div>
    </div>`).join("")
      : '<div class="text-muted py-4 text-center">No system events recorded yet.</div>';
}

async function loadSnapshotsPage() {
  const generation = sessionGeneration;
  const mySeq = ++snapSeq;
  const isBluelink = state.data?.smart?.is_bluelink_vehicle !== false;
  if (!demoMode && !isBluelink) {
    $("snapPageMeta").textContent = "Primary Bluelink vehicle only";
    $("snapPrevBtn").disabled = true;
    $("snapNextBtn").disabled = true;
    $("snapshotsTableBody").innerHTML = '<tr><td colspan="9" class="py-6 text-center text-muted">Primary Bluelink vehicle only.</td></tr>';
    return;
  }
  if (demoMode) {
    const items = state.data?.snapshots || [];
    $("snapPageMeta").textContent = `${items.length} sample readings (Demo Mode)`;
    $("snapPrevBtn").disabled = true;
    $("snapNextBtn").disabled = true;
    $("snapshotsTableBody").innerHTML = items.map((s) => `
      <tr>
        <td class="font-medium text-primary tabular-nums">${esc(s.vehicle_time)}</td>
        <td><span class="badge">${esc(s.source)}</span></td>
        <td class="num">${fmtDist(s.odometer_km, 1)}</td>
        <td class="num">${s.fuel_pct ?? "—"}% / ${fmtDist(s.range_km, 0)}</td>
        <td class="num">${fmtEcon(s.avg_drive_kml)}</td>
        <td class="num">${s.battery_12v_pct ?? "—"}%</td>
        <td class="num">${fmtSpeed(s.wheel_speed_kmh ?? 0)}</td>
        <td class="num">${s.fine_dust_pm ?? "—"}</td>
        <td class="text-muted">${esc(s.activity)}</td>
      </tr>`).join("");
    return;
  }
  const q = $("snapshotSearchInput").value || "";
  let r;
  try {
    r = await fetch(`/api/snapshots?limit=40&offset=${state.snapOffset}&q=${encodeURIComponent(q)}`);
  } catch {
    if (mySeq !== snapSeq || generation !== sessionGeneration) return;
    $("snapPageMeta").textContent = "—";
    $("snapPrevBtn").disabled = true;
    $("snapNextBtn").disabled = true;
    $("snapshotsTableBody").innerHTML = '<tr><td colspan="9" class="py-6 text-center text-muted">Offline — snapshots unavailable.</td></tr>';
    return;
  }
  if (mySeq !== snapSeq || generation !== sessionGeneration) return;
  if (r.status === 401) { window.location.href = "/login"; return; }
  if (!r.ok) {
    $("snapPageMeta").textContent = "—";
    $("snapPrevBtn").disabled = true;
    $("snapNextBtn").disabled = true;
    $("snapshotsTableBody").innerHTML = `<tr><td colspan="9" class="py-6 text-center text-muted">Failed to load snapshots (HTTP ${r.status}).</td></tr>`;
    return;
  }
  const p = await r.json();
  if (demoMode || mySeq !== snapSeq || generation !== sessionGeneration) return;
  $("snapPageMeta").textContent = p.total
    ? (p.offset >= p.total ? `Page past end (${p.total})` : `${p.offset + 1}–${Math.min(p.total, p.offset + p.items.length)} of ${p.total}`)
    : "0 readings";
  $("snapPrevBtn").disabled = p.offset <= 0;
  $("snapNextBtn").disabled = p.offset + p.limit >= p.total;
  $("snapshotsTableBody").innerHTML = p.items.length ? p.items.map((s) => `
    <tr class="cursor-pointer" data-raw-id="${s.id}">
      <td class="font-medium text-primary tabular-nums">${esc(s.vehicle_time)}</td>
      <td><span class="badge">${esc(s.source)}</span></td>
      <td class="num">${fmtDist(s.odometer_km, 1)}</td>
      <td class="num">${s.fuel_pct ?? "—"}% / ${fmtDist(s.range_km, 0)}</td>
      <td class="num">${fmtEcon(s.avg_drive_kml ?? s.avg_refuel_kml)}</td>
      <td class="num">${s.battery_12v_pct ?? "—"}%</td>
      <td class="num">${fmtSpeed(s.wheel_speed_kmh ?? 0)}</td>
      <td class="num">${s.fine_dust_pm ?? "—"}</td>
      <td class="text-muted">${esc(s.activity)}</td>
    </tr>`).join("") : '<tr><td colspan="9" class="py-6 text-center text-muted">No snapshots match your filter.</td></tr>';
  $("snapshotsTableBody").querySelectorAll("[data-raw-id]").forEach((row) => row.onclick = async () => {
    try {
      const rr = await fetch(`/api/snapshots/${row.dataset.rawId}/raw`);
      if (rr.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      if (!rr.ok) { showToast(`Could not load raw snapshot (HTTP ${rr.status}).`, "warning"); return; }
      const j = await rr.json();
      $("rawModalTitle").textContent = `Snapshot #${j.id} — ${j.vehicle_time}`;
      $("rawModalContent").textContent = isPrivacyMode()
        ? JSON.stringify(redactRawJson(j), null, 2)
        : maskText(JSON.stringify(j, null, 2));
      openOverlay("rawModal", { focusEl: $("closeRawModalBtn") });
    } catch {
      showToast("Network error while loading raw snapshot.", "danger");
    }
  });
  applyPrivacyMaskToDom();
}

function renderRefuelAttachments(row, isDraft) {
  $("refuelAttachmentsList").innerHTML = (row && !isDraft) ? (row.attachments || []).map((a) => {
    const isPdf = String(a.filename || "").toLowerCase().endsWith(".pdf") || String(a.mime_type || "").includes("pdf");
    return `
    <div class="relative">
      ${isPdf
        ? `<a href="/api/uploads/${esc(a.filename)}" target="_blank" rel="noopener noreferrer" class="pump-att-pdf">PDF</a>`
        : `<a href="/api/uploads/${esc(a.filename)}" target="_blank" rel="noopener noreferrer"><img src="/api/uploads/${esc(a.filename)}" alt="Receipt" class="pump-att-thumb" /></a>`}
      <button type="button" data-del-att="${a.id}" class="pump-att-del" aria-label="Remove receipt attachment" title="Remove receipt">×</button>
    </div>`;
  }).join("") : "";
  if (row && !isDraft) {
    $("refuelAttachmentsList").querySelectorAll("[data-del-att]").forEach((b) => b.onclick = async () => {
      if (demoMode) return showToast("Exit Demo Mode to edit receipts.", "info");
      if (!await confirmDialog({ title: "Remove receipt attachment?", body: "You can undo right away or restore it from Trash.", confirmText: "Remove", destructive: true })) return;
      if (b.disabled) return;
      b.disabled = true;
      try {
        const r = await fetch(`/api/attachments/${b.dataset.delAtt}`, { method: "DELETE" });
        if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
        const j = await r.json().catch(() => ({}));
        if (r.ok && j.dashboard) {
          applyDashboard(j.dashboard);
          renderRefuelAttachments(j.dashboard.fuelio.refuels.find((x) => x.id === row.id), false);
          undoDeleteToast("Receipt removed.", "attachments", b.dataset.delAtt, (d) => renderRefuelAttachments(d.fuelio.refuels.find((x) => x.id === row.id), false));
        } else {
          showToast(j.error || `Failed to remove receipt (HTTP ${r.status}).`, "warning");
        }
      } catch {
        showToast("Network error while removing receipt.", "danger");
      } finally {
        b.disabled = false;
      }
    });
  }
}

function applyRepeatFill(src) {
  if (!src) return;
  if (src.station && !isPrivacyMode()) $("refuelStation").value = src.station;
  if (src.city && !isPrivacyMode()) $("refuelCity").value = src.city;
  const grade = $("refuelType");
  if (src.fuel_type) {
    if (![...grade.options].some((o) => o.value === src.fuel_type)) {
      const option = new Option(src.fuel_type, src.fuel_type);
      option.dataset.customGrade = "1";
      grade.add(option);
    }
    grade.value = src.fuel_type;
  }
  if (src.price_per_l != null) {
    $("refuelPrice").value = Number(src.price_per_l).toFixed(2);
    $("refuelPrice").dispatchEvent(new Event("input"));
  }
  window.dispatchEvent(new Event("venue-refuel-eff"));
  showToast("Repeated station, grade & price.", "info");
}

function openRefuelModal(row = null, isDraft = false) {
  if (!state.data || pendingSelection) return showToast("Wait for a confirmed vehicle.", "warning");
  $("refuelForm").reset();
  $("refuelForm").dataset.vehicle = row?.vehicle_id || state.vehicleId || 1;
  $("refuelForm").dataset.session = String(Number($("refuelForm").dataset.session || 0) + 1);
  $("refuelEditId").value = row ? row.id : "";
  $("refuelEditId").dataset.revision = row?.edit_revision ?? 0;
  $("refuelIsDraft").value = isDraft ? "1" : "0";
  $("refuelFormTitle").textContent = isDraft ? "Confirm Detected Fill-Up" : (row ? `Edit Fill-Up #${row.id}` : "Quick Fill-Up");
  const vehicles = state.data?.fuelio?.vehicles || [];
  const vehBadge = $("refuelVehicleBadge");
  if (vehBadge) {
    const targetVid = row?.vehicle_id || state.vehicleId || vehicles[0]?.id;
    const vObj = vehicles.find((v) => String(v.id) === String(targetVid));
    const showV = vehicles.length > 1 && vObj;
    vehBadge.classList.toggle("hidden", !showV);
    if (showV) vehBadge.textContent = vObj.name || vObj.model || `Vehicle #${vObj.id}`;
  }
  const hint = $("refuelPrefillHint");
  if (hint) {
    if (isDraft && row) {
      const est = row.est_liters_from_pct != null ? `~${fmtVol(row.est_liters_from_pct, 1)} estimated · ` : "";
      const st = row.station ? `${maskStation(row.station)} · ` : "";
      const dte = (row.range_before_km != null && row.range_after_km != null) ? `DTE ${fmtDist(row.range_before_km, 0)}→${fmtDist(row.range_after_km, 0)}` : "";
      hint.textContent = `Auto-prefilled: +${row.added_pct ?? "?"}% jump (${est}${fmtDist(row.odometer_km, 0)}) · ${st}${dte}`;
      hint.classList.remove("hidden");
    } else {
      hint.classList.add("hidden");
      hint.textContent = "";
    }
  }
  const isBluelinkVeh = state.data?.smart?.is_bluelink_vehicle !== false;
  const priv = isPrivacyMode();
  const savedType = localStorage.getItem("venue_last_fuel_type") || "95 E20";
  const savedStation = "";
  $("refuelOdo").value = row ? (row.odometer_km ?? "") : (isBluelinkVeh ? (state.data.latest?.odometer_km ?? "") : "");
  $("refuelTime").value = row ? row.event_time : hubNow().slice(0, 19).replace("T", " ");
  $("refuelLiters").value = isDraft ? "" : (row?.liters_actual ?? "");
  $("refuelLiters").placeholder = isDraft && row?.est_liters_from_pct != null ? `~${row.est_liters_from_pct}` : "24.5";
  const typeSel = $("refuelType");
  typeSel.querySelectorAll("[data-custom-grade]").forEach((opt) => opt.remove());
  const desiredType = row?.fuel_type || savedType;
  if (desiredType && !Array.from(typeSel.options).some((o) => o.value === desiredType)) {
    const customOpt = document.createElement("option");
    customOpt.value = desiredType;
    customOpt.textContent = desiredType;
    customOpt.dataset.customGrade = "1";
    typeSel.appendChild(customOpt);
  }
  typeSel.value = desiredType;
  $("refuelPrice").value = isDraft ? "" : (row?.price_per_l ?? "");
  $("refuelCost").value = isDraft ? "" : (row?.cost_inr ?? "");
  $("refuelDiscount").value = row?.discount ?? 0;
  $("refuelFull").checked = row ? (row.full_tank !== 0) : true;
  $("refuelMissed").checked = row ? Boolean(row.missed_prev) : false;
  $("refuelStation").value = row?.station || (row ? "" : savedStation);
  $("refuelCity").value = row?.city || "";
  const useFix = isBluelinkVeh && !priv && !stalePin(state.data.latest) &&
    !stalePin({location_time:state.data.latest?.vehicle_time}) &&
    state.data.latest?.lat != null && state.data.latest?.lon != null;
  $("refuelLat").value = row ? (row.lat ?? "") : (useFix ? (state.data.latest?.lat ?? "") : "");
  $("refuelLon").value = row ? (row.lon ?? "") : (useFix ? (state.data.latest?.lon ?? "") : "");
  $("refuelForm").dataset.autoFix = useFix && !row ? state.data.latest.location_time : "";
  $("refuelFixNote").textContent = row || priv || !isBluelinkVeh ? "" : useFix
    ? "Vehicle GPS from " + state.data.latest.location_time + " IST. Verify the stop before saving."
    : "No recent vehicle fix. Enter the fuel stop coordinates if needed.";
  $("refuelWeatherTemp").value = row?.weather_temp_c ?? "";
  $("refuelWeatherDesc").value = row?.weather_desc || "";
  $("refuelNotes").value = row?.notes || "";
  // Camera receipt upload stays visible on create, confirm, and edit
  $("refuelUploadWrap").classList.remove("hidden");
  // Upgrade #3 & #6 & #10: Auto-Full preset, Station datalist, Repeat Last Fill
  const stList = $("fuelStationSuggestions");
  if (stList) {
    if (priv) {
      stList.innerHTML = "";
    } else {
      const seen = new Set();
      const opts = [];
      for (const r of (state.data?.fuelio?.refuels || [])) {
        const nm = String(r.station || "").trim();
        if (nm && !seen.has(nm.toLowerCase())) {
          seen.add(nm.toLowerCase());
          opts.push(`<option value="${esc(nm)}"></option>`);
        }
      }
      stList.innerHTML = opts.slice(0, 20).join("");
    }
  }
  const autoFullBtn = $("qfillAutoFullBtn");
  if (autoFullBtn) {
    const fp = state.data?.latest?.fuel_pct_smoothed ?? state.data?.latest?.fuel_pct;
    const tankCap = Number(state.data?.settings?.tank_capacity_l || 45);
    const lastPrice = Number(state.data?.fuelio?.stats?.last_fuel_price || 0);
    if (!row && isBluelinkVeh && fp != null && fp < 96 && lastPrice > 0) {
      const needL = Math.max(1, ((100 - Number(fp)) / 100) * tankCap);
      const estAmt = Math.round((needL * lastPrice) / 50) * 50;
      autoFullBtn.dataset.qfill = String(estAmt);
      autoFullBtn.textContent = `~Full (${fmtINR(estAmt)})`;
      autoFullBtn.classList.remove("hidden");
    } else {
      autoFullBtn.classList.add("hidden");
    }
  }
  $("repeatLastFillBtn")?.classList.toggle("hidden", Boolean(row) || !(state.data?.fuelio?.refuels || []).length);
  const moreDet = $("refuelMoreDetails");
  if (moreDet) moreDet.open = Boolean(row && !isDraft);
  $("refuelForm").querySelectorAll(".pump-autofilled").forEach((el) => el.classList.remove("pump-autofilled"));
  const liveEff = $("refuelLiveEff");
  if (liveEff) { liveEff.classList.add("hidden"); liveEff.textContent = ""; }
  renderRefuelAttachments(row, isDraft);
  openOverlay("refuelModal", { focusEl: $("refuelCost"), dirtyForms: ["refuelForm"] });
}

let trashGeneration = 0, trashBusy = false;

function closeTrash() {
  trashGeneration++;
  void closeOverlay("trashModal", { force: true });
}

async function openTrash(offset = 0) {
  if (demoMode) return showToast("Exit Demo Mode to inspect Trash.", "info");
  const modal = $("trashModal"), list = $("trashList"), more = $("trashMore");
  if (modal.classList.contains("hidden")) {
    const active = document.activeElement;
    const origin = active === $("drawerTrashBtn") || !active?.offsetWidth
      ? $("mobileMoreBtn") : active;
    list.replaceChildren();
    more.classList.add("hidden");
    $("trashCount").textContent = "Loading…";
    openOverlay("trashModal", {
      origin,
      focusEl: $("closeTrashBtn"),
      onEscape: closeTrash,
      onBackdrop: closeTrash,
    });
  }
  const generation = ++trashGeneration;
  more.disabled = true;
  try {
    const response = await fetch(`/api/trash?offset=${offset}`);
    if (response.status === 401) return location.assign("/login");
    if (!response.ok) throw new Error();
    const page = await response.json();
    if (generation !== trashGeneration) return;
    if (!offset) list.replaceChildren();
    const seen = new Set(Array.from(list.querySelectorAll("[data-restore]"), b => b.dataset.restore));
    let first;
    for (const item of page.items) {
      const key = `${item.table}:${item.id}`;
      if (seen.has(key)) continue;
      const row = document.createElement("div");
      row.className = "card-subtle px-3 py-2.5 space-y-2";
      const identity = `${item.table.replaceAll("_", " ")} #${item.id}`;
      row.innerHTML = `<div class="font-medium text-primary" style="overflow-wrap:anywhere">${esc(item.label)}</div>
        <div class="text-muted">${esc(identity)} · Deleted ${esc(item.deleted_at)}</div>
        <div class="flex gap-2"><button type="button" class="btn btn-ok" style="min-height:44px" data-restore="${esc(key)}">Restore</button>
        <button type="button" class="btn btn-ghost-danger" style="min-height:44px" data-purge="${esc(key)}">Purge</button></div>`;
      list.append(row);
      first ||= row;
      for (const button of row.querySelectorAll("button")) {
        const purge = button.hasAttribute("data-purge");
        const safeLabel = isPrivacyMode() ? maskText(item.label) : item.label;
        button.setAttribute("aria-label", `${button.textContent} ${safeLabel} · ${identity}`);
        button.onclick = async () => {
          if (trashBusy) return;
          if (purge && !await confirmDialog({
            title: "Permanently delete item?",
            body: `Delete “${safeLabel}” (${identity}) forever? This cannot be undone.`,
            confirmText: "Purge forever",
            destructive: true,
          })) return;
          trashBusy = true;
          more.disabled = true;
          const current = trashGeneration;
          list.querySelectorAll("button").forEach(b => b.disabled = true);
          try {
            const r = await fetch(purge ? "/api/trash/purge" : "/api/trash/restore", {
              method:"POST", headers:{"Content-Type":"application/json"},
              body:JSON.stringify({table:item.table, id:item.id})
            });
            if (r.status === 401) return location.assign("/login");
            const data = await r.json();
            if (!r.ok) throw new Error(data.error || "Change failed");
            if (data.dashboard) applyDashboard(data.dashboard);
            else fetchDashboard();
            showToast(purge ? "Item permanently deleted." : "Item restored.", "success");
          } catch {
            showToast("Could not confirm the change. Check Trash before retrying.", "warning");
          } finally {
            trashBusy = false;
            if (current === trashGeneration) {
              $("closeTrashBtn").focus();
              await openTrash();
            }
          }
        };
      }
    }
    if (!page.total) list.textContent = "Trash is empty.";
    $("trashCount").textContent = `· ${list.querySelectorAll("[data-restore]").length} of ${page.total}`;
    more.textContent = "Load more";
    more.classList.toggle("hidden", !page.truncated);
    more.onclick = () => openTrash(offset + 100);
    if (offset && first) first.querySelector("button").focus();
  } catch {
    if (generation !== trashGeneration) return;
    list.replaceChildren();
    $("trashCount").textContent = "Unavailable";
    more.classList.remove("hidden");
    more.textContent = "Retry";
    more.onclick = () => openTrash();
  } finally {
    if (generation === trashGeneration) more.disabled = false;
  }
}

function openCmd() {
  $("cmdSearchInput").value = "";
  cmdActiveIdx = -1;
  openOverlay("cmdModal", {
    focusEl: $("cmdSearchInput"),
    onClose: () => {
      cmdAbort?.abort();
      cmdAbort = null;
      cmdSeq += 1;
    },
  });
  void runCmdSearch("");
}

function syncCmdActive() {
  const buttons = Array.from($("cmdResults")?.querySelectorAll(".cmd-item") || []);
  buttons.forEach((b, i) => {
    const active = i === cmdActiveIdx;
    b.classList.toggle("cmd-active", active);
    b.setAttribute("aria-selected", String(active));
    if (active) b.scrollIntoView({ block: "nearest" });
  });
}

async function openSearchRecord(it) {
  switchTab(it.tab);
  if (it.type === "trip" && it.id) {
    await loadTripDetail(Number(it.id), it.source || "import");
  } else if (it.type === "fuel" && it.id) {
    switchFuelSub("list");
    const row = (state.data?.fuelio?.refuels || []).find((x) => Number(x.id) === Number(it.id));
    if (row) openRefuelModal(row, false);
  }
}

async function runCmdSearch(q) {
  cmdAbort?.abort();
  const seq = ++cmdSeq;
  cmdActiveIdx = -1;
  const trimmed = String(q || "").trim();
  const priv = isPrivacyMode();
  const quick = [
    { label: "Toggle Dark / Light / Auto Theme", act: () => cycleTheme() },
    { label: "Toggle Privacy Mode (Mask Plate, GPS & Stations)", act: () => $("privacyToggleBtn").click() },
    ...(state.data?.feature_flags?.breakdown_mode ? [{ label: "Open Roadside Breakdown Card (SOS)", act: () => openBreakdownModal() }] : []),
    { label: demoMode ? "Exit Buyer Demo Mode" : "Enter Buyer Demo Mode (Sample Data)", act: () => (demoMode ? exitDemoMode() : enterDemoMode()) },
    { label: "Open Keyboard Shortcuts (?)", act: () => openShortcutSheet() },
    { label: "Open Setup & Onboarding", act: () => openOverlay("onboardingModal", { focusEl: $("closeOnboardingBtn"), onClose: dismissOnboarding }) },
    { label: "Open How It Works & Formulas Guide", act: () => switchTab("guide") },
    ...(demoMode ? [] : [{ label: "Add Fill-Up", act: () => openRefuelModal(null) }]),
    { label: "Open Car Life Timeline", act: () => switchTab("timeline") },
    { label: "Open Digital Glovebox", act: () => switchTab("vault") },
    ...(demoMode ? [] : $("restoreZipBtn") ? [{ label: "Download Full ZIP Backup", act: () => { window.location.href = "/api/backup/zip"; } }] : [{ label: "Download full JSON with files", act: () => location.assign("/api/export/json") }]),
  ];

  const items = [];
  // Inline quick fuel-cost math (e.g., "400 km" or "250 mi")
  const mathMatch = trimmed.match(/^(\d+(?:\.\d+)?)\s*(km|mi)$/i);
  if (mathMatch) {
    const val = Number(mathMatch[1]);
    const distKm = mathMatch[2].toLowerCase() === "mi" ? val / 0.621371 : val;
    const eff = Number(state.data?.fuelio?.stats?.weighted_avg_kml || state.data?.analytics?.true_avg_kml || 14);
    const price = Number(state.data?.fuelio?.stats?.last_fuel_price || 96);
    if (eff > 0 && distKm > 0) {
      const liters = distKm / eff;
      const cost = liters * price;
      items.push({
        kind: "math",
        html: `<div class="card-subtle px-3 py-2 flex justify-between items-center"><span class="text-primary font-semibold">Trip Estimate · ${esc(fmtDist(distKm, 0))}</span><span class="text-accent font-semibold tabular-nums">${esc(fmtVol(liters, 1))} · ${esc(fmtINR(cost))}</span></div>`,
        act: () => { switchTab("smart"); },
      });
    }
  }

  let serverNotice = "";
  if (trimmed && !demoMode) {
    if (priv) {
      serverNotice = '<div class="text-muted px-3 py-1.5 text-[11px]">Privacy Mode: live record search paused (quick actions &amp; math available).</div>';
    } else if (!navigator.onLine) {
      serverNotice = '<div class="text-muted px-3 py-1.5 text-[11px]">Offline — showing quick actions only.</div>';
    } else {
      const controller = new AbortController();
      cmdAbort = controller;
      try {
        const r = await fetch(`/api/search?q=${encodeURIComponent(trimmed)}`, { signal: controller.signal });
        if (seq !== cmdSeq) return;
        if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
        if (r.ok) {
          const j = await r.json();
          if (seq !== cmdSeq) return;
          for (const it of (j.results || [])) {
            const safeTitle = it.type === "fuel" || it.type === "station" ? maskStation(it.title) : maskText(it.title);
            const safeMeta = maskText(it.meta || "");
            items.push({
              kind: "record",
              html: `<button type="button" role="option" aria-selected="false" class="cmd-item card-subtle w-full text-left px-3 py-2 cursor-pointer flex justify-between items-center hover:border-[var(--border-accent)]" data-cmd-idx="${items.length}"><span><strong class="text-primary">${esc(safeTitle)}</strong> <span class="badge ml-1.5">${esc(it.type)}</span></span><span class="text-muted tabular-nums">${esc(safeMeta)}</span></button>`,
              act: () => openSearchRecord(it),
            });
          }
        } else {
          serverNotice = '<div class="text-muted px-3 py-1.5 text-[11px]">Search unavailable right now.</div>';
        }
      } catch (err) {
        if (err?.name === "AbortError" || seq !== cmdSeq) return;
        serverNotice = '<div class="text-muted px-3 py-1.5 text-[11px]">Offline — showing quick actions only.</div>';
      } finally {
        if (cmdAbort === controller) cmdAbort = null;
      }
    }
  }
  if (seq !== cmdSeq) return;

  const filteredQuick = quick.filter((a) => !trimmed || a.label.toLowerCase().includes(trimmed.toLowerCase()));
  for (const a of filteredQuick) {
    items.push({
      kind: "quick",
      html: `<button type="button" role="option" aria-selected="false" class="cmd-item card-subtle w-full text-left px-3 py-2 cursor-pointer text-accent font-medium flex items-center gap-2 hover:border-[var(--border-accent)]" data-cmd-idx="${items.length}">${icon("zap", 13)} ${esc(a.label)}</button>`,
      act: a.act,
    });
  }
  cmdActions = items;
  $("cmdResults").innerHTML = serverNotice + (items.map((x) => x.html).join("") || '<div class="text-muted p-4 text-center">No matches found.</div>');
  $("cmdResults").querySelectorAll("[data-cmd-idx]").forEach((el) => {
    el.onclick = () => {
      const idx = Number(el.dataset.cmdIdx);
      void closeOverlay("cmdModal", { force: true, silent: true }).then(() => { cmdActions[idx]?.act?.(); });
    };
  });
  cmdActiveIdx = items.some((x) => x.kind !== "math") ? items.findIndex((x) => x.kind !== "math") : -1;
  syncCmdActive();
  applyPrivacyMaskToDom();
}

function applyDashboard(payload, fromRead = false, sample = false) {
  if (demoMode !== sample || (!fromRead && pendingSelection)) return;
  if (!demoMode && !fromRead && payload.active_period != null &&
      (payload.active_period !== state.period ||
       (state.vehicleId && String(payload.active_vehicle_id) !== String(state.vehicleId)))) {
    void fetchDashboard(true);
    return;
  }
  if (!demoMode && !fromRead && dashboardAbort) {
    dashboardAbort.abort();
    dashboardAbort = null;
    dashboardSeq += 1;
  }
  if (!demoMode && payload.active_vehicle_id != null) state.vehicleId = String(payload.active_vehicle_id);
  if (state.data?.feature_flags?.external_location !== payload.feature_flags?.external_location ||
      state.data?.feature_flags?.geo_resilience !== payload.feature_flags?.geo_resilience) {
    clearLocationMaps();
  }
  document.documentElement.classList.toggle("location-private", isPrivacyMode());
  state.data = payload;
  state.nextPollIn = payload.poller?.next_poll_in_s ?? null;
  state.forceCooldown = payload.poller?.force_cooldown_remaining_s || 0;
  $("homeEmptyRetry")?.classList.add("hidden");
  if (!sample) {
    setQueueContext(payload.app_meta?.offline_scope);
    localStorage.setItem("hub-last-sync", String(Date.now()));
    checkPack(payload);
  }
  if (!state.calcSeeded && payload.fuelio?.stats?.weighted_avg_kml) {
    $("calcEff").value = payload.fuelio.stats.weighted_avg_kml;
    if (payload.fuelio.stats.last_fuel_price) $("calcPrice").value = payload.fuelio.stats.last_fuel_price;
    state.calcSeeded = true;
  }
  renderDashboard(payload);
  // Keep open Trip Log detail pane in sync when a live poll updates an active/changed trip.
  if (!sample && !demoMode && !tripDetailAbort && state.selectedTrip && currentTripDetail && !isPrivacyMode()) {
    const sel = state.selectedTrip;
    const focused = document.activeElement;
    const editingTrip = focused && (focused.id === "journeyLabelInput" || focused.id === "journeyNotesInput");
    const updated = (payload.fuelio?.trips || []).find((t) => Number(t.id) === Number(sel.id) && t.source === sel.source);
    if (
      !editingTrip &&
      updated &&
      (
        updated.status !== currentTripDetail.status ||
        Number(updated.distance_km ?? -1) !== Number(currentTripDetail.distance_km ?? -1) ||
        String(updated.end_time || "") !== String(currentTripDetail.end_time || "") ||
        Number(updated.snapshot_count ?? -1) !== Number(currentTripDetail.snapshot_count ?? -1)
      )
    ) {
      void loadTripDetail(sel.id, sel.source, false);
    }
  }
}

let lastBrowserSecSig = "";
function maybeNotifyBrowserSecurity(payload) {
  if (demoMode || typeof window === "undefined" || !("Notification" in window) || Notification.permission !== "granted") return;
  if (payload?.smart?.is_bluelink_vehicle === false) return;
  const latest = payload?.latest;
  if (!latest) return;
  const act = String(latest.activity || "").toLowerCase();
  const isParked = (latest.sleep_mode === 1 || act === "parked" || act === "sleeping") && latest.driving_ready !== true;
  if (!isParked) { lastBrowserSecSig = ""; return; }
  const issues = [];
  if (latest.all_locked === false) issues.push("Doors unlocked");
  const doors = latest.doors || {};
  const doorLabels = { front_right: "Front Right door", front_left: "Front Left door", rear_left: "Rear Left door", rear_right: "Rear Right door" };
  const openDoors = Object.entries(doorLabels).filter(([k]) => doors[k]?.open === true).map(([, lbl]) => `${lbl} open`);
  if (openDoors.length) issues.push(...openDoors);
  else if (latest.doors_ok === false) issues.push("Door open");
  const wins = latest.windows || {};
  const winLabels = { front_right: "Front Right window", front_left: "Front Left window", rear_left: "Rear Left window", rear_right: "Rear Right window" };
  const openWins = Object.entries(winLabels).filter(([k]) => wins[k]?.open === true || (wins[k]?.level || 0) > 0).map(([, lbl]) => `${lbl} open`);
  if (openWins.length) issues.push(...openWins);
  else if (latest.any_window_open) issues.push("Window open");
  if (latest.hood_open) issues.push("Hood open");
  if (latest.trunk_open) issues.push("Boot open");
  if (latest.sunroof_open) issues.push("Sunroof open");
  if (latest.lamp_warnings?.hazard_alert === true) issues.push("Hazard lights on");
  if (!issues.length) {
    if (latest.all_locked === true && latest.doors_ok !== false && !latest.any_window_open && !latest.trunk_open && !latest.hood_open && !latest.sunroof_open) {
      lastBrowserSecSig = "";
    }
    return;
  }
  const sig = [...issues].sort().join("|");
  if (sig === lastBrowserSecSig) return;
  lastBrowserSecSig = sig;
  const where = !isPrivacyMode() && payload?.smart?.parking?.geofence ? ` at ${payload.smart.parking.geofence}` : "";
  const summary = issues.slice(0, 2).join(", ") + (issues.length > 2 ? ` +${issues.length - 2}` : "");
  try {
    new Notification(`Venue Security Alert: ${summary}`, {
      body: `Parked car is not safe${where}: ${issues.join(", ")}.`,
      tag: "venue-security-alert",
      requireInteraction: true,
    });
  } catch {}
}

function renderDashboard(payload) {
  document.querySelectorAll('a[href="/phone-gps"]').forEach(link => {
    link.hidden = demoMode || isPrivacyMode() || payload.feature_flags?.hybrid_gps !== true;
  });
  renderHeader(); renderDraftRefuelsBanner(); renderAlerts(); maybeNotifyBrowserSecurity(payload); renderOverview(); renderFuel(); renderCosts(); renderStations(); renderTrips(); renderVault(); renderHealth(); renderReports(); renderFeaturesPanel(payload, applyDashboard, showToast); renderIndiaFeatures(payload, currentTripDetail); applyUiMode(state.activeTab || "overview");
  if (state.activeTab === "guide") renderGuidePage(payload);
  if (state.activeTab === "smart") renderSmart();
  if (state.activeTab === "timeline") refreshTimeline();
  applyPrivacyMaskToDom();
  let alreadyOnboarded = onboardingDismissedThisSession;
  try { alreadyOnboarded = alreadyOnboarded || localStorage.getItem("venue_onboarded") === "1"; } catch {}
  if (!demoMode && !(payload.fuelio?.vehicles || []).length && !alreadyOnboarded && !isOverlayOpen("onboardingModal")) {
    openOverlay("onboardingModal", { focusEl: $("closeOnboardingBtn"), onClose: dismissOnboarding });
  }
  const passOn = Boolean(payload.app_meta?.passcode_enabled) && !demoMode;
  $("drawerSignOutBtn")?.classList.toggle("hidden", !passOn);
  $("signOutBtn")?.classList.toggle("hidden", !passOn);
  $("revokeAllBtn")?.classList.toggle("hidden", !passOn);
}

async function fetchDashboard(userInitiated = false, periodic = false, selection = null) {
  if (pendingSelection && !selection) return;
  if (periodic && dashboardAbort) return;
  if (demoMode || document.hidden || !navigator.onLine) return;
  if (dashboardAbort) dashboardAbort.abort();
  const controller = new AbortController();
  dashboardAbort = controller;
  const timeout = setTimeout(() => controller.abort(), 55000);
  const seq = ++dashboardSeq;
  const target = selection || {vehicle:state.vehicleId, period:state.period};
  const qs = new URLSearchParams({limit:"300", period:target.period});
  if (target.vehicle) qs.set("vehicle_id",target.vehicle);
  if (state.yirYear) qs.set("yir_year", state.yirYear);
  try {
    const r = await fetch(`/api/dashboard?${qs.toString()}`, { signal: dashboardAbort.signal });
    if (r.status === 401 && !demoMode) {
      forgetPack();
      window.location.href = "/login";
      return;
    }
    if (seq === dashboardSeq && !demoMode) dashboardSyncError(!r.ok);
    if (!r.ok || seq !== dashboardSeq || demoMode) {
      if (!r.ok && userInitiated) showToast(`Failed to refresh dashboard (HTTP ${r.status}).`, "warning");
      return;
    }
    const data = await r.json();
    if (seq !== dashboardSeq || demoMode) return;
    if ((target.vehicle && String(data.active_vehicle_id) !== String(target.vehicle)) ||
        data.active_period !== target.period) throw Error("Dashboard selection changed");
    if (selection) {
      if (state.vehicleId !== target.vehicle) {
        state.calcSeeded = false;
        clearSelectedTrip();
        resetCostForm();
        resetDocForm();
        resetReminderForm();
        resetFavStationForm();
        state.timelineOffset = 0;
        lastOsmResults = [];
        lastOsmRouteCoords = [];
        $("osmResultsBox")?.classList.add("hidden");
      }
      state.period = target.period;
      localStorage.setItem("venue_period", state.period);
      pendingSelection = null;
    }
    applyDashboard(data, true);
  } catch (err) {
    if (seq === dashboardSeq && !demoMode) dashboardSyncError(true);
    if (err?.name !== "AbortError") {
      console.warn("Dashboard refresh skipped:", err);
      if (userInitiated) showToast("Network error while loading dashboard.", "danger");
    } else if (userInitiated && dashboardAbort === controller) {
      showToast("Dashboard timed out. Try again.", "warning");
    }
  } finally {
    clearTimeout(timeout);
    if (dashboardAbort === controller) {
      dashboardAbort = null;
      if (selection) {
        pendingSelection = null;
        $("vehicleSelect").value = state.vehicleId;
        $("homePeriodSelect").value = state.period;
        $("tab-overview").removeAttribute("aria-busy");
        updateCountdowns();
      }
    }
  }
}

function requestWakeConfirm(refreshMaint = false) {
  if (demoMode) return showToast("Exit Demo Mode to wake your real vehicle.", "info");
  if (wakeBlocked()) return;
  wakeOrigin = document.activeElement;
  pendingWakeRefreshMaint = refreshMaint;
  const d = state.data;
  const ws = getWakeSafety();
  const battery = d.latest?.battery_12v_pct;
  const attempts = d.poller?.wake_attempts_24h;
  const primary = d.fuelio.vehicles[0];
  $("wakeLastMeta").textContent = [
    "Connected vehicle   " + (primary?.name || primary?.model || "Bluelink"),
    `12V battery   ${battery == null ? "Unknown" : battery + "%"} (hard floor ${ws.minPct}%)`,
    `Vehicle reading   ${relativeAge(d.latest?.vehicle_time)}`,
    `Last attempt   ${d.poller?.last_attempt ? relativeAge(d.poller.last_attempt) : "None recorded"}`,
    `Daily budget   ${ws.budgetRem} / ${ws.budget} left (${attempts ?? 0} used in 24h)`,
    `Cooldown   ${d.settings.force_cooldown_s} seconds`,
  ].join("\n");
  const notice = $("wakeSafetyNotice");
  if (notice) {
    if (ws.lowBlocked) {
      notice.textContent = `Wake blocked: 12V battery is at ${ws.pct}% (below the ${ws.minPct}% hard floor). Drive or charge the battery first; cached Refresh stays available.`;
      notice.className = "card-subtle p-2.5 text-[11px] text-danger font-medium";
    } else if (ws.budgetExhausted) {
      notice.textContent = `Daily wake budget reached (${ws.budget}/24h) to protect the 12V battery. Cached Refresh stays available.`;
      notice.className = "card-subtle p-2.5 text-[11px] text-warn font-medium";
    } else if (ws.needsOverride) {
      notice.textContent = ws.state === "missing"
        ? "12V battery reading is missing. Check the override box below to wake anyway, or use cached Refresh."
        : `12V battery reading is stale (>${ws.maxStaleH}h old${ws.pct != null ? `, last known ${ws.pct}%` : ""}). Check the override box below to wake anyway.`;
      notice.className = "card-subtle p-2.5 text-[11px] text-warn";
    } else {
      notice.className = "hidden card-subtle p-2.5 text-[11px]";
      notice.textContent = "";
    }
  }
  const ovrWrap = $("wakeStaleOverrideWrap");
  const ovrChk = $("wakeStaleOverrideChk");
  if (ovrChk) ovrChk.checked = false;
  if (ovrWrap) ovrWrap.classList.toggle("hidden", ws.lowBlocked || ws.budgetExhausted || !ws.needsOverride);
  syncWakeProceedState();
  void closeOverlay("moreDrawer", { force: true, silent: true });
  openOverlay("wakeConfirmModal", {
    origin: wakeOrigin,
    focusEl: $("wakeConfirmCancelBtn"),
    onEscape: closeWake,
    onBackdrop: closeWake,
  });
}

function closeWake() {
  void closeOverlay("wakeConfirmModal", { force: true, silent: true });
  const target = wakeOrigin?.offsetWidth && !wakeOrigin.disabled ? wakeOrigin : $("mobileMoreBtn");
  target?.focus();
}

function dismissOnboarding() {
  onboardingDismissedThisSession = true;
  try { localStorage.setItem("venue_onboarded", "1"); } catch {}
}

function openSettingsModal(opts = {}) {
  const s = state.data?.settings; if (!s) return;
  $("setParkedInt").value = s.parked_interval_s ?? 180;
  $("setDrivingInt").value = s.driving_interval_s; $("setIdleInt").value = s.idle_interval_s; $("setSleepInt").value = s.sleep_interval_s;
  $("setForceCooldown").value = s.force_cooldown_s; $("setTankCap").value = s.tank_capacity_l; $("setJourneyGap").value = s.journey_gap_min;
  $("setRefuelJump").value = s.refuel_jump_pct; $("setLow12v").value = s.low_12v_alert_pct; $("setDustAlert").value = s.high_dust_alert;
  $("setBudget").value = s.monthly_budget_inr; $("setWorkRate").value = s.reimburse_rate_per_km; $("setMergeStop").value = s.merge_stop_gap_min;
  if ($("setTrackWork")) $("setTrackWork").checked = Boolean(s.track_business_mileage);
  if ($("setQuietHours")) $("setQuietHours").checked = s.notify_quiet_hours !== false;
  // Reset defaultValue/defaultChecked baseline so dirty indicator tracks user edits only
  Array.from($("settingsForm").elements).forEach((el) => {
    if (el.type === "checkbox" || el.type === "radio") el.defaultChecked = el.checked;
    else if (el.defaultValue != null && "value" in el) el.defaultValue = el.value;
  });
  const meta = state.data?.app_meta || {};
  const ch = meta.notifier_channels || {};
  const activeChannels = [
    ch.telegram ? "Telegram" : null,
    ch.webhook ? `Webhook (${ch.webhook_kind || "generic"})` : null,
    ch.expo_push ? "Expo Push" : null,
  ].filter(Boolean);
  const ns = $("setNotifyStatus");
  if (ns) {
    ns.textContent = meta.notifier_configured
      ? `Push alerts: ${activeChannels.length ? activeChannels.join(", ") : "Active"}`
      : "Push alerts: Off (env unset)";
    ns.className = `badge ${meta.notifier_configured ? "badge-ok" : ""}`;
  }
  const ncb = $("notifyChannelBadges");
  if (ncb) {
    ncb.innerHTML = [
      `<span class="badge ${ch.telegram ? "badge-ok" : ""}">Telegram: ${ch.telegram ? "On" : "Off"}</span>`,
      `<span class="badge ${ch.webhook ? "badge-ok" : ""}">${esc(ch.webhook ? `Webhook (${ch.webhook_kind || "generic"})` : "Webhook")}: ${ch.webhook ? "On" : "Off"}</span>`,
      `<span class="badge ${ch.expo_push ? "badge-ok" : ""}">Expo Push: ${ch.expo_push ? "On" : "Off"}</span>`,
    ].join("");
  }
  const bnb = $("enableBrowserNotifyBtn");
  if (bnb) {
    const supported = typeof window !== "undefined" && "Notification" in window;
    if (!supported) {
      bnb.disabled = true;
      bnb.textContent = "Browser Alerts N/A";
    } else if (Notification.permission === "granted") {
      bnb.textContent = "Browser Alerts: On";
      bnb.classList.add("badge-ok");
    } else if (Notification.permission === "denied") {
      bnb.textContent = "Browser Alerts: Blocked";
    } else {
      bnb.textContent = "Enable Browser Alerts";
    }
  }
  const ntr = $("notifyTestResult");
  if (ntr) { ntr.classList.add("hidden"); ntr.textContent = ""; }
  const bs = $("setBackupCopyStatus");
  if (bs) {
    bs.textContent = meta.backup_copy_configured ? "Off-machine backup: Active" : "Off-machine backup: Off (env unset)";
    bs.className = `badge ${meta.backup_copy_configured ? "badge-ok" : ""}`;
  }
  const canSignOut = Boolean(meta.passcode_enabled) && !demoMode;
  $("signOutBtn")?.classList.toggle("hidden", !canSignOut);
  $("revokeAllBtn")?.classList.toggle("hidden", !canSignOut);
  renderVehicleSwatches();
  switchSettingsTab(opts?.tab || "sync");
  updateSettingsDirty();
  openOverlay("settingsModal", { focusEl: $("closeSettingsBtn"), dirtyForms: ["settingsForm"] });
}

async function triggerPoll(force = false, refreshMaint = false, overrideStale12v = false) {
  if (demoMode || pollRequest || !connectedVehicle()) return;
  const generation = sessionGeneration;
  const controller = new AbortController();
  if (force && wakeBlocked()) return;
  pollRequest = controller;
  updateCountdowns();
  const timeout = setTimeout(() => controller.abort(), 55000);
  const btn = force ? $("forceWakeBtn") : $("refreshCachedBtn");
  if (btn) btn.disabled = true;
  if (!force) $("refreshCachedIcon")?.classList.add("spin");
  const bodyObj = { force, refresh_maintenance: refreshMaint };
  if (force && overrideStale12v) bodyObj.override_stale_12v = true;
  try {
    const r = await fetch("/api/poll", { signal: controller.signal, method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(bodyObj) });
    if (r.status === 401 && !demoMode) {
      forgetPack();
      window.location.href = "/login";
      return;
    }
    const j = await r.json().catch(() => ({}));
    if (generation !== sessionGeneration || demoMode) return;
    // Server-side pre-provider policy blocks (12V floor, stale override, budget, cooldown) never call the car.
    const preProviderBlock = Boolean(j.result?.blocked_reason || j.result?.cooldown_remaining_s);
    if (force && !j.result?.ok && !preProviderBlock) wakeUncertain = true;
    if (j.result?.ok && j.dashboard) wakeUncertain = false;
    if (j.dashboard) applyDashboard(j.dashboard);
    if (j.result?.skipped) {
      showToast(j.result.reason || "Auto-poll is paused.", "info");
    } else {
      const gd = j.result?.gps_diag;
      const parkFailed = gd?.park_status && gd.park_status !== "ok";
      const result = j.result;
      const headline = result?.inserted ? "New vehicle reading" :
        result?.location_inserted && gd?.selected !== "previous" ? "Location updated" :
        gd?.async_ack ? "Status requested · cache unchanged" : "Cloud cache unchanged";
      const fix = gd?.fix_time ? `Last vehicle fix · ${gd.fix_time} IST` : "No dated vehicle fix";
      const gpsHint = gd ? ` · ${parkFailed ? "Parking lookup unavailable · " : ""}${fix}` : "";
      const updated = result?.inserted || (result?.location_inserted && gd?.selected !== "previous");
      showToast(
        r.ok && result?.ok ? headline + gpsHint : (result?.error || j.error || `Refresh failed (HTTP ${r.status}).`),
        !r.ok || !result?.ok || parkFailed ? "warning" : updated ? "success" : "info"
      );
    }
  } catch {
    if (force) wakeUncertain = true;
    if (generation === sessionGeneration) showToast(force ? "Wake outcome unknown. Check saved status before retrying." : "Cloud sync unavailable.", "danger");
  } finally {
    clearTimeout(timeout);
    pollRequest = null;
    updateCountdowns();
    $("refreshCachedIcon")?.classList.remove("spin");
  }
}

function wireEvents() {
  // Sidebar collapse / narrow-screen expand toggle + drag-resize
  const SIDEBAR_DEFAULT_W = 260;
  const SIDEBAR_MIN_W = 200;
  const SIDEBAR_MAX_W = 420;
  const applySidebarWidth = (px, persist = false) => {
    const w = Math.max(SIDEBAR_MIN_W, Math.min(SIDEBAR_MAX_W, Math.round(Number(px) || SIDEBAR_DEFAULT_W)));
    document.documentElement.style.setProperty("--sidebar-w", `${w}px`);
    $("sidebarResizer")?.setAttribute("aria-valuenow", String(w));
    if (persist) {
      try { localStorage.setItem("venue_sidebar_w", String(w)); } catch {}
    }
    return w;
  };
  const savedW = Number(localStorage.getItem("venue_sidebar_w") || 0);
  if (savedW >= SIDEBAR_MIN_W && savedW <= SIDEBAR_MAX_W) applySidebarWidth(savedW, false);
  const syncSidebarBtn = () => {
    const nav = $("sideNav"), btn = $("sidebarCollapseBtn");
    if (!nav || !btn) return;
    const isNarrow = window.innerWidth <= 1120;
    const isCollapsed = isNarrow ? !nav.classList.contains("expanded") : nav.classList.contains("collapsed");
    btn.title = isCollapsed ? "Expand sidebar" : "Collapse sidebar";
    btn.setAttribute("aria-label", btn.title);
    btn.setAttribute("aria-expanded", String(!isCollapsed));
    $("sidebarResizer")?.classList.toggle("is-hidden", isNarrow || nav.classList.contains("collapsed"));
  };
  if (localStorage.getItem("venue_sidebar_collapsed") === "1" && window.innerWidth > 1120) {
    $("sideNav")?.classList.add("collapsed");
  }
  syncSidebarBtn();
  const resizer = $("sidebarResizer");
  if (resizer) {
    let dragging = false;
    resizer.addEventListener("pointerdown", (e) => {
      if (window.innerWidth <= 1120 || $("sideNav")?.classList.contains("collapsed")) return;
      dragging = true;
      document.body.classList.add("sidebar-resizing");
      try { resizer.setPointerCapture(e.pointerId); } catch {}
      e.preventDefault();
    });
    resizer.addEventListener("pointermove", (e) => {
      if (!dragging) return;
      applySidebarWidth(e.clientX, false);
    });
    const endDrag = (e) => {
      if (!dragging) return;
      dragging = false;
      document.body.classList.remove("sidebar-resizing");
      try { resizer.releasePointerCapture(e.pointerId); } catch {}
      const cur = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--sidebar-w")) || SIDEBAR_DEFAULT_W;
      applySidebarWidth(cur, true);
      ["overview", "fuel", "stations", "journey"].forEach((k) => invalidateMap(k));
    };
    resizer.addEventListener("pointerup", endDrag);
    resizer.addEventListener("pointercancel", endDrag);
    resizer.addEventListener("dblclick", () => {
      applySidebarWidth(SIDEBAR_DEFAULT_W, true);
      ["overview", "fuel", "stations", "journey"].forEach((k) => invalidateMap(k));
    });
    resizer.addEventListener("keydown", (e) => {
      if (window.innerWidth <= 1120 || $("sideNav")?.classList.contains("collapsed")) return;
      const cur = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--sidebar-w")) || SIDEBAR_DEFAULT_W;
      let next = null;
      if (e.key === "ArrowLeft") next = cur - 16;
      else if (e.key === "ArrowRight") next = cur + 16;
      else if (e.key === "Home") next = SIDEBAR_MIN_W;
      else if (e.key === "End") next = SIDEBAR_MAX_W;
      if (next !== null) {
        e.preventDefault();
        applySidebarWidth(next, true);
        ["overview", "fuel", "stations", "journey"].forEach((k) => invalidateMap(k));
      }
    });
  }
  $("sidebarCollapseBtn")?.addEventListener("click", () => {
    const nav = $("sideNav");
    if (!nav) return;
    if (window.innerWidth <= 1120) {
      nav.classList.toggle("expanded");
    } else {
      nav.classList.toggle("collapsed");
      localStorage.setItem("venue_sidebar_collapsed", nav.classList.contains("collapsed") ? "1" : "0");
    }
    syncSidebarBtn();
    setTimeout(() => { ["overview", "fuel", "stations", "journey"].forEach((k) => invalidateMap(k)); }, 240);
  });
  window.addEventListener("resize", () => {
    if (window.innerWidth > 1120) $("sideNav")?.classList.remove("expanded");
    syncSidebarBtn();
  });

  // Freshness popover (shared by desktop pill and mobile sync strip)
  const closeFreshness = () => {
    const pop = $("freshnessPopover");
    if (!pop) return;
    pop.classList.add("hidden");
    pop.classList.remove("is-mobile-open");
    $("freshnessTrigger")?.setAttribute("aria-expanded", "false");
    $("mobileSync")?.setAttribute("aria-expanded", "false");
  };
  const toggleFreshness = (e, fromMobile) => {
    e.stopPropagation();
    const pop = $("freshnessPopover");
    if (!pop) return;
    const willOpen = pop.classList.contains("hidden");
    if (!willOpen) { closeFreshness(); return; }
    pop.classList.toggle("is-mobile-open", fromMobile);
    if (!fromMobile && $("freshnessTrigger")) {
      const hdr = $("freshnessTrigger").closest(".cmd-bar");
      if (hdr) {
        const left = Math.max(12, $("freshnessTrigger").getBoundingClientRect().left - hdr.getBoundingClientRect().left);
        pop.style.left = `${left}px`;
      }
    } else {
      pop.style.left = "";
    }
    pop.classList.remove("hidden");
    $("freshnessTrigger")?.setAttribute("aria-expanded", String(!fromMobile));
    $("mobileSync")?.setAttribute("aria-expanded", String(fromMobile));
  };
  $("freshnessTrigger")?.addEventListener("click", (e) => toggleFreshness(e, false));
  $("mobileSync")?.addEventListener("click", (e) => toggleFreshness(e, true));
  document.addEventListener("click", (e) => {
    const pop = $("freshnessPopover");
    if (pop && !pop.classList.contains("hidden") && !pop.contains(e.target) && !$("freshnessTrigger")?.contains(e.target) && !$("mobileSync")?.contains(e.target)) {
      closeFreshness();
    }
  });
  // Copy coords button inside Leaflet marker popups
  document.addEventListener("click", async (e) => {
    const copyBtn = e.target.closest("[data-copy-coords]");
    if (!copyBtn || isPrivacyMode()) return;
    try {
      await navigator.clipboard.writeText(copyBtn.dataset.copyCoords);
      showToast("Coordinates copied.", "success");
    } catch {
      showToast("Copy unavailable — long-press coordinates.", "info");
    }
  });

  // Home layout toggles (Compact / Map First), Map controls & inline Pin Pillar
  const syncHomeLayout = () => {
    const ov = $("tab-overview");
    if (!ov) return;
    let mapFirst = false, compact = false;
    try {
      mapFirst = localStorage.getItem("venue_home_map_first") === "1";
      compact = localStorage.getItem("venue_home_compact") === "1";
    } catch {}
    ov.classList.toggle("home-map-first", mapFirst);
    ov.classList.toggle("home-compact", compact);
    $("homeMapFirstBtn")?.classList.toggle("is-active", mapFirst);
    $("homeMapFirstBtn")?.setAttribute("aria-pressed", String(mapFirst));
    $("homeCompactBtn")?.classList.toggle("is-active", compact);
    $("homeCompactBtn")?.setAttribute("aria-pressed", String(compact));
  };
  syncHomeLayout();
  $("homeMapFirstBtn")?.addEventListener("click", () => {
    let next = false;
    try { next = localStorage.getItem("venue_home_map_first") !== "1"; localStorage.setItem("venue_home_map_first", next ? "1" : "0"); } catch {}
    syncHomeLayout();
    invalidateMap("overview");
  });
  $("homeCompactBtn")?.addEventListener("click", () => {
    let next = false;
    try { next = localStorage.getItem("venue_home_compact") !== "1"; localStorage.setItem("venue_home_compact", next ? "1" : "0"); } catch {}
    syncHomeLayout();
  });
  $("mainChartJumpAllBtn")?.addEventListener("click", () => {
    $("chartRangeSelect").value = "all";
    renderMainChart();
  });
  $("overviewMapRecenterBtn")?.addEventListener("click", () => recenterMap("overview"));
  $("liveLocateBtn")?.addEventListener("click", openLocateConfirm);
  $("locateStaleOverrideChk")?.addEventListener("change", syncLocateProceedState);
  $("locateConfirmCancelBtn")?.addEventListener("click", () => void closeOverlay("locateConfirmModal", { force: true }));
  $("locateConfirmProceedBtn")?.addEventListener("click", () => {
    if (!$("locateConfirmProceedBtn")?.disabled) void triggerLiveLocate();
  });
  $("overviewMapExpandBtn")?.addEventListener("click", () => {
    if (isPrivacyMode()) return showToast("Turn off Privacy Mode to expand map.", "info");
    if (!onlineMaps()) return switchTab("features");
    openOverlay("overviewMapFullModal", { focusEl: $("closeOverviewMapFullBtn") });
    const d = state.data || {}, latest = d.latest;
    const mapPts = (d.recent_points && d.recent_points.length)
      ? d.recent_points
      : (latest?.lat != null && latest?.lon != null && latest?.location_time
        ? [{ lat: latest.lat, lon: latest.lon, location_time: latest.location_time, point_source: latest.location_source || "vehicle" }]
        : []);
    setTimeout(() => renderOverviewMap(mapPts, { mapKey: "overviewFull", elId: "overviewMapFull" }), 80);
  });
  $("closeOverviewMapFullBtn")?.addEventListener("click", () => void closeOverlay("overviewMapFullModal", { force: true }));
  $("quickPinPillarBtn")?.addEventListener("click", async () => {
    if (demoMode) return showToast("Exit Demo Mode to save a parking note.", "info");
    if (isPrivacyMode()) return showToast("Exit Privacy Mode to edit parking note.", "info");
    const cur = state.data?.parking_note?.pillar || "";
    const pillar = await promptDialog({
      title: "Pin Parking Floor / Pillar",
      label: "Floor, zone or pillar",
      defaultValue: cur,
      placeholder: "e.g. B2 · Pillar C14",
      confirmText: "Save Spot",
    });
    if (pillar === null) return;
    try {
      const r = await fetch("/api/parking-note", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pillar: pillar.trim(), note: state.data?.parking_note?.note || "" }),
      });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) { applyDashboard(j.dashboard); showToast("Parking spot pinned.", "success"); }
      else showToast(j.error || "Could not save parking note.", "warning");
    } catch {
      showToast("Network error while saving parking spot.", "danger");
    }
  });

  // OS-aware shortcut hints & overlay shell
  wireOverlayShell();
  const kbdText = cmdShortcutLabel();
  if ($("cmdKbdHint")) $("cmdKbdHint").textContent = kbdText;
  if ($("shortcutCmdKbd")) $("shortcutCmdKbd").textContent = kbdText;
  $("openShortcutsBtn")?.addEventListener("click", openShortcutSheet);
  $("closeShortcutModalBtn")?.addEventListener("click", () => void closeOverlay("shortcutModal", { force: true }));
  $("popoverRefreshBtn")?.addEventListener("click", () => {
    $("freshnessPopover")?.classList.add("hidden");
    $("freshnessPopover")?.classList.remove("is-mobile-open");
    $("freshnessTrigger")?.setAttribute("aria-expanded", "false");
    $("mobileSync")?.setAttribute("aria-expanded", "false");
    if (demoMode) return showToast("Exit Demo Mode to refresh live data.", "info");
    void triggerPoll(false, false);
  });

  // Mobile Quick-Action '+' FAB
  $("mobileQuickFab")?.addEventListener("click", (e) => {
    e.stopPropagation();
    const menu = $("mobileFabMenu");
    if (!menu) return;
    setFabScrollHidden(false);
    const willOpen = menu.classList.contains("hidden");
    menu.classList.toggle("hidden", !willOpen);
    $("mobileQuickFab").setAttribute("aria-expanded", String(willOpen));
  });
  let lastFabScrollY = window.scrollY || 0;
  window.addEventListener("scroll", () => {
    const curY = window.scrollY || 0;
    const menuOpen = !$("mobileFabMenu")?.classList.contains("hidden");
    const nearTop = curY <= 80;
    const nearBottom = curY + window.innerHeight >= document.documentElement.scrollHeight - 60;
    if (menuOpen || nearTop || nearBottom || curY - lastFabScrollY < -6) {
      setFabScrollHidden(false);
    } else if (curY - lastFabScrollY > 10) {
      setFabScrollHidden(true);
    }
    lastFabScrollY = curY;
  }, { passive: true });
  document.querySelectorAll("[data-fab-action]").forEach((btn) => {
    btn.addEventListener("click", () => {
      closeFabMenu();
      const act = btn.dataset.fabAction;
      if (act === "fuel") openRefuelModal(null, false);
      else if (act === "trip") openAddTripModal();
      else if (act === "cost") { switchTab("costs"); setTimeout(() => $("costTitle")?.focus(), 100); }
      else if (act === "tyre") { switchTab("vault"); setTimeout(() => $("tyreFlPsi")?.focus(), 100); }
    });
  });
  document.addEventListener("click", (e) => {
    if (!$("mobileFabMenu")?.classList.contains("hidden") && !e.target.closest(".mob-fab-wrap")) {
      closeFabMenu();
    }
  });

  // Mobile More Drawer
  $("mobileMoreBtn")?.addEventListener("click", () => openOverlay("moreDrawer", { triggerEl: $("mobileMoreBtn"), focusEl: $("closeMoreDrawerBtn") }));
  $("closeMoreDrawerBtn")?.addEventListener("click", () => void closeOverlay("moreDrawer", { force: true }));
  $("drawerSearchBtn")?.addEventListener("click", () => void closeOverlay("moreDrawer", { force: true, silent: true }).then(openCmd));
  $("drawerPrivacyBtn")?.addEventListener("click", () => togglePrivacy());
  $("drawerThemeBtn")?.addEventListener("click", () => {
    cycleTheme();
    syncDrawerQuickState();
    showToast("Theme updated.", "info");
  });
  $("drawerInstallBtn")?.addEventListener("click", () => {
    void closeOverlay("moreDrawer", { force: true, silent: true }).then(() => {
      if ($("pwaInstallBtn") && !$("pwaInstallBtn").classList.contains("hidden")) $("pwaInstallBtn").click();
      else $("installDialog")?.showModal();
    });
  });
  document.querySelectorAll("[data-drawer-tab]").forEach((b) => b.onclick = () => switchTab(b.dataset.drawerTab));
  $("drawerWakeBtn")?.addEventListener("click", () => requestWakeConfirm(false));
  $("drawerSetupBtn")?.addEventListener("click", () => void closeOverlay("moreDrawer", { force: true, silent: true }).then(() => openOverlay("onboardingModal", { focusEl: $("closeOnboardingBtn"), onClose: dismissOnboarding })));
  $("drawerTrashBtn")?.addEventListener("click", () => void closeOverlay("moreDrawer", { force: true, silent: true }).then(() => openTrash()));
  const doSignOut = () => signOut().catch(() => showToast("Unable to lock this device. Close all tabs.", "danger"));
  $("signOutBtn")?.addEventListener("click", doSignOut);
  $("drawerSignOutBtn")?.addEventListener("click", doSignOut);
  $("revokeAllBtn")?.addEventListener("click", async () => {
    if (demoMode) return;
    if (!await confirmDialog({ title: "Revoke all devices?", body: "Sign out this browser and revoke all mobile/tablet tokens? Every device will need to sign in again.", confirmText: "Revoke All", destructive: true })) return;
    try {
      if (!await confirmQueueRemoval()) return;
    } catch {
      showToast("Could not check unsynced changes. Try again before revoking.", "warning");
      return;
    }
    try {
      const response = await fetch("/api/auth/revoke-all", {method:"POST",redirect:"error"});
      if (!response.ok) throw Error();
      localStorage.setItem("hub-signout", String(Date.now()));
      localStorage.removeItem("hub-last-sync");
      await Promise.allSettled([forgetPack(),clearQueue()]);
      location.replace("/login");
    } catch {
      showToast("Could not confirm revocation. Check your connection and try again.", "danger");
    }
  });

  // Wake confirmation modal
  $("wakeStaleOverrideChk")?.addEventListener("change", syncWakeProceedState);
  $("wakeConfirmCancelBtn").addEventListener("click", closeWake);
  $("wakeConfirmProceedBtn").addEventListener("click", () => {
    if (wakeConfirmBlocked() || $("wakeConfirmModal").classList.contains("hidden")) return;
    const ovr = Boolean($("wakeStaleOverrideChk")?.checked);
    closeWake();
    triggerPoll(true, pendingWakeRefreshMaint, ovr);
  });

  document.querySelectorAll("[data-tab]").forEach((b) => b.onclick = () => switchTab(b.dataset.tab));
  document.querySelectorAll("[data-goto]").forEach((b) => b.onclick = () => switchTab(b.dataset.goto));
  document.querySelectorAll("[data-goto-el]").forEach((b) => b.onclick = () => {
    const [tab, elId] = String(b.dataset.gotoEl || "").split(":");
    if (tab) switchTab(tab);
    setTimeout(() => $(elId)?.scrollIntoView({ behavior: "smooth", block: "center" }), 120);
  });
  document.querySelectorAll("[data-goto-sub]").forEach((b) => b.onclick = () => { const [t, s] = b.dataset.gotoSub.split(":"); switchTab(t); if (t === "fuel") switchFuelSub(s); });
  document.querySelectorAll("[data-fuel-sub]").forEach((b) => b.onclick = () => switchFuelSub(b.dataset.fuelSub));
  document.querySelectorAll("[data-trip-sub]").forEach((b) => b.onclick = () => switchTripSub(b.dataset.tripSub));

  $("statusBannerClose").onclick = () => {
    dismissedErrorMsg = state.data?.poller?.last_error || "";
    hideBanner();
  };
  $("themeToggleBtn").onclick = () => {
    cycleTheme();
    if (state.data?.feature_flags?.geo_resilience === true) {
      clearLocationMaps();
      redrawLocal();
      if (state.selectedTrip) loadTripDetail(state.selectedTrip.id, state.selectedTrip.source);
    }
    if (state.activeTab === "journeys" && state.activeTripSub === "monthly") renderMonthlyTripsChart();
    showToast(`Theme updated.`, "info");
  };
  const togglePrivacy = () => {
    const next = !isPrivacyMode();
    setPrivacyMode(next);
    clearSelectedTrip();
    $("tripSearchInput").value = "";
    closeQueue();
    if (next) { forgetPack(); clearParkGeoCache(); abortFeaturesRequests(); abortStationSearch(); abortTimelineRequest(); clearPrivacyFeatureOutputs(); }
    $("homePreview").close();
    clearLocationMaps();
    currentRoutePoints = [];
    currentRouteMetaPts = [];
    $("playbackBar").classList.add("hidden");
    $("journeyExportLinks").classList.add("hidden");
    $("journeySnapshotsWrap").classList.add("hidden");
    $("osmResultsBox").classList.add("hidden");
    lastOsmResults = [];
    lastOsmRouteCoords = [];
    if (next) {
      $("journeyNotesInput").value = "";
      $("journeyNotesInput").placeholder = "Hidden in privacy mode";
      $("saveJourneyMetaBtn").disabled = true;
    } else if (currentTripDetail) {
      $("journeyLabelInput").value = currentTripDetail.label || currentTripDetail.title || "";
      $("journeyNotesInput").value = currentTripDetail.notes || "";
      $("journeyNotesInput").placeholder = "Trip notes…";
      $("saveJourneyMetaBtn").disabled = false;
    }
    syncPrivacyUI();
    redrawLocal();
    if (!next && state.selectedTrip) loadTripDetail(state.selectedTrip.id, state.selectedTrip.source);
    showToast(next ? "Privacy Mode ON — plates, GPS & stations masked." : "Privacy Mode OFF.", next ? "info" : "success");
  };
  window.addEventListener("storage", event => {
    if (event.key === "venue_privacy") {
      clearSelectedTrip();
      $("tripSearchInput").value = "";
      closeQueue();
      abortFeaturesRequests();
      abortStationSearch();
      abortTimelineRequest();
      clearPrivacyFeatureOutputs();
      $("homePreview").close();
      clearLocationMaps();
      currentRoutePoints = [];
      currentRouteMetaPts = [];
      for (const id of ["playbackBar", "journeyExportLinks", "journeySnapshotsWrap", "osmResultsBox"]) $(id).classList.add("hidden");
      syncPrivacyUI();
      redrawLocal();
    }
  });
  for (const id of ["quickParkMapsBtn", "smParkMapLink"]) {
    $(id).onclick = async event => {
      const pin = state.data?.smart?.parking;
      if (isPrivacyMode() || !pin || demoMode) { event.preventDefault(); return; }
      if (stalePin(pin)) {
        event.preventDefault();
        const href = $(id).getAttribute("href");
        const ok = await confirmDialog({
          title: "Open unconfirmed location?",
          body: `Vehicle location is unconfirmed. Last observed ${pin.location_time || "at an unknown time"} IST. Open this saved pin in Maps?`,
          confirmText: "Open Maps",
        });
        if (ok && href) window.open(href, "_blank", "noopener");
      }
    };
  }
  $("privacyToggleBtn").onclick = togglePrivacy;
  $("disablePrivacyQuickBtn")?.addEventListener("click", togglePrivacy);

  $("exitDemoBtn").onclick = exitDemoMode;
  $("openOnboardingBtn").onclick = () => openOverlay("onboardingModal", { focusEl: $("closeOnboardingBtn"), onClose: dismissOnboarding });
  $("closeOnboardingBtn").onclick = () => void closeOverlay("onboardingModal", { force: true });
  $("onboardDemoBtn").onclick = enterDemoMode;
  $("onboardVehicleBtn").onclick = () => {
    dismissOnboarding();
    void closeOverlay("onboardingModal", { force: true, silent: true }).then(() => {
      switchTab("health");
      resetVehicleModal();
    });
  };
  $("onboardFuelioBtn").onclick = () => { dismissOnboarding(); void closeOverlay("onboardingModal", { force: true, silent: true }).then(() => switchTab("reports")); };
  $("copyBluelinkEnvBtn")?.addEventListener("click", async () => {
    const txt = $("onboardEnvSnippet")?.textContent || "";
    try {
      await navigator.clipboard.writeText(txt);
      showToast("Env template copied.", "success");
    } catch {
      showToast("Select and copy the env lines manually.", "info");
    }
  });
  $("onboardPrivacyBtn").onclick = togglePrivacy;
  $("onboardGuideBtn")?.addEventListener("click", () => { dismissOnboarding(); void closeOverlay("onboardingModal", { force: true, silent: true }).then(() => switchTab("guide")); });

  $("refreshCachedBtn").onclick = () => { if (demoMode) return showToast("Exit Demo Mode to refresh live data.", "info"); triggerPoll(false, false); };
  $("forceWakeBtn").onclick = () => requestWakeConfirm(false);
  $("refreshMaintenanceBtn").onclick = () => { if (demoMode) return showToast("Exit Demo Mode to sync maintenance.", "info"); triggerPoll(false, true); };
  $("unitToggleBtn").onclick = () => {
    state.unit = state.unit === "metric" ? "imperial" : "metric";
    localStorage.setItem("venue_unit", state.unit);
    redrawLocal();
    showToast(`Units switched to ${state.unit === "imperial" ? "Imperial (mi / mpg / gal)" : "Metric (km / km/L / L)"}.`, "info");
  };
  $("drawerAutoBtn").onclick = $("autoPollToggleBtn").onclick = () => {
    const next = !state.data?.settings?.auto_poll_enabled;
    return savePollingSettings({ auto_poll_enabled: next }, next ? "Automatic sync enabled." : "Automatic sync paused.");
  };
  async function selectDashboard(vehicle, period) {
    // Leave the selector and forms bound to the last confirmed dashboard.
    $("vehicleSelect").value = state.vehicleId;
    $("homePeriodSelect").value = state.period;
    if (!state.data || !navigator.onLine || document.hidden || demoMode)
      return showToast("Reconnect to change the dashboard selection.", "info");
    const dirty = ["costForm","docForm","reminderForm","favStationForm","refuelForm","tripForm","vehicleForm","settingsForm"].some(isFormDirty);
    if (vehicle !== state.vehicleId && dirty &&
        !await confirmDialog({ title: "Switch vehicles?", body: "Unfinished form entries will be discarded when switching vehicles.", confirmText: "Switch & Discard", destructive: true })) return;
    if (!$("wakeConfirmModal").classList.contains("hidden")) closeWake();
    abortFeaturesRequests();
    abortStationSearch();
    abortTimelineRequest();
    pendingSelection = {vehicle,period};
    $("tab-overview").setAttribute("aria-busy","true");
    updateCountdowns();
    void fetchDashboard(true,false,pendingSelection);
  }
  $("vehicleSelect").onchange = e => selectDashboard(e.target.value,state.period);
  $("homePeriodSelect").onchange = e => selectDashboard(state.vehicleId,e.target.value);
  $("trendPriceTypeSelect").onchange = renderPriceTrendChart;
  $("chartMetricSelect").onchange = renderMainChart;
  $("chartRangeSelect").onchange = renderMainChart;
  $("fuelSearchInput").oninput = debounce(renderFuel, 180);
  document.querySelectorAll("[data-fuel-filter]").forEach((b) => b.onclick = () => {
    state.fuelFilter = b.dataset.fuelFilter;
    renderFuel();
  });
  $("tripSearchInput").oninput = debounce(renderTrips, 180);
  document.querySelectorAll("[data-trip-filter]").forEach((b) => b.onclick = () => {
    state.tripFilter = b.dataset.tripFilter;
    try { localStorage.setItem("venue_trip_filter", state.tripFilter); } catch {}
    renderTrips();
  });
  $("tripCmpPrevBtn")?.addEventListener("click", () => {
    if (!currentTripDetail) return;
    const curUid = currentTripDetail.uid || `${currentTripDetail.source || "bluelink"}:${currentTripDetail.id}`;
    const prev = findPrevCompareTrip(currentTripDetail);
    if (!prev) return showToast("No previous trip found to compare.", "info");
    switchTripSub("compare");
    if ($("cmpTripA")) $("cmpTripA").value = curUid;
    if ($("cmpTripB")) $("cmpTripB").value = prev.uid;
    $("runCompareBtn")?.click();
  });
  $("journeyExportGpx").onclick = (e) => {
    if ($("journeyExportGpx").getAttribute("aria-disabled") === "true") {
      e.preventDefault();
      showToast("No GPS breadcrumbs recorded for this drive.", "info");
    }
  };
  $("rptStart")?.addEventListener("change", () => {
    if ($("rptEnd")) $("rptEnd").min = $("rptStart").value || "";
    syncReportExportLinks();
  });
  $("rptEnd")?.addEventListener("change", syncReportExportLinks);
  $("snapshotSearchInput").oninput = debounce(() => { state.snapOffset = 0; loadSnapshotsPage(); }, 200);
  $("snapPrevBtn").onclick = () => { state.snapOffset = Math.max(0, state.snapOffset - 40); loadSnapshotsPage(); };
  $("snapNextBtn").onclick = () => { state.snapOffset += 40; loadSnapshotsPage(); };

  const syncTlLegend = (val) => {
    document.querySelectorAll("[data-tl-kind]").forEach((p) => {
      const act = p.dataset.tlKind === val;
      p.classList.toggle("is-active", act);
      p.setAttribute("aria-pressed", String(act));
    });
  };
  $("tlKindSelect").onchange = (e) => { state.timelineKind = e.target.value; state.timelineOffset = 0; syncTlLegend(e.target.value); refreshTimeline(); };
  document.querySelectorAll("[data-tl-kind]").forEach((p) => p.onclick = () => {
    $("tlKindSelect").value = p.dataset.tlKind;
    state.timelineKind = p.dataset.tlKind;
    state.timelineOffset = 0;
    syncTlLegend(p.dataset.tlKind);
    refreshTimeline();
  });
  let tlSearchTimer = null;
  $("tlClearFiltersBtn")?.addEventListener("click", () => { clearTimeout(tlSearchTimer); clearTimelineFilters(syncTlLegend); });
  $("tlSearchClearBtn")?.addEventListener("click", () => {
    clearTimeout(tlSearchTimer);
    if ($("tlSearchInput")) $("tlSearchInput").value = "";
    state.timelineOffset = 0;
    refreshTimeline();
    $("tlSearchInput")?.focus();
  });
  $("tlGroupSelect").onchange = (e) => { state.timelineGroup = e.target.value; state.timelineOffset = 0; refreshTimeline(); };
  $("tlSearchInput").oninput = () => {
    const hasQ = Boolean(($("tlSearchInput")?.value || "").trim());
    $("tlSearchClearBtn")?.classList.toggle("hidden", !hasQ);
    $("tlSearchKbd")?.classList.toggle("hidden", hasQ);
    clearTimeout(tlSearchTimer);
    tlSearchTimer = setTimeout(() => { state.timelineOffset = 0; refreshTimeline(); }, 200);
  };
  $("tlPrevBtn").onclick = () => { state.timelineOffset = Math.max(0, state.timelineOffset - 50); refreshTimeline(); $("tab-timeline")?.scrollIntoView?.({ behavior: "smooth", block: "start" }); };
  $("tlNextBtn").onclick = () => { state.timelineOffset += 50; refreshTimeline(); $("tab-timeline")?.scrollIntoView?.({ behavior: "smooth", block: "start" }); };

  $("tripBackToListBtn")?.addEventListener("click", () => {
    const selCard = document.querySelector(".trip-card.is-selected");
    if (selCard) selCard.focus({ preventScroll: true });
    $("tripsGroupedList").scrollTop = listScroll;
    if (resultScroll) window.scrollTo({ top: resultScroll, behavior: "smooth" });
    else $("tripsGroupedList")?.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  $("tripMapCenterBtn")?.addEventListener("click", () => recenterMap("journey"));
  $("tripClearPeriodBtn")?.addEventListener("click", () => { tripPeriodFilter = ""; renderTrips(); });
  $("tripCsvFilteredBtn")?.addEventListener("click", () => {
    if (demoMode) return;
    const rows = getFilteredTrips(state.data?.fuelio?.trips || []);
    if (!rows.length) return showToast("No trips to export.", "info");
    const priv = isPrivacyMode();
    const rate = Number(state.data?.settings?.reimburse_rate_per_km || 0);
    const hdr = ["start_time", "end_time", "title", "source", "category", "distance_km", "duration_min", "avg_speed_kmh", "trip_cost", "reimbursement_est"];
    const lines = [hdr.join(",")];
    for (const t of rows) {
      const cat = getTripCategoryName(t);
      const reimb = cat === "Work" && rate > 0 ? (Number(t.distance_km || 0) * rate).toFixed(2) : "";
      lines.push([
        csvSafeCell(t.start_time), csvSafeCell(t.end_time || ""),
        csvSafeCell(priv ? maskText(t.title || "") : (t.title || "")),
        csvSafeCell(t.source), csvSafeCell(cat),
        csvSafeCell(t.distance_km ?? ""), csvSafeCell(t.duration_min ?? ""),
        csvSafeCell(t.avg_speed_kmh ?? ""), csvSafeCell(t.trip_cost ?? ""),
        csvSafeCell(reimb),
      ].join(","));
    }
    const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "trip_log_filtered.csv";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast(`Exported ${rows.length} trip(s) with reimbursement column.`, "success");
  });
  document.querySelectorAll("[data-detail-cat]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!state.selectedTrip) return;
      const catName = btn.dataset.detailCat;
      if (state.selectedTrip.source === "bluelink") {
        setBluelinkTripCat(state.selectedTrip.id, catName);
        syncDetailCategoryButtons(catName);
        renderTrips();
        showToast(`Tagged as ${catName} (stored locally).`, "success");
        return;
      }
      if (demoMode) return showToast("Exit Demo Mode to edit trip categories.", "info");
      const catObj = (state.data?.fuelio?.trip_categories || []).find((c) => String(c.name || "").toLowerCase() === catName.toLowerCase());
      if (!catObj) return showToast(`Category "${catName}" not configured.`, "warning");
      try {
        const r = await fetch(`/api/journeys/${state.selectedTrip.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ source: state.selectedTrip.source, category_id: catObj.id }),
        });
        const j = await r.json().catch(() => ({}));
        if (r.ok && j.dashboard) {
          syncDetailCategoryButtons(catName);
          applyDashboard(j.dashboard);
          showToast(`Saved category: ${catName}.`, "success");
        } else showToast(j.error || "Could not update category.", "warning");
      } catch { showToast("Network error updating category.", "danger"); }
    });
  });

  const stepPlayback = (delta) => {
    if (!currentRoutePoints.length) return;
    stopPlayback();
    const cur = Number($("playSlider").value) || 0;
    const idx = Math.max(0, Math.min(currentRoutePoints.length - 1, cur + delta));
    $("playSlider").value = idx;
    setPlaybackIndex(currentRoutePoints, idx);
    $("playStatusLabel").textContent = formatPlaybackLabel(currentRoutePoints, idx, currentTripSnaps, currentRouteMetaPts);
    renderSpeedSparkline(idx);
  };
  $("playStepPrevBtn")?.addEventListener("click", () => stepPlayback(-1));
  $("playStepNextBtn")?.addEventListener("click", () => stepPlayback(1));
  $("playToggleBtn").onclick = () => togglePlayback(currentRoutePoints, $("playSlider"), $("playStatusLabel"), $("playToggleBtn"), currentTripSnaps, currentRouteMetaPts, Number($("playSpeedSelect")?.value || 1), renderSpeedSparkline);
  $("playSlider").oninput = (e) => {
    stopPlayback();
    const idx = Number(e.target.value) || 0;
    setPlaybackIndex(currentRoutePoints, idx);
    $("playStatusLabel").textContent = formatPlaybackLabel(currentRoutePoints, idx, currentTripSnaps, currentRouteMetaPts);
    renderSpeedSparkline(idx);
  };
  $("swapCompareBtn")?.addEventListener("click", () => {
    const a = $("cmpTripA").value;
    $("cmpTripA").value = $("cmpTripB").value;
    $("cmpTripB").value = a;
  });

  $("cmpTripA").onchange = $("cmpTripB").onchange = clearComparison;
  $("runCompareBtn").onclick = async () => {
    clearComparison();
    const generation = comparisonVersion;
    if (isPrivacyMode()) return showToast("Leave privacy mode before comparing trips.", "info");
    const a = $("cmpTripA").value, b = $("cmpTripB").value;
    if (!a || !b) return showToast("Select two trips to compare.", "warning");
    if (a === b) return showToast("Pick two different trips to compare.", "warning");
    const btn = $("runCompareBtn");
    btn.disabled = true;
    try {
      const r = demoMode ? {ok:true, json:async()=>({a:demoTrip(a),b:demoTrip(b)})} : await fetch(`/api/trips/compare?a=${encodeURIComponent(a)}&b=${encodeURIComponent(b)}`);
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (generation !== comparisonVersion || isPrivacyMode() || pendingSelection) return;
      if (!r.ok) return showToast(j.error || `Compare failed (HTTP ${r.status}).`, "warning");
      if (!j?.a || !j?.b) return showToast(j?.error || "Could not load both trips to compare.", "warning");
      const priv = isPrivacyMode();
      const card = (x, label, other) => {
        const delta = (key, factor = 1, unit = "", semantic = false, prefix = "") => {
          const av = x?.[key], bv = other?.[key];
          if (av == null || bv == null || !Number.isFinite(Number(av)) || !Number.isFinite(Number(bv))) return "";
          const d = (Number(av) - Number(bv)) * factor;
          if (Math.abs(d) < 0.05) return "";
          const win = semantic === "high" ? d > 0 : semantic === "low" ? d < 0 : false;
          const cls = win ? "badge-ok" : "";
          const sign = d > 0 ? "+" : "−";
          return `<span class="badge ${cls} fuel-disc-pill">${sign}${prefix}${Math.abs(d).toFixed(1)}${unit}${win ? " ★" : ""}</span>`;
        };
        const dFac = state.unit === "imperial" ? 0.621371 : 1;
        const dUnit = state.unit === "imperial" ? " mi" : " km";
        const eFac = state.unit === "imperial" ? 2.35215 : 1;
        const eUnit = state.unit === "imperial" ? " mpg" : " km/L";
        const costTxt = x.trip_cost != null ? `${fmtINR(x.trip_cost)}${x.trip_cost_estimated ? " est" : ""}` : "—";
        const fuelTxt = x.fuel_used_l_est != null ? fmtVol(x.fuel_used_l_est, 2) : "—";
        return `
        <div class="trip-cmp-card">
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0">
              <div class="font-semibold text-primary text-sm truncate">${esc(priv ? maskText(x.label || x.title || "") : (x.label || x.title || ""))}</div>
              <div class="text-[11px] text-muted tabular-nums mt-0.5">${esc(x.start_time)}</div>
            </div>
            <span class="badge badge-accent shrink-0">${esc(label)}</span>
          </div>
          <div class="trip-cmp-row"><span class="text-muted">Distance</span><span class="flex items-center gap-1.5"><strong class="text-primary">${fmtDist(x.distance_km, 2)}</strong>${delta("distance_km", dFac, dUnit, "low")}</span></div>
          <div class="trip-cmp-row"><span class="text-muted">Duration</span><span class="flex items-center gap-1.5"><strong class="text-primary">${x.status === "recovered" || x.quality === "sparse" ? "Gap span" : (x.duration_min != null ? fmtDur(x.duration_min) : "—")}</strong></span></div>
          <div class="trip-cmp-row"><span class="text-muted">Avg / Max</span><span><strong class="text-primary">${x.status === "recovered" || x.quality === "sparse" ? "—" : fmtSpeed(x.avg_speed_kmh)}</strong>${x.status === "recovered" || x.quality === "sparse" ? "" : ` <span class="text-muted">/ ${x.avg_speed_kmh && x.max_speed_kmh != null && Number(x.max_speed_kmh) < Number(x.avg_speed_kmh) ? `sampled ${fmtSpeed(x.max_speed_kmh)}` : fmtSpeed(x.max_speed_kmh)}</span>`}</span></div>
          <div class="trip-cmp-row"><span class="text-muted">Cost</span><span class="flex items-center gap-1.5"><strong class="text-primary tabular-nums">${esc(costTxt)}</strong>${delta("trip_cost", 1, "", "low", "₹")}</span></div>
          <div class="trip-cmp-row"><span class="text-muted">Fuel Used</span><strong class="text-primary tabular-nums">${esc(fuelTxt)}</strong></div>
          <div class="trip-cmp-row"><span class="text-muted">MID</span><span class="flex items-center gap-1.5"><strong class="text-primary">${fmtEcon(x.trip_avg_kml)}</strong>${delta("trip_avg_kml", eFac, eUnit, "high")}</span></div>
          <div class="trip-cmp-row"><span class="text-muted">GPS Pts</span><strong class="text-primary tabular-nums">${(x.points || []).length}</strong></div>
        </div>`;
      };
      $("compareResultGrid").innerHTML = card(j.a, "Trip A", j.b) + card(j.b, "Trip B", j.a);
    } catch {
      showToast("Network error while comparing trips.", "danger");
    } finally {
      btn.disabled = false;
    }
  };

  $("viewActiveJourneyBtn").onclick = () => { const aj = state.data?.analytics?.active_journey; if (aj && connectedVehicle()) { switchTab("journeys"); loadTripDetail(aj.id, "bluelink"); } };
  document.querySelectorAll("[data-sm-jump]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.smJump;
      if (target === "calc") {
        switchTab("reports");
        setTimeout(() => $("calcMode")?.scrollIntoView?.({ behavior: "smooth", block: "center" }), 60);
      } else {
        openFeaturesSubTab("tools");
        const idMap = { route: "rpDest", planner: "planDistKm", split: "splitTitle" };
        setTimeout(() => { $(idMap[target])?.scrollIntoView?.({ behavior: "smooth", block: "center" }); $(idMap[target])?.focus?.(); }, 80);
      }
    });
  });
  document.querySelectorAll("[data-sm-scroll]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const el = $(btn.dataset.smScroll);
      if (!el) return;
      if (el.tagName === "DETAILS") el.open = true;
      el.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });
  document.querySelectorAll("[data-sm-fi-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const mode = btn.dataset.smFiTab;
      document.querySelectorAll("[data-sm-fi-tab]").forEach((b) => {
        const active = b.dataset.smFiTab === mode;
        b.classList.toggle("active", active);
        b.setAttribute("aria-selected", String(active));
      });
      $("smFiPaneGrade")?.classList.toggle("hidden", mode !== "grade");
      $("smFiPanePump")?.classList.toggle("hidden", mode !== "pump");
      $("smFiPaneBlackbox")?.classList.toggle("hidden", mode !== "blackbox");
      if ($("smFuelIntelSub")) {
        $("smFuelIntelSub").textContent = mode === "grade"
          ? "91 vs 95 vs E20 real cost & mileage"
          : mode === "pump"
            ? "Matched to the previous full tank you actually burned"
            : "Traffic-adjusted pump quality checks";
      }
    });
  });
  $("smOwnershipWatchBody")?.addEventListener("click", (e) => {
    const tabEl = e.target.closest?.("[data-sm-go-tab]");
    if (tabEl) return switchTab(tabEl.dataset.smGoTab);
    const fuelEl = e.target.closest?.("[data-sm-fuel-q]");
    if (fuelEl) return jumpToFuelFilter(fuelEl.dataset.smFuelQ);
  });
  $("smRefuelLogBtn")?.addEventListener("click", () => openRefuelModal(null, false));
  $("smScoreBtn")?.addEventListener("click", () => {
    const det = $("smScoreDetail");
    if (!det) return;
    const willOpen = det.classList.contains("hidden");
    det.classList.toggle("hidden", !willOpen);
    $("smScoreBtn")?.setAttribute("aria-expanded", String(willOpen));
  });
  document.querySelectorAll("[data-budget-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if ($("setBudget")) {
        $("setBudget").value = btn.dataset.budgetPreset || "0";
        $("setBudget").dispatchEvent(new Event("input", { bubbles: true }));
      }
    });
  });
  $("mergeDismissBtn")?.addEventListener("click", () => {
    smMergeDismissed = true;
    $("mergeSuggestBanner")?.classList.add("hidden");
  });
  async function confirmRebuild(gap, merge) {
    if (isPrivacyMode()) return showToast("Exit privacy mode to review trip changes.", "info");
    try {
      const r = await fetch("/api/journeys/preview?gap=" + gap + "&merge=" + merge);
      const p = await r.json();
      if (!r.ok || p.skipped || isPrivacyMode()) return showToast(p.error || "No usable snapshots. History retained.", "warning");
      return confirmDialog({title:"Rebuild all Bluelink history?", body:["Trips: " + p.before + " to " + p.after + " trips.",
        "Affected starts (" + p.affected.length + "): " + (p.affected.slice(0,8).join(", ") || "none"),
        p.archived + " annotations kept separately for a future split.",
        "To undo, restore Settings to gap " + state.data.settings.journey_gap_min +
        " and merge " + state.data.settings.merge_stop_gap_min + " min."].join(" "), confirmText:"Rebuild history"});
    } catch {
      showToast("Preview unavailable. No changes made.", "warning");
    }
  }
  $("applyQuickMergeBtn").onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to merge real trips.", "info");
    const btn = $("applyQuickMergeBtn");
    if (btn.disabled) return;
    const gapMin = Math.max(6, Math.min(15, Number(btn.dataset.gapMin || 6)));
    btn.disabled = true;
    try {
      if (!await confirmRebuild(state.data.settings.journey_gap_min, gapMin)) return;
      const r = await fetch("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ merge_stop_gap_min: gapMin }) });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) { smMergeDismissed = false; clearSelectedTrip(); applyDashboard(j.dashboard); showToast(`Short-stop trips merged (≤ ${gapMin}m).`, "success"); }
      else showToast(j.error || `Merge failed (HTTP ${r.status}).`, "warning");
    } catch {
      showToast("Network error while merging trips.", "danger");
    } finally {
      btn.disabled = false;
    }
  };
  $("smHeatmapDetails")?.addEventListener("toggle", () => {
    if ($("smHeatmapDetails").open) renderSmartHeatmaps(state.data?.smart);
  });
  $("gfUseCarBtn")?.addEventListener("click", () => {
    if (demoMode) return showToast("Exit Demo Mode to use live vehicle GPS.", "info");
    if (isPrivacyMode()) return showToast("Location hidden in privacy mode.", "info");
    const lat = state.data?.latest?.lat;
    const lon = state.data?.latest?.lon;
    if (lat == null || lon == null) return showToast("No vehicle GPS fix available.", "warning");
    if ($("gfLat")) $("gfLat").value = Number(lat).toFixed(6);
    if ($("gfLon")) $("gfLon").value = Number(lon).toFixed(6);
    showToast("Filled coordinates from latest car fix.", "info");
  });
  $("gfCancelEditBtn")?.addEventListener("click", resetGeofenceForm);
  $("geofenceForm").onsubmit = async (e) => {
    e.preventDefault();
    if (demoMode) return showToast("Exit Demo Mode to save real places.", "info");
    if (isPrivacyMode()) return showToast("Location hidden in privacy mode", "info");
    const name = $("gfName").value.trim();
    if (!name) return showToast("Enter a place name.", "warning");
    const rawLat = $("gfLat").value.trim();
    const rawLon = $("gfLon").value.trim();
    if ((rawLat === "") !== (rawLon === "")) {
      return showToast("Enter both latitude and longitude, or leave both blank for car GPS.", "warning");
    }
    if (name.toLowerCase() === "home") {
      if (rawLat !== "" || rawLon !== "") {
        showToast("Home must be confirmed from the live parked vehicle pin — opening preview.", "info");
      }
      return $("saveParkHomeBtn").click();
    }
    const lat = rawLat !== "" ? Number(rawLat) : Number(state.data?.latest?.lat);
    const lon = rawLon !== "" ? Number(rawLon) : Number(state.data?.latest?.lon);
    if (!Number.isFinite(lat) || !Number.isFinite(lon) || lat < -90 || lat > 90 || lon < -180 || lon > 180) {
      return showToast("Enter valid latitude (-90..90) and longitude (-180..180).", "warning");
    }
    const radius_m = Math.max(50, Math.min(5000, Math.round(Number($("gfRadius")?.value || 250))));
    const btn = e.submitter || $("geofenceForm").querySelector("button[type='submit']");
    if (btn) btn.disabled = true;
    try {
      const editId = $("gfEditId")?.value || smEditingGfId;
      const res = editId
        ? await smartWrite(`/api/geofences/${editId}`, "PATCH", { name, lat, lon, radius_m }, showToast)
        : await smartWrite("/api/geofences", "POST", { name, lat, lon, radius_m }, showToast);
      if (res.json?.dashboard) {
        applyDashboard(res.json.dashboard);
        showToast(editId ? "Saved place updated." : "Saved place added.", "success");
        resetGeofenceForm();
      } else if (res.queued) {
        resetGeofenceForm();
      } else if (!res.ok) {
        showToast(res.json?.error || `Failed to save place (HTTP ${res.status}).`, "warning");
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  };

  $("openAddRefuelBtn").onclick = () => openRefuelModal(null, false);
  $("quickAddFuelBtn")?.addEventListener("click", () => openRefuelModal(null, false));
  $("quickAddTripBtn")?.addEventListener("click", () => openAddTripModal());
  $("homeRetryBtn")?.addEventListener("click", () => fetchDashboard(true));
  $("saveParkHomeBtn")?.addEventListener("click", async () => {
    if (demoMode) return showToast("Exit Demo Mode to save your real Home location.", "info");
    const pk = state.data?.smart?.parking;
    if (!pk || pk.lat == null || pk.lon == null) return showToast("No vehicle fix available.", "warning");
    if (!pk.is_parked || stalePin(pk) || stalePin({location_time: state.data.latest?.vehicle_time}) || isPrivacyMode())
      return showToast("A fresh parked position is required.", "warning");
    const preview = $("homePreview");
    if (preview.open) return;
    const origin = document.activeElement;
    preview.returnValue = "";
    preview.showModal();
    $("homePin").textContent = `${pk.lat.toFixed(5)}, ${pk.lon.toFixed(5)} · ${pk.location_time} IST`;
    let map = null;
    try {
      map = renderHomePreviewMap("homeMap", pk.lat, pk.lon);
      await new Promise((resolve) => preview.addEventListener("close", resolve, { once: true }));
    } finally {
      try { map?.remove(); } catch {}
      origin?.focus?.();
    }
    if (preview.returnValue !== "save" || isPrivacyMode()) return;
    const btn = $("saveParkHomeBtn");
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const r = await smartWrite("/api/geofences", "POST", { name: "Home", lat: Number(pk.lat), lon: Number(pk.lon), radius_m: 250 }, showToast);
      if (r.json?.dashboard) { applyDashboard(r.json.dashboard); showToast("Saved current parking spot as Home.", "success"); }
      else if (!r.ok && !r.queued) { showToast(r.json?.error || `Failed to save Home (HTTP ${r.status}).`, "warning"); }
    } finally {
      btn.disabled = false;
    }
  });
  $("openBudgetSettingsBtn")?.addEventListener("click", () => {
    openSettingsModal({ tab: "vehicle" });
    setTimeout(() => { $("setBudget")?.scrollIntoView?.({ block: "center" }); $("setBudget")?.focus(); }, 60);
  });
  $("closeRefuelModalBtn").onclick = () => void closeOverlay("refuelModal");
  const updateRefuelLiveEff = () => {
    const chip = $("refuelLiveEff");
    if (!chip) return;
    const odoVal = Number($("refuelOdo").value || 0);
    const lVal = Number($("refuelLiters").value || 0);
    const full = Boolean($("refuelFull").checked);
    const missed = Boolean($("refuelMissed").checked);
    const editId = $("refuelEditId").value;
    if (!full || missed || lVal <= 0 || odoVal <= 0) {
      chip.classList.add("hidden");
      return;
    }
    const when = parseIstMs($("refuelTime").value);
    const records = state.data?.fuelio?.refuels || [];
    const prior = records.filter(r => String(r.id) !== String(editId) && parseIstMs(r.event_time) < when)
      .sort((a,b) => parseIstMs(b.event_time) - parseIstMs(a.event_time));
    let excluded = records.find(r => String(r.id) === String(editId))?.exclude_distance || 0;
    let partialLiters = 0;
    let anchor = null;
    for (const r of prior) {
      if (r.missed_prev || ["missed_prev","incomplete","invalid_delta"].includes(r.status_badge) || r.odometer_km > odoVal) {
        anchor = null;
        break;
      }
      if (r.full_tank !== 0) {
        anchor = r;
        break;
      }
      excluded += r.exclude_distance || 0;
      if (r.liters_actual > 0) partialLiters += Number(r.liters_actual);
    }
    const totalL = lVal + partialLiters;
    if (!anchor || totalL <= 0 || odoVal <= Number(anchor.odometer_km)) {
      chip.classList.add("hidden");
      return;
    }
    const km = odoVal - Number(anchor.odometer_km) - excluded;
    if (km <= 0) return chip.classList.add("hidden");
    chip.textContent = `Est. ${fmtEcon(km / totalL)} (+${fmtDist(km, 0)})`;
    chip.className = "badge badge-ok ml-auto tabular-nums";
  };
  // Fuel Map recenter, Map popup Edit, Receipt Lightbox & Filtered CSV Export
  $("closeReceiptLightboxBtn")?.addEventListener("click", () => void closeOverlay("receiptLightboxModal", { force: true }));
  $("fuelMapRecenterBtn")?.addEventListener("click", () => recenterMap("fuel"));
  document.addEventListener("click", (e) => {
    const editBtn = e.target.closest("[data-map-edit-refuel]");
    if (!editBtn) return;
    const row = (state.data?.fuelio?.refuels || []).find((x) => String(x.id) === String(editBtn.dataset.mapEditRefuel));
    if (row) openRefuelModal(row, false);
  });
  $("fuelCsvFilteredBtn")?.addEventListener("click", () => {
    if (demoMode) return;
    const rows = getFilteredFuelRows(state.data?.fuelio?.refuels || []);
    if (!rows.length) return showToast("No filtered rows to export.", "info");
    const priv = isPrivacyMode();
    const hdr = ["event_time", "odometer_km", "liters_actual", "price_per_l", "cost_inr", "discount", "fuel_type", "full_tank", "missed_prev", "cycle_start_time", "cycle_distance_km", "cycle_liters", "computed_kml", "station", "city", "notes"];
    const lines = [hdr.join(",")];
    for (const r of rows) {
      lines.push([
        csvSafeCell(r.event_time), csvSafeCell(r.odometer_km), csvSafeCell(r.liters_actual),
        csvSafeCell(r.price_per_l), csvSafeCell(r.cost_inr), csvSafeCell(r.discount ?? 0),
        csvSafeCell(r.fuel_type), csvSafeCell(r.full_tank), csvSafeCell(Number(r.missed_prev)), csvSafeCell(r.cycle_start_time || ""), csvSafeCell(r.cycle_distance_km ?? ""), csvSafeCell(r.cycle_liters ?? ""), csvSafeCell(r.computed_kml ?? ""),
        csvSafeCell(priv ? maskStation(r.station) : (r.station || "")),
        csvSafeCell(priv ? "" : (r.city || "")),
        csvSafeCell(priv ? "" : (r.notes || "")),
      ].join(","));
    }
    const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "fuel_log_filtered.csv";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast(`Exported ${rows.length} filtered fill-up(s).`, "success");
  });

  window.addEventListener("venue-refuel-eff", updateRefuelLiveEff);
  $("repeatLastFillBtn")?.addEventListener("click", () => applyRepeatFill((state.data?.fuelio?.refuels || [])[0]));
  $("refuelStation")?.addEventListener("change", () => {
    if ($("refuelPrice").value || isPrivacyMode()) return;
    const nm = $("refuelStation").value.trim().toLowerCase();
    const match = (state.data?.fuelio?.refuels || []).find((r) => String(r.station || "").trim().toLowerCase() === nm && Number(r.price_per_l) > 0);
    if (match) {
      $("refuelPrice").value = Number(match.price_per_l).toFixed(2);
      if (match.city && !$("refuelCity").value) $("refuelCity").value = match.city;
      updateRefuelLiveEff();
    }
  });
  document.querySelectorAll("[data-qfill]").forEach((btn) => btn.addEventListener("click", () => {
    const amt = Number(btn.dataset.qfill || 0);
    $("refuelCost").value = amt;
    const p = Number($("refuelPrice").value) || Number(state.data?.fuelio?.stats?.last_fuel_price || 0);
    if (p > 0) {
      $("refuelPrice").value = p.toFixed(2);
      $("refuelLiters").value = (amt / p).toFixed(2);
    }
    updateRefuelLiveEff();
  }));
  $("refuelPrice").oninput = () => {
    const p = Number($("refuelPrice").value), l = Number($("refuelLiters").value), c = Number($("refuelCost").value);
    if (p > 0 && c > 0) $("refuelLiters").value = (c / p).toFixed(2);
    else if (p > 0 && l > 0) $("refuelCost").value = (p * l).toFixed(2);
    updateRefuelLiveEff();
  };
  $("refuelCost").oninput = () => {
    const c = Number($("refuelCost").value), l = Number($("refuelLiters").value), p = Number($("refuelPrice").value);
    if (c > 0 && l > 0) $("refuelPrice").value = (c / l).toFixed(2);
    else if (c > 0 && p > 0) $("refuelLiters").value = (c / p).toFixed(2);
    updateRefuelLiveEff();
  };
  $("refuelLiters").oninput = () => {
    const c = Number($("refuelCost").value), l = Number($("refuelLiters").value), p = Number($("refuelPrice").value);
    if (c > 0 && l > 0) $("refuelPrice").value = (c / l).toFixed(2);
    else if (l > 0 && p > 0) $("refuelCost").value = (p * l).toFixed(2);
    updateRefuelLiveEff();
  };
  $("refuelOdo").oninput = () => {
    const latestOdo = Number(state.data?.latest?.odometer_km);
    const curOdo = Number($("refuelOdo").value);
    if ($("refuelForm").dataset.autoFix && Number.isFinite(latestOdo) && Number.isFinite(curOdo) && Math.abs(curOdo - latestOdo) > 20) {
      $("refuelForm").dataset.autoFix = "";
      $("refuelFixNote").textContent = "Cleared auto GPS fix because odometer differs from current reading.";
    }
    updateRefuelLiveEff();
  };
  $("refuelTime")?.addEventListener("input", () => {
    updateRefuelLiveEff();
    const fixTs = $("refuelForm").dataset.autoFix;
    if (fixTs) {
      const diff = Math.abs(parseIstMs($("refuelTime").value) - parseIstMs(fixTs));
      if (Number.isFinite(diff) && diff > 1800000) {
        $("refuelLat").value = $("refuelLon").value = "";
        $("refuelForm").dataset.autoFix = "";
        $("refuelFixNote").textContent = "Cleared auto GPS fix because fill-up time differs from latest fix.";
      }
    }
  });
  $("refuelFull").onchange = $("refuelMissed").onchange = updateRefuelLiveEff;
  $("fetchWeatherBtn").onclick = async () => {
    if (isPrivacyMode()) return showToast("Location hidden in privacy mode", "info");
    if (demoMode || pendingSelection || !navigator.onLine) return showToast("Connect to check weather.", "info");
    const lat = $("refuelLat").value, lon = $("refuelLon").value;
    if (!lat || !lon) return showToast("Enter both coordinates for this fuel stop.", "warning");
    if (!await confirmDialog({ title: "Send coordinates to Open-Meteo?", body: "Share this fuel stop’s coordinates and date with Open-Meteo to look up historical weather?" , confirmText: "Share & Check" })) return;
    const btn = $("fetchWeatherBtn");
    btn.disabled = true;
    try {
      const r = await fetch("/api/weather", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ lat: Number(lat), lon: Number(lon), event_time: $("refuelTime").value }) });
      const j = await r.json().catch(() => ({}));
      if (r.ok) { $("refuelWeatherTemp").value = j.temp_c ?? ""; $("refuelWeatherDesc").value = j.condition || ""; showToast(`Weather: ${j.temp_c}°C, ${j.condition}`, "success"); }
      else showToast(j.error || "Weather lookup failed.", "danger");
    } catch { showToast("Weather service unreachable.", "danger"); }
    finally { btn.disabled = false; }
  };
  // Keep edits and receipt attachments in the same revision-checked save.
  $("refuelPhotoInput").onchange = () => {
    if ($("refuelPhotoInput").files.length) showToast("Receipt will attach when you save.", "info");
  };
  $("refuelOdo")?.addEventListener("invalid", () => {
    const details = $("refuelOdo").closest("details");
    if (details) details.open = true;
    showToast("Enter odometer reading (km) to save fill-up.", "warning");
  });
  for (const id of ["refuelLat","refuelLon"]) {
    $(id).addEventListener("input", () => {
      $("refuelForm").dataset.autoFix = "";
      $("refuelFixNote").textContent = "";
    });
  }
  $("refuelForm")?.addEventListener("invalid", (ev) => {
    if ($("refuelMoreDetails")?.contains(ev.target)) $("refuelMoreDetails").open = true;
  }, true);
  $("refuelForm").onsubmit = async (e) => {
    e.preventDefault();
    if (demoMode) return showToast("Exit Demo Mode to save real fill-ups.", "info");
    const fixTime = $("refuelForm").dataset.autoFix;
    if (fixTime && (stalePin({location_time:fixTime}) || isPrivacyMode())) {
      $("refuelLat").value = $("refuelLon").value = "";
      $("refuelForm").dataset.autoFix = "";
      $("refuelFixNote").textContent = "";
      showToast("Removed the previous GPS fix. Saving without location.", "info");
    }
    const costVal = $("refuelCost").value.trim(), litVal = $("refuelLiters").value.trim(), priceVal = $("refuelPrice").value.trim();
    if (!costVal && !litVal) return showToast("Enter total cost or litres.", "warning");
    if (pendingSelection || String(state.vehicleId || 1) !== $("refuelForm").dataset.vehicle)
      return showToast("Return to the original vehicle to save.", "warning");
    if (costVal !== "" && (!Number.isFinite(Number(costVal)) || Number(costVal) < 0)) return showToast("Total Cost cannot be negative.", "warning");
    if (litVal !== "" && (!Number.isFinite(Number(litVal)) || Number(litVal) <= 0)) return showToast("Fuel Volume must be greater than 0 L.", "warning");
    if (priceVal !== "" && (!Number.isFinite(Number(priceVal)) || Number(priceVal) <= 0)) return showToast("Price/L must be greater than 0.", "warning");
    const discVal = Number($("refuelDiscount").value || 0);
    if (!Number.isFinite(discVal) || discVal < 0) return showToast("Discount cannot be negative.", "warning");
    if (costVal !== "" && discVal > Number(costVal)) return showToast("Discount cannot exceed Total Cost.", "warning");
    if (!$("refuelOdo").value.trim() || Number($("refuelOdo").value) < 0) {
      const details = $("refuelMoreDetails") || $("refuelOdo").closest("details");
      if (details) details.open = true;
      $("refuelOdo").focus();
      return showToast("Enter a valid non-negative odometer reading (km).", "warning");
    }
    const submitBtn = e.submitter || $("refuelForm").querySelector("button[type='submit']");
    if (submitBtn?.disabled) return;
    if (submitBtn) submitBtn.disabled = true;
    try {
      const id = $("refuelEditId").value;
      const isDraft = $("refuelIsDraft").value === "1";
      const vehicle = $("refuelForm").dataset.vehicle;
      const tank = state.data?.fuelio?.vehicles?.find(v => String(v.id) === vehicle)?.tank_capacity_l;
      const over = tank && Number(litVal) > tank;
      if (over && !await confirmDialog({title:"Above tank capacity", body:`Confirm ${litVal} L for a ${tank} L tank, including any additional containers.`, confirmText:"Confirm volume"})) return;
      const body = {
        vehicle_id: Number(vehicle), allow_over_capacity: over ? 1 : 0,
        ...(id ? {edit_revision:Number($("refuelEditId").dataset.revision)} : {}),
        odometer_km: $("refuelOdo").value, event_time: $("refuelTime").value, liters_actual: litVal,
        fuel_type: $("refuelType").value, price_per_l: priceVal, cost_inr: costVal,
        discount: $("refuelDiscount").value, full_tank: $("refuelFull").checked ? 1 : 0,
        missed_prev: $("refuelMissed").checked ? 1 : 0, station: $("refuelStation").value,
        city: $("refuelCity").value, lat: $("refuelLat").value !== "" ? $("refuelLat").value : null,
        lon: $("refuelLon").value !== "" ? $("refuelLon").value : null,
        weather_temp_c: $("refuelWeatherTemp").value !== "" ? $("refuelWeatherTemp").value : null,
        weather_desc: $("refuelWeatherDesc").value || null, notes: $("refuelNotes").value,
      };
      const url = (isDraft && id) ? `/api/refuels/${id}/confirm` : (id ? `/api/refuels/${id}` : "/api/refuels");
      const method = (isDraft && id) ? "POST" : (id ? "PATCH" : "POST");
      const file = $("refuelPhotoInput").files[0];
      let ok = false, dash = null, errMsg = "";
      if (file) {
        if (!navigator.onLine) {
          showToast("Receipt photo uploads require an internet connection — remove the photo to queue this fill-up offline.", "warning");
          return;
        }
        const fd = new FormData();
        Object.entries(body).forEach(([k, v]) => { if (v !== undefined) fd.append(k, String(v ?? "")); });
        fd.append("file", file);
        const r = await uploadOnce(url, method, fd);
        const j = r.json;
        ok = r.ok; dash = j.dashboard; errMsg = j.error || `Save failed (HTTP ${r.status}).`;
      } else {
        const res = await smartWrite(url, method, body, showToast);
        ok = Boolean(res.ok || res.queued);
        dash = res.json?.dashboard;
        errMsg = res.json?.error || "Save failed.";
      }
      if (ok) {
        localStorage.setItem("venue_last_fuel_type", $("refuelType").value || "95 E20");

        void closeOverlay("refuelModal", { force: true, silent: true });
        if (dash) { applyDashboard(dash); showToast(isDraft ? "Detected fill-up confirmed!" : "Fill-up saved.", "success"); }
      } else {
        showToast(errMsg, "danger");
      }
    } catch {
      const hasFile = Boolean($("refuelPhotoInput").files[0]);
      showToast(hasFile ? "Upload unconfirmed. Retry with the same photo and details." : "Network error while saving fill-up.", hasFile ? "warning" : "danger");
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  };

  document.querySelectorAll("[data-qcost]").forEach((btn) => btn.addEventListener("click", () => {
    const [title, catName, amt] = String(btn.dataset.qcost || "").split("|");
    resetCostForm();
    const isBluelinkVeh = state.data?.smart?.is_bluelink_vehicle !== false;
    $("costTitle").value = title || "";
    $("costAmount").value = amt || "";
    $("costOdo").value = isBluelinkVeh ? (state.data?.latest?.odometer_km ?? "") : "";
    const opts = Array.from($("costCategory").options || []);
    const match = opts.find((o) => o.text.toLowerCase().includes(String(catName || "").toLowerCase()));
    if (match) $("costCategory").value = match.value;
    $("costAmount").focus();
  }));
  $("costSearchInput")?.addEventListener("input", debounce(renderCosts, 180));
  $("costClearFiltersBtn")?.addEventListener("click", () => {
    state.costTypeFilter = "all";
    state.costCatFilter = "all";
    if ($("costSearchInput")) $("costSearchInput").value = "";
    renderCosts();
  });
  $("costCsvExportLink")?.addEventListener("click", (e) => {
    if (demoMode) {
      e.preventDefault();
      showToast("Exit Demo Mode to export real CSV data.", "info");
    }
  });
  $("costCsvFilteredBtn")?.addEventListener("click", () => {
    if (demoMode) return;
    const rows = getFilteredCosts(state.data?.fuelio?.costs || []);
    if (!rows.length) return showToast("No filtered cost rows to export.", "info");
    const priv = isPrivacyMode();
    const hdr = ["event_time", "title", "category", "is_income", "amount", "odometer_km", "repeat_odo", "repeat_months", "remind_date", "notes"];
    const lines = [hdr.join(",")];
    for (const c of rows) {
      lines.push([
        csvSafeCell(c.event_time),
        csvSafeCell(priv ? maskText(c.title || "") : (c.title || "")),
        csvSafeCell(c.category_name || ""),
        csvSafeCell(c.is_income ? 1 : 0),
        csvSafeCell(c.amount),
        csvSafeCell(c.odometer_km ?? ""),
        csvSafeCell(c.repeat_odo || 0),
        csvSafeCell(c.repeat_months || 0),
        csvSafeCell(c.remind_date || ""),
        csvSafeCell(priv ? "" : (c.notes || "")),
      ].join(","));
    }
    const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "costs_filtered.csv";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  document.querySelectorAll("[data-cost-type]").forEach((b) => b.onclick = () => {
    state.costTypeFilter = b.dataset.costType;
    renderCosts();
  });

  $("addCostCatBtn").onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to add categories.", "info");
    const nm = await promptDialog({ title: "Add cost category", label: "Category name", placeholder: "e.g. Fastag / Detailing", confirmText: "Add" });
    if (!nm || !nm.trim()) return;
    const btn = $("addCostCatBtn");
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const r = await fetch("/api/cost-categories", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: nm.trim() }) });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) {
        applyDashboard(j.dashboard);
        if (j.category?.id != null && $("costCategory")) $("costCategory").value = String(j.category.id);
        showToast("Category added.", "success");
      }
      else showToast(j.error || `Could not add category (HTTP ${r.status}).`, "warning");
    } catch {
      showToast("Network error while adding category.", "danger");
    } finally {
      btn.disabled = false;
    }
  };
  $("costCancelBtn").onclick = resetCostForm;
  $("costForm").onsubmit = async (e) => {
    e.preventDefault();
    if (demoMode) return showToast("Exit Demo Mode to save real cost entries.", "info");
    const amt = Number($("costAmount").value);
    if (!Number.isFinite(amt) || amt < 0) {
      $("costAmount").setAttribute("aria-invalid", "true");
      return showToast("Enter a valid non-negative amount.", "warning");
    }
    $("costAmount").removeAttribute("aria-invalid");
    const numFields = [["costOdo", "odometer"], ["costRepeatOdo", "repeat km"], ["costRepeatMonths", "repeat months"], ["costRemindOdo", "remind odometer"]];
    for (const [fid, lbl] of numFields) {
      const raw = $(fid)?.value?.trim();
      if (raw) {
        const v = Number(raw);
        if (!Number.isFinite(v) || v < 0) {
          $(fid).setAttribute("aria-invalid", "true");
          return showToast(`Enter a valid non-negative ${lbl}.`, "warning");
        }
        $(fid).removeAttribute("aria-invalid");
      }
    }
    const submitBtn = e.submitter || $("costForm").querySelector("button[type='submit']");
    if (submitBtn?.disabled) return;
    if (submitBtn) submitBtn.disabled = true;
    try {
      const id = $("costEditId").value;
      const existing = id ? (state.data?.fuelio?.costs || []).find((x) => String(x.id) === String(id)) : null;
      const res = await smartWrite(
        id ? `/api/costs/${id}` : "/api/costs",
        id ? "PATCH" : "POST",
        {
          vehicle_id: existing?.vehicle_id || state.vehicleId,
          ...(id ? {edit_revision:Number($("costEditId").dataset.revision)} : {}),
          title: $("costTitle").value.trim(),
          category_id: Number($("costCategory").value),
          is_income: $("costIsIncome").value === "1",
          amount: amt,
          odometer_km: $("costOdo").value !== "" ? $("costOdo").value : null,
          event_time: fromLocalInputVal($("costTime").value),
          repeat_odo: $("costRepeatOdo").value || 0,
          repeat_months: $("costRepeatMonths").value || 0,
          remind_odo: $("costRemindOdo").value !== "" ? $("costRemindOdo").value : null,
          remind_date: $("costRemindDate").value || null,
          notes: $("costNotes").value,
        },
        showToast
      );
      if (!res.ok && !res.queued) {
        showToast(res.json?.error || "Could not save cost entry.", "danger");
        return;
      }
      resetCostForm();
      $("costMoreBadge")?.classList.add("hidden");
      if (res.json?.dashboard) { applyDashboard(res.json.dashboard); showToast(id ? "Cost updated." : "Cost saved.", "success"); }
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  };

  $("stMapCenterBtn")?.addEventListener("click", () => recenterMap("stations"));
  $("visitedSortSelect")?.addEventListener("change", (e) => { visitedSort = e.target.value || "visits"; renderStations(); });
  $("favUseCarBtn")?.addEventListener("click", () => {
    if (demoMode) return showToast("Exit Demo Mode to use live vehicle GPS.", "info");
    if (isPrivacyMode()) return showToast("Location hidden in privacy mode.", "info");
    const lat = stationLatestGps()?.lat;
    const lon = stationLatestGps()?.lon;
    if (lat == null || lon == null) return showToast("No vehicle GPS fix available.", "warning");
    $("favLat").value = Number(lat).toFixed(6);
    $("favLon").value = Number(lon).toFixed(6);
    showToast("Filled coordinates from latest car fix.", "info");
  });
  $("favCancelBtn")?.addEventListener("click", resetFavStationForm);
  $("favStationForm").onsubmit = async (e) => {
    e.preventDefault();
    if (demoMode) return showToast("Exit Demo Mode to save favorite stations.", "info");
    const latVal = $("favLat").value.trim();
    const lonVal = $("favLon").value.trim();
    if ((latVal === "") !== (lonVal === "")) {
      return showToast("Enter both Latitude and Longitude, or leave both blank.", "warning");
    }
    let latNum = null, lonNum = null;
    if (latVal !== "") {
      latNum = Number(latVal);
      lonNum = Number(lonVal);
      if (!Number.isFinite(latNum) || !Number.isFinite(lonNum) || latNum < -90 || latNum > 90 || lonNum < -180 || lonNum > 180) {
        return showToast("Enter valid latitude (-90..90) and longitude (-180..180).", "warning");
      }
    }
    const priceRaw = $("favPrice").value.trim();
    if (priceRaw !== "") {
      const pNum = Number(priceRaw);
      if (!Number.isFinite(pNum) || pNum < 0) {
        $("favPrice").setAttribute("aria-invalid", "true");
        return showToast("Price per liter must be non-negative.", "warning");
      }
      $("favPrice").removeAttribute("aria-invalid");
    }
    const editId = $("favEditId")?.value;
    const submitBtn = e.submitter || $("favStationForm").querySelector("button[type='submit']");
    if (submitBtn?.disabled) return;
    if (submitBtn) submitBtn.disabled = true;
    try {
      const res = await smartWrite(
        editId ? `/api/stations/${editId}` : "/api/stations",
        editId ? "PATCH" : "POST",
        {
          name: $("favName").value.trim(),
          brand: $("favBrand").value.trim(),
          last_price_l: priceRaw !== "" ? priceRaw : null,
          lat: latNum,
          lon: lonNum,
        },
        showToast
      );
      if (res.json?.dashboard) { resetFavStationForm(); applyDashboard(res.json.dashboard); showToast(editId ? "Favorite updated." : "Favorite saved.", "success"); }
      else if (res.queued) resetFavStationForm();
      else if (!res.ok) showToast(res.json?.error || `Could not save favorite station (HTTP ${res.status}).`, "danger");
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  };
  document.querySelectorAll("[data-mid-mode]").forEach((btn) => btn.addEventListener("click", () => {
    const m = btn.dataset.midMode || "drive";
    if (!VALID_MID_MODES.has(m)) return;
    midMode = m;
    try { localStorage.setItem("venue_mid_mode", midMode); } catch {}
    renderOverview();
  }));
  $("clearOsmResultsBtn").onclick = () => {
    lastOsmResults = [];
    lastOsmIsRoute = false;
    lastOsmRouteCoords = [];
    stBrandFilter = "all";
    $("osmResultsBox").classList.add("hidden");
    $("stNearestCard")?.classList.add("hidden");
    renderStations();
  };
  const runNearbyPoiSearch = async (radiusOverride = null) => {
    if (demoMode) return showToast("Exit Demo Mode to search nearby places.", "info");
    if (isPrivacyMode()) return showToast("Location hidden in privacy mode", "info");
    if (state.data?.feature_flags?.external_location === false) {
      return showToast("Enable 'Online maps & place names' in Feature Flags first.", "warning");
    }
    const carLatest = stationLatestGps();
    const hasCarGps = carLatest?.lat != null && carLatest?.lon != null;
    const lat = hasCarGps ? carLatest.lat : state.data?.fuelio?.visited_stations?.[0]?.lat;
    const lon = hasCarGps ? carLatest.lon : state.data?.fuelio?.visited_stations?.[0]?.lon;
    if (lat == null || lon == null) return showToast("No GPS coordinates available yet — sync car or log a station with coords.", "warning");
    stRadiusM = radiusOverride || stRadiusM || 5000;
    const btn = $("findNearbyStationsBtn");
    const moreBtn = $("stSeeMoreBtn");
    abortStationSearch();
    const ctrl = new AbortController();
    stationSearchAbort = ctrl;
    if (btn) btn.disabled = true;
    if (moreBtn) moreBtn.disabled = true;
    const catLabel = ST_POI_LABELS[stPoiCategory] || "places";
    showToast(`Searching ${catLabel.toLowerCase()} within ${Math.round(stRadiusM / 1000)} km…`, "info");
    try {
      const r = await fetch("/api/stations/nearby", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ lat, lon, radius_m: stRadiusM, category: stPoiCategory }),
        signal: ctrl.signal,
      });
      if (ctrl.signal.aborted || isPrivacyMode()) return;
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (ctrl.signal.aborted || isPrivacyMode()) return;
      if (r.ok) {
        const list = j.stations || [];
        lastOsmResults = list;
        lastOsmIsRoute = false;
        lastOsmRouteCoords = [];
        stBrandFilter = "all";
        $("osmResultsBox").classList.remove("hidden");
        $("osmResultsTitle").textContent = `${catLabel} · ${Math.round(stRadiusM / 1000)} km (${list.length})`;
        renderOsmResultsList(list, false);
        renderStationsMap(state.data.fuelio.visited_stations, state.data.fuelio.fav_stations, carLatest, getFilteredOsmResults(list));
      } else {
        showToast(j.error || "Nearby search failed.", "danger");
      }
    } catch (err) {
      if (err?.name !== "AbortError") showToast("Nearby search service unreachable.", "danger");
    } finally {
      if (stationSearchAbort === ctrl) stationSearchAbort = null;
      if (btn) btn.disabled = false;
      if (moreBtn) moreBtn.disabled = false;
    }
  };
  $("findNearbyStationsBtn").onclick = () => { stRadiusM = 5000; void runNearbyPoiSearch(5000); };
  $("stSeeMoreBtn")?.addEventListener("click", () => {
    const nextR = stRadiusM < 15000 ? 15000 : 30000;
    void runNearbyPoiSearch(nextR);
  });
  document.querySelectorAll("[data-st-cat]").forEach((btn) => btn.addEventListener("click", () => {
    stPoiCategory = btn.dataset.stCat || "fuel";
    stBrandFilter = "all";
    stRadiusM = 5000;
    syncStationViewUi();
    void runNearbyPoiSearch(5000);
  }));
  document.querySelectorAll("[data-st-view]").forEach((btn) => btn.addEventListener("click", () => {
    stViewMode = btn.dataset.stView === "list" ? "list" : "map";
    syncStationViewUi();
    if (stViewMode === "map") {
      invalidateMap("stations");
      renderStationsMap(state.data?.fuelio?.visited_stations, state.data?.fuelio?.fav_stations, stationLatestGps(), isPrivacyMode() ? [] : getFilteredOsmResults(lastOsmResults), isPrivacyMode() ? [] : lastOsmRouteCoords);
    }
  }));
  $("findOnRouteBtn").onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to search stations along trips.", "info");
    if (isPrivacyMode()) return showToast("Location hidden in privacy mode", "info");
    if (state.data?.feature_flags?.external_location === false) {
      return showToast("Enable 'Online maps & place names' in Feature Flags first.", "warning");
    }
    const uid = $("onRouteTripSelect").value;
    if (!uid) return showToast("Select a trip with GPS coordinates first.", "warning");
    const btn = $("findOnRouteBtn");
    abortStationSearch();
    const ctrl = new AbortController();
    stationSearchAbort = ctrl;
    btn.disabled = true;
    try {
      const [src, id] = uid.split(":");
      const dr = await fetch(`/api/journeys/${id}?source=${encodeURIComponent(src)}`, { signal: ctrl.signal });
      if (ctrl.signal.aborted || isPrivacyMode()) return;
      if (dr.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      if (!dr.ok) return showToast("Could not load selected trip.", "danger");
      const d = await dr.json();
      if (ctrl.signal.aborted || isPrivacyMode()) return;
      const coords = (d.points || []).map((p) => [p.lat, p.lon]);
      if (!coords.length) return showToast("Selected trip has no GPS points recorded.", "warning");
      const r = await fetch("/api/stations/on-route", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ coords, buffer_km: 2.5 }), signal: ctrl.signal });
      if (ctrl.signal.aborted || isPrivacyMode()) return;
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (ctrl.signal.aborted || isPrivacyMode()) return;
      if (r.ok) {
        const list = j.stations || [];
        lastOsmResults = list;
        lastOsmIsRoute = true;
        lastOsmRouteCoords = coords;
        $("osmResultsBox").classList.remove("hidden");
        $("osmResultsTitle").textContent = `On Route (${list.length})`;
        renderOsmResultsList(list, true);
        renderStationsMap(state.data.fuelio.visited_stations, state.data.fuelio.fav_stations, stationLatestGps(), list, coords);
      } else showToast(j.error || "On-route search failed.", "danger");
    } catch (err) {
      if (err?.name !== "AbortError") showToast("On-route search service unreachable.", "danger");
    } finally {
      if (stationSearchAbort === ctrl) stationSearchAbort = null;
      btn.disabled = false;
    }
  };

  $("openAddTripBtn").onclick = () => openAddTripModal();
  $("editTripBtn")?.addEventListener("click", () => { if (currentTripDetail) openEditTripModal(currentTripDetail); });
  $("closeTripModalBtn").onclick = () => void closeOverlay("tripModal");
  $("rebuildJourneysBtn").onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to rebuild real journeys.", "info");
    const btn = $("rebuildJourneysBtn");
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const r = await fetch("/api/journeys/rebuild", { method: "POST" });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) { clearSelectedTrip(); applyDashboard(j.dashboard); showToast(j.skipped ? "No usable snapshots. Retained " + j.retained + " trips." : "Journeys rebuilt.", j.skipped ? "info" : "success"); }
      else showToast(j.error || `Rebuild failed (HTTP ${r.status}).`, "warning");
    } catch {
      showToast("Network error while rebuilding journeys.", "danger");
    } finally {
      btn.disabled = false;
    }
  };
  $("tripForm").onsubmit = async (e) => {
    e.preventDefault();
    if (demoMode) return showToast("Exit Demo Mode to save real trips.", "info");
    if (!editor || pendingSelection || editor.vehicle !== state.vehicleId || editor.selection !== state.selectedTrip || isPrivacyMode()) return;
    const submitBtn = e.submitter || $("tripForm").querySelector("button[type='submit']");
    if (submitBtn?.disabled) return;
    if (submitBtn) submitBtn.disabled = true;
    const target = editor;
    const editId = target.trip?.id;
    const payload = tripFields();
    if (!Number.isFinite(payload.distance_km) || payload.distance_km < 0) { submitBtn && (submitBtn.disabled = false); return showToast("Distance cannot be negative.", "warning"); }
    if (payload.duration_min != null && (!Number.isFinite(payload.duration_min) || payload.duration_min < 0)) { submitBtn && (submitBtn.disabled = false); return showToast("Duration cannot be negative.", "warning"); }
    if (payload.trip_cost != null && (!Number.isFinite(payload.trip_cost) || payload.trip_cost < 0)) { submitBtn && (submitBtn.disabled = false); return showToast("Trip cost cannot be negative.", "warning"); }
    if ((payload.start_lat == null) !== (payload.start_lon == null)) { submitBtn && (submitBtn.disabled = false); return showToast("Enter both Start Lat and Start Lon (or leave both blank).", "warning"); }
    if ((payload.end_lat == null) !== (payload.end_lon == null)) { submitBtn && (submitBtn.disabled = false); return showToast("Enter both End Lat and End Lon (or leave both blank).", "warning"); }
    if (payload.start_time && payload.end_time && parseIstMs(payload.end_time) < parseIstMs(payload.start_time)) {
      submitBtn && (submitBtn.disabled = false);
      return showToast("End time cannot be earlier than start time.", "warning");
    }
    try {
      if (editId) {
        for (const key of Object.keys(payload)) if (payload[key] === target.initial[key]) delete payload[key];
        payload.revision = target.trip.revision;
        const src = target.trip.source;
        const r = await fetch(`/api/journeys/${encodeURIComponent(editId)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ...payload, source: src }),
        });
        if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
        const j = await r.json().catch(() => ({}));
        if (!r.ok) { showToast(j.error || "Could not update trip.", "danger"); return; }
        if (target !== editor || pendingSelection || target.selection !== state.selectedTrip || isPrivacyMode()) return;
        void closeOverlay("tripModal", { force: true, silent: true }); $("tripForm").reset(); $("tripEditId").value = "";
        if (j.dashboard) applyDashboard(j.dashboard);
        showToast("Trip updated.", "success");
        await loadTripDetail(Number(editId), src);
      } else {
        const res = await smartWrite("/api/trips", "POST", payload, showToast);
        if (!res.ok && !res.queued) { showToast(res.json?.error || "Could not save trip.", "danger"); return; }
        if (target !== editor || pendingSelection || isPrivacyMode()) return;
        void closeOverlay("tripModal", { force: true, silent: true }); $("tripForm").reset();
        if (res.json?.dashboard) { applyDashboard(res.json.dashboard); showToast("Trip saved.", "success"); }
      }
    } catch {
      showToast("Network error while saving trip.", "danger");
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  };
  $("saveJourneyMetaBtn").onclick = async () => {
    if (!state.selectedTrip) return;
    if (demoMode) return showToast("Exit Demo Mode to edit real trip notes.", "info");
    if (isPrivacyMode()) return showToast("Disable Privacy Mode before editing trip notes.", "info");
    const btn = $("saveJourneyMetaBtn");
    btn.disabled = true;
    try {
      const sel = state.selectedTrip;
      const body = { source: sel.source, revision: currentTripDetail?.revision, label: $("journeyLabelInput").value, notes: $("journeyNotesInput").value };
      const r = await fetch(`/api/journeys/${sel.id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (sel !== state.selectedTrip || pendingSelection || isPrivacyMode()) return;
      if (r.ok) {
        if (j.trip) currentTripDetail = { ...j.trip, source: sel.source };
        showToast("Trip notes saved.", "success");
        if (j.dashboard) applyDashboard(j.dashboard);
        else fetchDashboard();
      }
      else showToast(j.error || "Could not save trip notes.", "danger");
    } catch { showToast("Network error saving trip notes.", "danger"); }
    finally { btn.disabled = isPrivacyMode() || !currentTripDetail; }
  };
  $("hideTripBtn")?.addEventListener("click", async () => {
    if (!state.selectedTrip || state.selectedTrip.source !== "bluelink") return;
    if (demoMode) return showToast("Exit Demo Mode to hide trips.", "info");
    const sel = state.selectedTrip;
    if (!await confirmDialog({ title: "Hide this trip?", body: "Hide this drive from Trip Log and analytics? Raw telemetry stays intact and you can restore it anytime.", confirmText: "Hide Trip", destructive: true })) return;
    if (sel !== state.selectedTrip || pendingSelection || isPrivacyMode()) return;
    const btn = $("hideTripBtn");
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const r = await fetch(`/api/journeys/${state.selectedTrip.id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ source: "bluelink", hidden: true, revision: currentTripDetail?.revision }) });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (sel !== state.selectedTrip || pendingSelection || isPrivacyMode()) return;
      if (r.ok && j.dashboard) {
        clearSelectedTrip();
        applyDashboard(j.dashboard);
        showToast("Trip hidden from Trip Log.", "info");
      } else showToast(j.error || `Hide failed (HTTP ${r.status}).`, "warning");
    } catch {
      showToast("Network error while hiding trip.", "danger");
    } finally {
      btn.disabled = false;
    }
  });
  $("deleteTripBtn").onclick = async () => {
    if (!state.selectedTrip || state.selectedTrip.source === "bluelink") return;
    if (demoMode) return showToast("Exit Demo Mode to delete trips.", "info");
    const sel = state.selectedTrip;
    if (!await confirmDialog({ title: "Delete manual trip?", body: "Move this trip to Trash? You can undo right away.", confirmText: "Move to Trash", destructive: true })) return;
    if (sel !== state.selectedTrip || pendingSelection || isPrivacyMode()) return;
    const btn = $("deleteTripBtn");
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const deletedTripId = state.selectedTrip.id;
      const r = await fetch(`/api/trips/${deletedTripId}`, { method: "DELETE" });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (sel !== state.selectedTrip || pendingSelection || isPrivacyMode()) return;
      if (r.ok && j.dashboard) {
        clearSelectedTrip();
        applyDashboard(j.dashboard);
        undoDeleteToast("Trip moved to Trash.", "external_trips", deletedTripId);
      }
      else showToast(j.error || `Delete failed (HTTP ${r.status}).`, "warning");
    } catch {
      showToast("Network error while deleting trip.", "danger");
    } finally {
      btn.disabled = false;
    }
  };

  $("vaultEmergencyBtn")?.addEventListener("click", () => {
    openFeaturesSubTab("safety");
    setTimeout(() => $("emergencyCardForm")?.scrollIntoView?.({ behavior: "smooth", block: "center" }), 80);
  });
  document.querySelectorAll("[data-doc-filter]").forEach((b) => b.onclick = () => {
    docStatusFilter = b.dataset.docFilter || "all";
    renderVault();
  });
  $("docSearchInput")?.addEventListener("input", debounce(renderVault, 180));
  $("docCancelBtn")?.addEventListener("click", resetDocForm);
  $("docIssue")?.addEventListener("change", () => {
    if ($("docExpiry")) $("docExpiry").min = $("docIssue").value || "";
  });
  $("docForm").onsubmit = async (e) => {
    e.preventDefault();
    if (demoMode) return showToast("Exit Demo Mode to save real documents.", "info");
    const title = $("docTitle").value.trim();
    if (!title) {
      $("docTitle").setAttribute("aria-invalid", "true");
      return showToast("Enter a document title.", "warning");
    }
    $("docTitle").removeAttribute("aria-invalid");
    const issueDate = $("docIssue").value;
    const expiryDate = $("docExpiry").value;
    if (issueDate && expiryDate && expiryDate < issueDate) {
      $("docExpiry").setAttribute("aria-invalid", "true");
      return showToast("Expiry date must be on or after the issue date.", "warning");
    }
    $("docExpiry").removeAttribute("aria-invalid");
    const editId = $("docEditId")?.value;
    if (editId) {
      const btn = $("docForm").querySelector('button[type="submit"]');
      if (btn?.disabled) return;
      if (btn) btn.disabled = true;
      try {
        const res = await smartWrite(`/api/documents/${editId}`, "PATCH", {
          title,
          doc_type: $("docType").value,
          doc_number: $("docNumber").value.trim(),
          issue_date: issueDate,
          expiry_date: expiryDate,
          notes: $("docNotes").value.trim(),
        }, showToast);
        if (!res.ok && !res.queued) { showToast(res.json?.error || `Update failed (HTTP ${res.status}).`, "danger"); return; }
        resetDocForm();
        if (res.json?.dashboard) { applyDashboard(res.json.dashboard); showToast("Document updated.", "success"); }
      } finally {
        if (btn) btn.disabled = false;
      }
      return;
    }
    if (!navigator.onLine) {
      showToast($("docFile").files[0] ? "Document uploads require an internet connection — try again when online." : "Offline — connect to save documents to the Glovebox.", "warning");
      return;
    }
    const btn = $("docForm").querySelector('button[type="submit"]');
    if (btn?.disabled) return;
    if (btn) btn.disabled = true;
    try {
      const fd = new FormData();
      fd.append("vehicle_id", String(state.vehicleId));
      fd.append("title", title); fd.append("doc_type", $("docType").value); fd.append("doc_number", $("docNumber").value);
      fd.append("issue_date", issueDate); fd.append("expiry_date", expiryDate); fd.append("notes", $("docNotes").value);
      if ($("docFile").files[0]) fd.append("file", $("docFile").files[0]);
      const r = await uploadOnce("/api/documents", "POST", fd);
      const j = r.json;
      if (r.ok && !j.dashboard) { resetDocForm(); void fetchDashboard(); return; }
      if (r.ok && j.dashboard) { resetDocForm(); applyDashboard(j.dashboard); showToast("Document saved to Glovebox.", "success"); }
      else showToast(j.error || `Upload failed (HTTP ${r.status}).`, "danger");
    } catch { showToast("Document upload failed — check connection.", "danger"); }
    finally { if (btn) btn.disabled = false; }
  };
  $("tyreCancelBtn")?.addEventListener("click", resetTyreForm);
  $("tyreCopyLastBtn")?.addEventListener("click", () => {
    const last = (state.data?.tyre_logs || [])[0];
    if (!last) return showToast("No previous tyre check to copy.", "info");
    $("tyreFL").value = last.fl_psi ?? ""; $("tyreFR").value = last.fr_psi ?? ""; $("tyreRL").value = last.rl_psi ?? ""; $("tyreRR").value = last.rr_psi ?? "";
    $("tyreSpare").value = last.spare_psi ?? "";
    $("treadFL").value = last.fl_tread_mm ?? ""; $("treadFR").value = last.fr_tread_mm ?? ""; $("treadRL").value = last.rl_tread_mm ?? ""; $("treadRR").value = last.rr_tread_mm ?? "";
    const isBluelinkVeh = state.data?.smart?.is_bluelink_vehicle !== false;
    if (isBluelinkVeh && state.data?.latest?.odometer_km) $("tyreOdo").value = state.data.latest.odometer_km;
    showToast("Copied readings from last tyre check.", "info");
  });
  $("tyreForm").onsubmit = async (e) => {
    e.preventDefault();
    if (demoMode) return showToast("Exit Demo Mode to save real tyre logs.", "info");
    const evType = $("tyreEventType").value;
    const psiIds = ["tyreFL", "tyreFR", "tyreRL", "tyreRR", "tyreSpare"];
    const treadIds = ["treadFL", "treadFR", "treadRL", "treadRR"];
    for (const id of psiIds) {
      const raw = $(id)?.value?.trim();
      if (raw !== "") {
        const v = Number(raw);
        if (!Number.isFinite(v) || v < 0 || v > 80) { $(id).setAttribute("aria-invalid", "true"); return showToast("PSI values must be between 0 and 80.", "warning"); }
        $(id).removeAttribute("aria-invalid");
      }
    }
    for (const id of treadIds) {
      const raw = $(id)?.value?.trim();
      if (raw !== "") {
        const v = Number(raw);
        if (!Number.isFinite(v) || v < 0 || v > 20) { $(id).setAttribute("aria-invalid", "true"); return showToast("Tread depth must be between 0 and 20 mm.", "warning"); }
        $(id).removeAttribute("aria-invalid");
      }
    }
    const hasMeasurement = [...psiIds, ...treadIds].some((id) => $(id)?.value?.trim() !== "");
    const hasNotes = Boolean($("tyreNotes").value.trim());
    const serviceEvent = ["rotation", "alignment", "balancing", "puncture", "replacement"].includes(evType);
    if (!hasMeasurement && !hasNotes && !serviceEvent) {
      return showToast("Enter at least one PSI/tread reading or note before saving.", "warning");
    }
    const submitBtn = e.submitter || $("tyreForm").querySelector("button[type='submit']");
    if (submitBtn?.disabled) return;
    if (submitBtn) submitBtn.disabled = true;
    const editId = $("tyreEditId")?.value;
    const isBluelinkVeh = state.data?.smart?.is_bluelink_vehicle !== false;
    try {
      const payload = {
        vehicle_id: state.vehicleId,
        event_type: evType,
        event_time: fromLocalInputVal($("tyreTime")?.value),
        odometer_km: $("tyreOdo").value !== "" ? $("tyreOdo").value : (isBluelinkVeh && !editId ? (state.data?.latest?.odometer_km ?? null) : null),
        fl_psi: $("tyreFL").value, fr_psi: $("tyreFR").value, rl_psi: $("tyreRL").value, rr_psi: $("tyreRR").value, spare_psi: $("tyreSpare").value,
        fl_tread_mm: $("treadFL").value, fr_tread_mm: $("treadFR").value, rl_tread_mm: $("treadRL").value, rr_tread_mm: $("treadRR").value,
        notes: $("tyreNotes").value,
      };
      const res = await smartWrite(editId ? `/api/tyres/${editId}` : "/api/tyres", editId ? "PATCH" : "POST", payload, showToast);
      if (!res.ok && !res.queued) { showToast(res.json?.error || "Could not save tyre log.", "danger"); return; }
      resetTyreForm();
      if (res.json?.dashboard) { applyDashboard(res.json.dashboard); showToast(editId ? "Tyre log updated." : "Tyre log saved.", "success"); }
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  };
  $("tyreSpecPresetBtn")?.addEventListener("click", () => {
    $("tyreFL").value = 33; $("tyreFR").value = 33; $("tyreRL").value = 32; $("tyreRR").value = 32;
    const isBluelinkVeh = state.data?.smart?.is_bluelink_vehicle !== false;
    if (isBluelinkVeh && state.data?.latest?.odometer_km) $("tyreOdo").value = state.data.latest.odometer_km;
    showToast("Venue spec 33/33/32/32 PSI applied.", "info");
  });
  $("seedRemindersBtn")?.addEventListener("click", async () => {
    if (demoMode) return showToast("Exit Demo Mode to seed reminders.", "info");
    const btn = $("seedRemindersBtn");
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const r = await fetch("/api/reminders/seed-defaults", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ vehicle_id: Number(state.vehicleId || 1) }) });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) { applyDashboard(j.dashboard); showToast(`Loaded ${j.added ?? 0} default reminder(s).`, "success"); }
      else showToast(j.error || "Could not seed reminders.", "danger");
    } catch {
      showToast("Network error while seeding reminders.", "danger");
    } finally {
      btn.disabled = false;
    }
  });
  document.querySelectorAll("[data-rem-filter]").forEach((b) => b.onclick = () => {
    state.remFilter = b.dataset.remFilter;
    renderHealth();
  });
  $("remCancelBtn")?.addEventListener("click", resetReminderForm);
  $("reminderForm").onsubmit = async (e) => {
    e.preventDefault();
    if (demoMode) return showToast("Exit Demo Mode to save real reminders.", "info");
    const rTitle = $("remTitle").value.trim();
    if (!rTitle) {
      $("remTitle").setAttribute("aria-invalid", "true");
      return showToast("Enter a reminder title.", "warning");
    }
    $("remTitle").removeAttribute("aria-invalid");
    const dueOdo = $("remDueOdo").value.trim();
    const dueDate = $("remDueDate").value;
    if (!dueOdo && !dueDate) {
      $("remDueOdo").setAttribute("aria-invalid", "true");
      $("remDueDate").setAttribute("aria-invalid", "true");
      return showToast("Enter a due odometer km, a due date, or both.", "warning");
    }
    $("remDueOdo").removeAttribute("aria-invalid");
    $("remDueDate").removeAttribute("aria-invalid");
    const submitBtn = e.submitter || $("reminderForm").querySelector("button[type='submit']");
    if (submitBtn?.disabled) return;
    if (submitBtn) submitBtn.disabled = true;
    const editId = $("remEditId")?.value;
    try {
      const payload = {
        vehicle_id: state.vehicleId,
        title: rTitle,
        category: $("remCategory").value,
        due_odo_km: dueOdo !== "" ? dueOdo : null,
        due_date: dueDate || null,
        repeat_km: $("remRepKm").value || 0,
        repeat_months: $("remRepMo").value || 0,
        notes: $("remNotes").value,
      };
      const res = await smartWrite(editId ? `/api/reminders/${editId}` : "/api/reminders", editId ? "PATCH" : "POST", payload, showToast);
      if (!res.ok && !res.queued) { showToast(res.json?.error || "Could not save reminder.", "danger"); return; }
      resetReminderForm();
      if (res.json?.dashboard) { applyDashboard(res.json.dashboard); showToast(editId ? "Reminder updated." : "Reminder created.", "success"); }
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  };
  $("openAddVehicleBtn").onclick = resetVehicleModal;
  $("closeVehicleModalBtn").onclick = () => void closeOverlay("vehicleModal");
  $("vehicleForm").onsubmit = async (e) => {
    e.preventDefault();
    if (demoMode) return showToast("Exit Demo Mode to edit vehicles.", "info");
    const vName = $("vehName").value.trim();
    if (!vName) { $("vehName").setAttribute("aria-invalid", "true"); return showToast("Enter a vehicle name.", "warning"); }
    $("vehName").removeAttribute("aria-invalid");
    const vYear = Number($("vehYear").value);
    const vTank = Number($("vehTank").value);
    if (!Number.isFinite(vYear) || vYear < 1950 || vYear > 2100) {
      $("vehYear").setAttribute("aria-invalid", "true");
      return showToast("Enter a valid year (1950–2100).", "warning");
    }
    $("vehYear").removeAttribute("aria-invalid");
    if (!Number.isFinite(vTank) || vTank < 0.5 || vTank > 200) {
      $("vehTank").setAttribute("aria-invalid", "true");
      return showToast("Enter a valid tank capacity (0.5–200 L).", "warning");
    }
    $("vehTank").removeAttribute("aria-invalid");
    const submitBtn = e.submitter || $("vehicleForm").querySelector("button[type='submit']");
    if (submitBtn?.disabled) return;
    if (submitBtn) submitBtn.disabled = true;
    try {
      const vid = $("vehEditId").value;
      const r = await fetch(vid ? `/api/vehicles/${vid}` : "/api/vehicles", {
        method: vid ? "PATCH" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: vName, make: $("vehMake").value.trim(), model: $("vehModel").value.trim(), year: vYear, plate: $("vehPlate").value.trim(), tank_capacity_l: vTank }),
      });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) { void closeOverlay("vehicleModal", { force: true, silent: true }); $("vehicleForm").reset(); $("vehEditId").value = ""; applyDashboard(j.dashboard); showToast(vid ? "Vehicle updated." : "Vehicle added.", "success"); }
      else showToast(j.error || `Vehicle save failed (HTTP ${r.status}).`, "danger");
    } catch {
      showToast("Network error while saving vehicle.", "danger");
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  };

  const fmtFileMeta = (inputId, metaId) => {
    const f = $(inputId)?.files?.[0];
    const el = $(metaId);
    if (!el) return;
    if (!f) { el.classList.add("hidden"); el.textContent = ""; return; }
    const kb = Math.max(1, Math.round(f.size / 1024));
    el.textContent = `${f.name} · ${kb >= 1024 ? `${(kb / 1024).toFixed(1)} MB` : `${kb} KB`}`;
    el.classList.remove("hidden");
  };
  $("fuelioCsvFile")?.addEventListener("change", () => fmtFileMeta("fuelioCsvFile", "fuelioFileMeta"));
  $("restoreZipFile")?.addEventListener("change", () => fmtFileMeta("restoreZipFile", "zipFileMeta"));
  $("rptTripsCsvTile")?.addEventListener("click", (e) => {
    if (demoMode) { e.preventDefault(); showToast("Exit Demo Mode to export real CSV data.", "info"); }
  });
  $("importFuelioBtn").onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to import CSV data.", "info");
    const f = $("fuelioCsvFile").files[0];
    if (!f) return showToast("Choose a CSV backup file first.", "warning");
    const btn = $("importFuelioBtn"); btn.disabled = true;
    try {
      const vehicle = state.data?.fuelio?.vehicles?.find(v => String(v.id) === String(state.vehicleId || 1));
      if (!vehicle || pendingSelection) return showToast("Select a vehicle first.", "warning");
      const fd = new FormData(); fd.append("file", f); fd.append("vehicle_id", String(vehicle.id));
      const preview = await fetch("/api/fuelio/import?preview=1", {method:"POST", body:fd});
      const plan = await preview.json();
      if (!preview.ok || !plan.counts) return showToast(plan.error || "Check history format.", "warning");
      const counts = plan.counts;
      if (!await confirmDialog({title:"Import history", body:`Add ${counts.refuels_imported} fills to ${vehicle.name} (#${vehicle.id})? ${counts.duplicates} duplicate fills skipped. Up to ${counts.trips_imported} trips, ${counts.costs_imported} costs and ${counts.stations_imported} saved stations. Vehicle details stay unchanged.`, confirmText:"Import history"})) return;
      if (pendingSelection || String(vehicle.id) !== String(state.vehicleId || 1)) return showToast("Vehicle changed. Review the import again.", "warning");
      const r = await fetch("/api/fuelio/import", { method: "POST", body: fd });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.dashboard) { $("fuelioCsvFile").value = ""; applyDashboard(j.dashboard); showToast(`Imported ${j.counts.refuels_imported} fill-ups, ${j.counts.trips_imported} trips.`, "success"); }
      else showToast(j.error || `Import failed (HTTP ${r.status}).`, "danger");
    } catch {
      showToast("Network error while importing CSV.", "danger");
    } finally { btn.disabled = false; }
  };
  if ($("restoreZipBtn")) $("restoreZipBtn").onclick = async () => {
    if (demoMode) return showToast("Exit Demo Mode to restore a backup.", "info");
    const f = $("restoreZipFile").files[0];
    if (!f) return showToast("Choose a .zip backup archive first.", "warning");
    if (!await confirmDialog({ title: "Restore ZIP backup?", body: "Current database will be backed up safely first before restoring from this archive.", confirmText: "Restore Backup", destructive: true })) return;
    const btn = $("restoreZipBtn"); btn.disabled = true;
    try {
      const fd = new FormData(); fd.append("file", f);
      const r = await fetch("/api/backup/restore", { method: "POST", body: fd });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.reload) return location.reload();
      if (r.ok && j.dashboard) { $("restoreZipFile").value = ""; applyDashboard(j.dashboard); showToast(`Restored! Safety backup: ${j.safety_backup}`, "success"); }
      else showToast(j.error || `Restore failed (HTTP ${r.status}).`, "danger");
    } catch {
      showToast("Network error while restoring backup.", "danger");
    } finally { btn.disabled = false; }
  };

  $("openTrashBtn").onclick = () => openTrash();
  $("closeTrashBtn").onclick = closeTrash;
  $("openCmdBtn").onclick = openCmd;
  $("openCmdBtnTop").onclick = openCmd;
  $("closeCmdBtn").onclick = () => void closeOverlay("cmdModal", { force: true });
  $("cmdSearchInput").oninput = debounce((e) => void runCmdSearch(e.target.value), 160);
  $("cmdSearchInput").addEventListener("keydown", (e) => {
    const selectable = cmdActions.map((x, i) => ({ x, i })).filter(({ x }) => x.kind !== "math").map(({ i }) => i);
    if (!selectable.length) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const pos = selectable.indexOf(cmdActiveIdx);
      const next = e.key === "ArrowDown"
        ? (pos + 1) % selectable.length
        : (pos <= 0 ? selectable.length - 1 : pos - 1);
      cmdActiveIdx = selectable[next];
      syncCmdActive();
    } else if (e.key === "Enter" && cmdActiveIdx >= 0) {
      e.preventDefault();
      const act = cmdActions[cmdActiveIdx]?.act;
      void closeOverlay("cmdModal", { force: true, silent: true }).then(() => act?.());
    }
  });
  $("closeRawModalBtn").onclick = () => void closeOverlay("rawModal", { force: true });

  $("openSettingsBtn").onclick = openSettingsModal;
  $("closeSettingsBtn").onclick = () => void closeOverlay("settingsModal");
  document.querySelectorAll("[data-settings-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchSettingsTab(btn.dataset.settingsTab));
  });
  $("settingsForm")?.addEventListener("input", updateSettingsDirty);
  $("settingsForm")?.addEventListener("change", updateSettingsDirty);
  $("resetSettingsDefaultsBtn")?.addEventListener("click", async () => {
    if (!await confirmDialog({ title: "Reset settings to defaults?", body: "All polling and alert thresholds will be populated with safe factory defaults. Click Save Settings to apply.", confirmText: "Load Defaults" })) return;
    $("setDrivingInt").value = SETTINGS_DEFAULTS.driving_interval_s;
    $("setIdleInt").value = SETTINGS_DEFAULTS.idle_interval_s;
    $("setParkedInt").value = SETTINGS_DEFAULTS.parked_interval_s;
    $("setSleepInt").value = SETTINGS_DEFAULTS.sleep_interval_s;
    $("setForceCooldown").value = SETTINGS_DEFAULTS.force_cooldown_s;
    $("setTankCap").value = SETTINGS_DEFAULTS.tank_capacity_l;
    $("setJourneyGap").value = SETTINGS_DEFAULTS.journey_gap_min;
    $("setRefuelJump").value = SETTINGS_DEFAULTS.refuel_jump_pct;
    $("setLow12v").value = SETTINGS_DEFAULTS.low_12v_alert_pct;
    $("setDustAlert").value = SETTINGS_DEFAULTS.high_dust_alert;
    $("setBudget").value = SETTINGS_DEFAULTS.monthly_budget_inr;
    $("setWorkRate").value = SETTINGS_DEFAULTS.reimburse_rate_per_km;
    $("setMergeStop").value = SETTINGS_DEFAULTS.merge_stop_gap_min;
    if ($("setTrackWork")) $("setTrackWork").checked = SETTINGS_DEFAULTS.track_business_mileage;
    if ($("setQuietHours")) $("setQuietHours").checked = SETTINGS_DEFAULTS.notify_quiet_hours;
    updateSettingsDirty();
    showToast("Defaults loaded — click Save Settings to apply.", "info");
  });
  $("enableBrowserNotifyBtn")?.addEventListener("click", async () => {
    if (typeof window === "undefined" || !("Notification" in window)) {
      return showToast("Browser notifications are not supported on this device.", "warning");
    }
    const perm = Notification.permission === "granted" ? "granted" : await Notification.requestPermission();
    const bnb = $("enableBrowserNotifyBtn");
    if (perm === "granted") {
      if (bnb) { bnb.textContent = "Browser Alerts: On"; bnb.classList.add("badge-ok"); }
      try {
        new Notification("Venue HX8 Hub - Browser Alerts Ready", {
          body: "You will be notified immediately when the parked car is unlocked or has a door/window open.",
        });
      } catch {}
      showToast("Browser security alerts enabled!", "success");
    } else {
      if (bnb) bnb.textContent = perm === "denied" ? "Browser Alerts: Blocked" : "Enable Browser Alerts";
      showToast("Browser notification permission not granted.", "warning");
    }
  });
  $("previewNotifyBtn")?.addEventListener("click", async () => {
    const alertType = $("testAlertTypeSel")?.value || "test";
    const out = $("notifyTestResult");
    const btn = $("previewNotifyBtn");
    if (demoMode) {
      const label = $("testAlertTypeSel")?.selectedOptions?.[0]?.textContent || alertType;
      const prio = /critical/i.test(label) ? "critical" : /warning/i.test(label) ? "warning" : /info/i.test(label) ? "info" : "default";
      if (out) {
        out.classList.remove("hidden");
        out.className = "text-[11px] leading-snug text-muted";
        out.innerHTML = `<strong class="text-primary">${esc(label)}</strong> <span class="badge ${prio === "critical" ? "badge-danger" : prio === "warning" ? "badge-warn" : ""}">${esc(prio)}</span><br>Simulated preview in Demo Mode — exit demo to send a live notification.`;
      }
      return;
    }
    if (btn?.disabled) return;
    if (btn) btn.disabled = true;
    try {
      const r = await fetch("/api/notifications/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ alert_type: alertType, preview: true }),
      });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      if (out) {
        out.classList.remove("hidden");
        out.className = "text-[11px] leading-snug text-muted";
        if (r.ok && j.title) {
          const qNote = j.suppressed_by_quiet_hours
            ? "Auto-rule muted right now (quiet hours 22:00–07:00 IST)."
            : j.priority === "critical"
              ? "Critical priority — bypasses quiet hours."
              : "Would send immediately right now.";
          out.innerHTML = `<strong class="text-primary">${esc(j.title)}</strong> <span class="badge ${j.priority === "critical" ? "badge-danger" : j.priority === "warning" ? "badge-warn" : ""}">${esc(j.priority || "default")}</span><br>${esc(j.body || "")}<br><span class="${j.suppressed_by_quiet_hours ? "text-warn" : "text-ok"}">${esc(qNote)}</span>`;
        } else {
          out.textContent = j.error || "Unable to preview alert.";
        }
      }
    } catch {
      if (out) { out.classList.remove("hidden"); out.textContent = "Network error while previewing alert."; }
    } finally {
      if (btn) btn.disabled = false;
    }
  });
  $("testNotifyBtn")?.addEventListener("click", async () => {
    if (demoMode) return showToast("Exit demo to send live alerts. Use Preview to inspect alert types.", "info");
    const btn = $("testNotifyBtn");
    const out = $("notifyTestResult");
    const alertType = $("testAlertTypeSel")?.value || "test";
    if (btn?.disabled) return;
    if (btn) btn.disabled = true;
    try {
      const r = await fetch("/api/notifications/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ alert_type: alertType, preview: false }),
      });
      if (r.status === 401 && !demoMode) { window.location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      const via = Array.isArray(j.sent_via) && j.sent_via.length ? j.sent_via.join(", ") : "";
      const errs = Array.isArray(j.errors) && j.errors.length ? j.errors.join("; ") : "";
      const msg = r.ok
        ? `Sent via ${via || "configured channel"}${errs ? ` (partial errors: ${errs})` : ""}.`
        : `${j.error || "Alert delivery failed."}${errs ? ` (${errs})` : ""}`;
      if (out) {
        out.classList.remove("hidden");
        out.className = `text-[11px] leading-snug ${r.ok && !errs ? "text-ok" : "text-warn"}`;
        out.textContent = msg;
      }
      showToast(msg, r.ok && !errs ? "success" : "warning");
    } catch {
      showToast("Network error while sending test alert.", "danger");
    } finally {
      if (btn) btn.disabled = false;
    }
  });
  $("uiModeToggleBtn")?.addEventListener("click", () => setUiModeOverride(isUiV2() ? "classic" : "v2"));
  $("drawerUiModeBtn")?.addEventListener("click", () => setUiModeOverride(isUiV2() ? "classic" : "v2"));
  $("setUiModeFollowBtn")?.addEventListener("click", () => setUiModeOverride(null));
  $("setUiModeClassicBtn")?.addEventListener("click", () => setUiModeOverride("classic"));
  $("setUiModeV2Btn")?.addEventListener("click", () => setUiModeOverride("v2"));
  $("settingsForm").onsubmit = async (e) => {
    e.preventDefault();
    if (demoMode) return showToast("Exit demo to change settings.", "info");
    const changes = { parked_interval_s: Number($("setParkedInt").value), driving_interval_s: Number($("setDrivingInt").value), idle_interval_s: Number($("setIdleInt").value), sleep_interval_s: Number($("setSleepInt").value), force_cooldown_s: Number($("setForceCooldown").value), tank_capacity_l: Number($("setTankCap").value), journey_gap_min: Number($("setJourneyGap").value), refuel_jump_pct: Number($("setRefuelJump").value), low_12v_alert_pct: Number($("setLow12v").value), high_dust_alert: Number($("setDustAlert").value), monthly_budget_inr: Number($("setBudget").value), reimburse_rate_per_km: Number($("setWorkRate").value), merge_stop_gap_min: Number($("setMergeStop").value), track_business_mileage: Boolean($("setTrackWork")?.checked), notify_quiet_hours: Boolean($("setQuietHours")?.checked) };
    const previous = state.data.settings;
    if ((previous.journey_gap_min !== changes.journey_gap_min || previous.merge_stop_gap_min !== changes.merge_stop_gap_min)
        && !await confirmRebuild(changes.journey_gap_min, changes.merge_stop_gap_min)) return;
    if (await savePollingSettings(changes, "Settings saved.")) void closeOverlay("settingsModal", { force: true, silent: true });
  };

  // Power-user keyboard shortcuts (R, P, T, F, /, ?, 1-9, Ctrl/Cmd+K, Esc)
  window.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openCmd(); return; }
    if (handleOverlayKeydown(e)) return;
    if (document.querySelector("dialog[open]")) return;
    if (e.key === "Escape") {
      if (!$("freshnessPopover")?.classList.contains("hidden")) {
        $("freshnessPopover")?.classList.add("hidden");
        $("freshnessPopover")?.classList.remove("is-mobile-open");
        $("freshnessTrigger")?.setAttribute("aria-expanded", "false");
        $("mobileSync")?.setAttribute("aria-expanded", "false");
      }
      closeFabMenu();
      return;
    }
    const tag = (document.activeElement?.tagName || "").toUpperCase();
    const typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || document.activeElement?.isContentEditable;
    if (typing || e.ctrlKey || e.metaKey || e.altKey) return;
    const k = e.key.toLowerCase();
    if (k === "r") { e.preventDefault(); $("refreshCachedBtn")?.click(); }
    else if (k === "p") { e.preventDefault(); togglePrivacy(); }
    else if (k === "t") { e.preventDefault(); cycleTheme(); showToast("Theme updated.", "info"); }
    else if (k === "f") { e.preventDefault(); openRefuelModal(null, false); }
    else if (e.key === "?") { e.preventDefault(); openShortcutSheet(); }
    else if ((k === "j" || k === "k") && state.activeTab === "timeline") {
      const cards = Array.from(document.querySelectorAll("#timelineContainer .tl-event-card.is-clickable"));
      if (cards.length) {
        e.preventDefault();
        const cur = cards.indexOf(document.activeElement);
        const next = k === "j" ? Math.min(cards.length - 1, cur + 1) : Math.max(0, cur <= 0 ? 0 : cur - 1);
        cards[next]?.focus();
        cards[next]?.scrollIntoView({ block: "nearest" });
      }
    }
    else if ((k === "j" || k === "k") && state.activeTab === "journeys" && state.activeTripSub === "list") {
      const cards = Array.from(document.querySelectorAll("#tripsGroupedList [data-tid]")).filter((c) => !c.closest("details:not([open])"));
      if (cards.length) {
        e.preventDefault();
        const cur = cards.findIndex((c) => Number(c.dataset.tid) === state.selectedTrip?.id && c.dataset.tsrc === state.selectedTrip?.source);
        const next = k === "j" ? Math.min(cards.length - 1, cur + 1) : Math.max(0, cur <= 0 ? 0 : cur - 1);
        cards[next]?.click();
        cards[next]?.scrollIntoView({ block: "nearest" });
      }
    }
    else if (/^[1-9]$/.test(e.key)) {
      const targetTab = TAB_SHORTCUT_ORDER[Number(e.key) - 1];
      if (targetTab) { e.preventDefault(); switchTab(targetTab); }
    }
    else if (e.key === "/") {
      e.preventDefault();
      const map = { fuel: "fuelSearchInput", journeys: "tripSearchInput", timeline: "tlSearchInput", reports: "snapshotSearchInput", costs: "costSearchInput", vault: "docSearchInput", guide: "guideSearchInput", features: "featSearchInput" };
      const target = map[state.activeTab] ? $(map[state.activeTab]) : null;
      if (target) target.focus();
      else openCmd();
    }
  });
}

// Boot
initTheme();
applyUiMode(state.activeTab || "overview");
updateCountdowns();
onThemeChange(() => { if (state.data) { renderOverview(); if (state.activeTab === "smart") renderSmart(); if (state.activeTab === "costs") renderCosts(); if (state.activeTab === "fuel" && state.activeFuelSub === "charts") renderFuelCharts(); } });
wireEvents();
wireRemoteEvents();
wireFeaturesEvents(applyDashboard, showToast);
wireIndiaEvents(applyDashboard, showToast, () => currentTripDetail);
wireGuideEvents(() => state.data);
initAiAssistant({
  isEnabled: () => Boolean(state.data?.feature_flags?.ai_assistant),
  isDemo: () => demoMode,
  showToast,
  getContext: () => ({
    active_tab: state.activeTab || "overview",
    active_period: state.period || "all",
    vehicle_id: state.vehicleId || state.data?.active_vehicle_id || null,
    selected_trip_id: currentTripDetail?.id ?? null,
    privacy_mode: isPrivacyMode(),
  }),
  handleAction: async (action, btn) => {
    const p = action?.payload || {};
    if (action.kind === "navigate_to_tab" && p.tab_id) {
      closeAiDrawer();
      switchTab(p.tab_id);
      return;
    }
    if (action.kind === "draft_fuel_log") {
      closeAiDrawer();
      openRefuelModal(null, false);
      if (p.cost_inr != null) $("refuelCost").value = p.cost_inr;
      if (p.liters_actual != null) $("refuelLiters").value = p.liters_actual;
      if (p.price_per_l != null) $("refuelPrice").value = p.price_per_l;
      if (p.odometer_km != null) $("refuelOdo").value = p.odometer_km;
      if (p.station) $("refuelStation").value = p.station;
      if (p.fuel_type) $("refuelType").value = p.fuel_type;
      if (typeof p.full_tank === "boolean") $("refuelFull").checked = p.full_tank;
      showToast("Draft fill-up loaded — review and tap Save.", "info");
      return;
    }
    if (action.kind === "draft_expense") {
      closeAiDrawer();
      switchTab("costs");
      if (p.amount_inr != null && $("costAmount")) $("costAmount").value = p.amount_inr;
      if (p.notes != null && $("costNotes")) $("costNotes").value = p.notes;
      const catSel = $("costCategory");
      if (catSel && p.category) {
        const opt = Array.from(catSel.options).find((o) => o.text.toLowerCase().includes(String(p.category).toLowerCase()));
        if (opt) catSel.value = opt.value;
      }
      $("costAmount")?.focus();
      showToast("Draft expense loaded — review and submit.", "info");
      return;
    }
    if (action.kind === "draft_reminder") {
      if (btn) btn.disabled = true;
      const r = await smartWrite("/api/reminders", {
        method: "POST",
        body: { title: p.title, due_date: p.due_date || null, due_odo_km: p.due_odo_km ?? null, notes: p.notes || "", vehicle_id: state.vehicleId || 1 },
        label: `Reminder: ${p.title}`,
      });
      if (r?.dashboard) applyDashboard(r.dashboard);
      if (btn) btn.textContent = r?.ok ? "Saved" : "Queued";
      showToast("Reminder saved.", "success");
      return;
    }
    if (action.kind === "draft_parking_note") {
      if (btn) btn.disabled = true;
      const r = await smartWrite("/api/parking-note", {
        method: "POST",
        body: { note: p.note, timer_min: p.timer_minutes || 0 },
        label: `Parking: ${p.note}`,
      });
      if (r?.dashboard) applyDashboard(r.dashboard);
      if (btn) btn.textContent = r?.ok ? "Saved" : "Queued";
      showToast("Parking note saved.", "success");
    }
  },
});
// Ensure cached AI insights clear whenever Privacy Mode is active
document.addEventListener("click", (e) => {
  if (e.target?.closest?.("#privacyToggleBtn") && isPrivacyMode()) clearAiHistoryForPrivacy();
});

const initParams = new URLSearchParams(window.location.search);
const initTab = initParams.get("tab");
if (initParams.get("demo") === "1") {
  document.querySelectorAll('#forgetPack, a[href="/static/offline.html"], #installHelp').forEach(el => el.remove());
  bootDemo();
}
else {
  initPWA(fetchDashboard);
  void fetchDashboard();
}
if (initTab) switchTab(initTab, false);
window.addEventListener("offline", () => { dashboardSyncError(true); updateCountdowns(); });
window.addEventListener("online", () => { updateCountdowns(); void fetchDashboard(); });
setInterval(() => fetchDashboard(false, true), 20000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) updateCountdowns();
  if (!document.hidden && !demoMode) fetchDashboard();
});
setInterval(() => {
  if (document.hidden) return;
  if (state.nextPollIn !== null && state.nextPollIn > 0) state.nextPollIn -= 1;
  if (state.forceCooldown > 0) state.forceCooldown -= 1;
  updateCountdowns();
}, 1000);
