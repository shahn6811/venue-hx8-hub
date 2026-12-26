import { $, esc, fmtDist, fmtEcon, fmtINR, state } from "./core.js";

const PARK_KEY = "venue_parking_note_offline";
const EM_KEY = "venue_emergency_card_offline";

function readLocalJson(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
}

function writeLocalJson(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {}
}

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
  const parts = [];

  if (flags.valet_guard !== false && data.valet_mode?.enabled) {
    const vm = data.valet_mode;
    const vAlerts = (vm.alerts || []).length;
    parts.push(`
      <div class="card px-4 py-3 text-xs flex flex-wrap items-center justify-between gap-2" style="border-color:var(--warn-border);background:var(--warn-bg)">
        <div>
          <strong class="text-warn">Valet / Service Guard ACTIVE</strong>
          <span class="text-secondary ml-2 tabular-nums">Cap ${vm.max_speed_kmh} km/h · Radius ${vm.radius_m}m · Driven ${vm.distance_driven_km ?? 0} km${vAlerts ? ` · <strong>${vAlerts} alert(s)</strong>` : ""}</span>
        </div>
        <button type="button" class="btn btn-sm" data-open-features="valet">Manage</button>
      </div>`);
  }

  const pNote = data.parking_note || readLocalJson(PARK_KEY, null);
  if (flags.parking_note !== false && pNote && (pNote.pillar || pNote.note || pNote.timer_ends_at)) {
    const timerTxt = pNote.timer_ends_at ? ` · ${formatTimerLeft(pNote.timer_ends_at)}` : "";
    parts.push(`
      <div class="card px-4 py-2.5 text-xs flex flex-wrap items-center justify-between gap-2">
        <div class="min-w-0">
          <span class="badge badge-accent mr-2">Parked Spot</span>
          <strong class="text-primary">${esc(pNote.pillar || "Saved")}</strong>
          ${pNote.note ? `<span class="text-secondary"> · ${esc(pNote.note)}</span>` : ""}
          <span class="text-muted tabular-nums">${esc(timerTxt)}</span>
        </div>
        <div class="flex gap-1.5">
          <button type="button" class="btn btn-sm" data-open-features="parking">Edit</button>
        </div>
      </div>`);
  }

  const bf = data.smart?.battery_forecast;
  if (flags.battery_forecast !== false && bf?.drop_pct_per_day != null) {
    const bad = bf.drop_pct_per_day > 2.8;
    parts.push(`
      <div class="card px-4 py-2.5 text-xs flex flex-wrap items-center justify-between gap-2">
        <div>
          <span class="badge ${bad ? "badge-warn" : "badge-ok"} mr-2">12V Forecast</span>
          <span class="text-primary font-medium tabular-nums">-${bf.drop_pct_per_day}% / day parked</span>
          <span class="text-muted"> · ${esc(bf.health_status)}${bf.days_to_warning != null ? ` · ~${bf.days_to_warning}d to ${bf.warning_threshold_pct}%` : ""}</span>
        </div>
      </div>`);
  }

  host.innerHTML = parts.join("");
  host.classList.toggle("hidden", parts.length === 0);
  host.querySelectorAll("[data-open-features]").forEach((b) => {
    b.onclick = () => document.querySelector('[data-tab="features"]')?.click();
  });
}

export function renderSmartExtras(data) {
  const sm = data?.smart || {};
  const bf = sm.battery_forecast;
  const bfBox = $("smBatteryForecastBody");
  if (bfBox) {
    if (!bf || bf.drop_pct_per_day == null) {
      bfBox.innerHTML = `<div class="text-xs text-muted">Need at least one continuous parked span (≥ 6h) to calculate %/day discharge rate.</div>`;
    } else {
      const warnCls = bf.drop_pct_per_day > 2.8 ? "text-danger" : bf.drop_pct_per_day > 1.2 ? "text-warn" : "text-ok";
      bfBox.innerHTML = `
        <div class="flex items-baseline justify-between gap-2">
          <div class="hero-num text-[26px] ${warnCls}">-${bf.drop_pct_per_day}% / day</div>
          <span class="badge ${bf.drop_pct_per_day > 1.2 ? "badge-warn" : "badge-ok"}">${esc(bf.health_status)}</span>
        </div>
        <div class="text-xs text-muted mt-1.5 tabular-nums">
          ${bf.days_to_warning != null ? `Est. ~<strong>${bf.days_to_warning} days</strong> until ${bf.warning_threshold_pct}% threshold` : "No warning forecast"} · ${bf.segments_analyzed} parked segment(s)
        </div>`;
    }
  }

  const chBox = $("smCityHighwayBody");
  const ch = sm.city_highway_split;
  if (chBox) {
    const modes = ch?.modes || [];
    if (!ch || !ch.total_classified_km) {
      chBox.innerHTML = `<div class="text-xs text-muted">Need timed trips with average speed to classify City vs Mixed vs Highway driving.</div>`;
    } else {
      chBox.innerHTML = modes.map((m) => `
        <div class="space-y-1 text-xs">
          <div class="flex justify-between tabular-nums">
            <span class="text-primary font-medium">${esc(m.label)}</span>
            <span class="text-muted">${m.pct}% · ${fmtDist(m.distance_km, 0)}${m.avg_kml ? ` · ${fmtEcon(m.avg_kml)}` : ""}</span>
          </div>
          <div class="range-bar-track"><div class="range-bar-fill" style="width:${Math.min(100, m.pct)}%;background:${m.key === "highway" ? "var(--ok)" : m.key === "mixed" ? "var(--accent)" : "var(--warn)"}"></div></div>
        </div>`).join("");
    }
  }
}

export function renderFeaturesPanel(data, onApplyDashboard, showToast) {
  if (!data) return;
  const flags = data.feature_flags || {};
  applyFeatureFlags(flags);
  renderHomeSmartStrip(data);
  renderSmartExtras(data);

  // Sync offline localStorage mirrors
  if (data.parking_note) writeLocalJson(PARK_KEY, data.parking_note);
  if (data.emergency_card) writeLocalJson(EM_KEY, data.emergency_card);

  // Feature Flags toggle grid
  const reg = data.feature_registry || [];
  const flagHost = $("featureFlagsList");
  if (flagHost && reg.length) {
    const groups = {};
    reg.forEach((it) => { (groups[it.group] = groups[it.group] || []).push(it); });
    flagHost.innerHTML = Object.entries(groups).map(([grp, items]) => `
      <div class="card p-4 space-y-2.5">
        <div class="micro-label">${esc(grp)}</div>
        <div class="divide-y" style="border-color:var(--border)">
          ${items.map((it) => `
            <label class="flex items-start justify-between gap-3 py-2.5 cursor-pointer">
              <div class="min-w-0">
                <div class="text-xs font-semibold text-primary flex items-center gap-2">
                  <span>${esc(it.label)}</span>
                  <span class="badge text-[9.5px]">${esc(it.applies_to)}</span>
                </div>
                <div class="text-[11px] text-muted mt-0.5 leading-snug">${esc(it.description)}</div>
              </div>
              <input type="checkbox" data-toggle-flag="${esc(it.key)}" ${it.enabled ? "checked" : ""} class="mt-0.5 shrink-0" style="width:16px;height:16px;accent-color:var(--accent)" />
            </label>`).join("")}
        </div>
      </div>`).join("");

    flagHost.querySelectorAll("[data-toggle-flag]").forEach((cb) => {
      cb.onchange = async () => {
        const key = cb.dataset.toggleFlag;
        const enabled = cb.checked;
        const r = await fetch("/api/features", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ key, enabled }),
        });
        const j = await r.json().catch(() => ({}));
        if (r.ok && j.dashboard) {
          onApplyDashboard(j.dashboard);
          showToast(`${enabled ? "Enabled" : "Disabled"} ${key.replace(/_/g, " ")} (Web + Mobile synced).`, "success");
        } else {
          cb.checked = !enabled;
          showToast(j.error || "Could not update flag.", "danger");
        }
      };
    });
  }

  // Valet state
  const vm = data.valet_mode || {};
  if ($("valetStatusBadge")) {
    $("valetStatusBadge").textContent = vm.enabled ? "ACTIVE" : "OFF";
    $("valetStatusBadge").className = `badge ${vm.enabled ? "badge-warn" : ""}`;
  }
  if ($("valetToggleBtn")) $("valetToggleBtn").textContent = vm.enabled ? "Turn Valet Guard OFF" : "Enable Valet Guard";
  if ($("valetSpeedCap") && !document.activeElement?.isEqualNode($("valetSpeedCap"))) $("valetSpeedCap").value = vm.max_speed_kmh ?? 60;
  if ($("valetRadiusM") && !document.activeElement?.isEqualNode($("valetRadiusM"))) $("valetRadiusM").value = vm.radius_m ?? 500;
  if ($("valetMeta")) {
    $("valetMeta").textContent = vm.enabled
      ? `Started ${vm.started_at || ""} · Max ${vm.max_seen_speed ?? 0} km/h · Driven ${vm.distance_driven_km ?? 0} km · ${(vm.alerts || []).length} alert(s)`
      : "Turn ON before handing keys to a valet or Hyundai service center (0 extra car wakes).";
  }

  // Parking note form
  const pn = data.parking_note || readLocalJson(PARK_KEY, null);
  if (pn && $("parkPillarInput") && document.activeElement !== $("parkPillarInput") && document.activeElement !== $("parkNoteInput")) {
    $("parkPillarInput").value = pn.pillar || "";
    $("parkNoteInput").value = pn.note || "";
  }
  if ($("parkTimerMeta")) {
    $("parkTimerMeta").textContent = pn?.timer_ends_at ? formatTimerLeft(pn.timer_ends_at) : "No active meter timer";
  }

  // Emergency Card form
  const em = data.emergency_card || readLocalJson(EM_KEY, {});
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
    if (el && document.activeElement !== el) el.value = em[field] || "";
  });

  // FASTag webhook status
  if ($("fastagStatusBadge")) {
    $("fastagStatusBadge").textContent = data.fastag_webhook?.configured ? "KEY READY" : "NOT SET";
    $("fastagStatusBadge").className = `badge ${data.fastag_webhook?.configured ? "badge-ok" : ""}`;
  }
}

export function wireFeaturesEvents(onApplyDashboard, showToast) {
  // Segmented sub-tabs on Feature Flags page
  document.querySelectorAll("[data-feat-sub]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sub = btn.dataset.featSub;
      document.querySelectorAll("[data-feat-sub]").forEach((b) => b.classList.toggle("active", b.dataset.featSub === sub));
      ["flags", "tools", "safety", "automations"].forEach((s) => $(`featSub-${s}`)?.classList.toggle("hidden", s !== sub));
    });
  });

  // Receipt / UPI Quick Text Parser inside Refuel Modal
  $("parseReceiptBtn")?.addEventListener("click", async () => {
    const txt = ($("receiptTextInput")?.value || "").trim();
    if (!txt) return showToast("Paste a fuel receipt or UPI SMS first.", "warning");
    const r = await fetch("/api/receipt/parse", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: txt }),
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.parsed) return showToast(j.error || "Could not parse text.", "danger");
    const p = j.parsed;
    if (p.cost_inr != null) $("refuelCost").value = p.cost_inr;
    if (p.liters_actual != null) $("refuelLiters").value = p.liters_actual;
    if (p.price_per_l != null) $("refuelPrice").value = p.price_per_l;
    if (p.station) $("refuelStation").value = p.station;
    if (p.fuel_type) $("refuelType").value = p.fuel_type;
    if (p.event_time) $("refuelTime").value = p.event_time.slice(0, 16);
    showToast(`Parsed ${j.fields_found} field(s) (${j.confidence} confidence). Review & save!`, "success");
  });

  // Valet Guard toggle
  $("valetToggleBtn")?.addEventListener("click", async () => {
    const currentlyOn = Boolean(state.data?.valet_mode?.enabled);
    const r = await fetch("/api/valet", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled: !currentlyOn,
        max_speed_kmh: Number($("valetSpeedCap")?.value || 60),
        radius_m: Number($("valetRadiusM")?.value || 500),
      }),
    });
    const j = await r.json().catch(() => ({}));
    if (r.ok && j.dashboard) {
      onApplyDashboard(j.dashboard);
      showToast(!currentlyOn ? "Valet Guard enabled." : "Valet Guard turned off.", "success");
    }
  });

  // Parking note + meter timer
  const savePark = async (timerMin = 0) => {
    const body = {
      pillar: ($("parkPillarInput")?.value || "").trim(),
      note: ($("parkNoteInput")?.value || "").trim(),
      timer_min: timerMin,
    };
    writeLocalJson(PARK_KEY, {
      ...body,
      timer_ends_at: timerMin > 0 ? new Date(Date.now() + timerMin * 60000).toISOString() : null,
    });
    const r = await fetch("/api/parking-note", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const j = await r.json().catch(() => ({}));
    if (r.ok && j.dashboard) {
      onApplyDashboard(j.dashboard);
      showToast(timerMin > 0 ? `Parking spot saved with ${timerMin / 60}h timer.` : "Parking spot saved (offline-safe).", "success");
    }
  };
  $("saveParkNoteBtn")?.addEventListener("click", () => savePark(0));
  document.querySelectorAll("[data-park-timer]").forEach((b) => {
    b.addEventListener("click", () => savePark(Number(b.dataset.parkTimer)));
  });
  $("clearParkNoteBtn")?.addEventListener("click", async () => {
    localStorage.removeItem(PARK_KEY);
    const r = await fetch("/api/parking-note", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ clear: true }) });
    const j = await r.json().catch(() => ({}));
    if (r.ok && j.dashboard) {
      if ($("parkPillarInput")) $("parkPillarInput").value = "";
      if ($("parkNoteInput")) $("parkNoteInput").value = "";
      onApplyDashboard(j.dashboard);
      showToast("Parking note cleared.", "info");
    }
  });

  // FASTag webhook key & test
  $("fastagRotateKeyBtn")?.addEventListener("click", async () => {
    const r = await fetch("/api/webhooks/fastag/rotate-key", { method: "POST" });
    const j = await r.json().catch(() => ({}));
    if (r.ok) {
      if ($("fastagUrlOut")) $("fastagUrlOut").value = j.webhook_url || "";
      if ($("fastagStatusBadge")) { $("fastagStatusBadge").textContent = "KEY READY"; $("fastagStatusBadge").className = "badge badge-ok"; }
      showToast("Generated new FASTag webhook URL.", "success");
    }
  });
  $("fastagTestBtn")?.addEventListener("click", async () => {
    const txt = ($("fastagSampleSms")?.value || "").trim();
    if (!txt) return showToast("Paste a sample FASTag debit SMS first.", "warning");
    const r = await fetch("/api/webhooks/fastag", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: txt }),
    });
    const j = await r.json().catch(() => ({}));
    if (r.ok) {
      showToast(j.saved ? `Logged ${fmtINR(j.parsed?.amount)} (${j.parsed?.plaza})!` : (j.duplicate ? "Duplicate SMS skipped." : (j.reason || "Not a toll debit.")), j.saved ? "success" : "info");
      if (j.saved) {
        const dashR = await fetch("/api/dashboard?limit=300");
        if (dashR.ok) onApplyDashboard(await dashR.json());
      }
    } else showToast(j.error || "Webhook test failed.", "danger");
  });

  // Pre-Trip Range Planner
  $("runTripPlanBtn")?.addEventListener("click", async () => {
    const dist = Number($("planDistKm")?.value || 0);
    if (!dist || dist <= 0) return showToast("Enter trip distance in km.", "warning");
    const r = await fetch("/api/trip-planner", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        distance_km: dist,
        round_trip: Boolean($("planRoundTrip")?.checked),
        buffer_pct: Number($("planBufferPct")?.value || 15),
      }),
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.plan) return showToast(j.error || "Planner failed.", "danger");
    const p = j.plan;
    const badgeCls = p.verdict === "go" ? "badge-ok" : p.verdict === "top_up" ? "badge-warn" : "badge-danger";
    if ($("tripPlanResult")) {
      $("tripPlanResult").innerHTML = `
        <div class="card-subtle p-3.5 space-y-2 text-xs">
          <div class="flex flex-wrap justify-between items-center gap-2">
            <span class="badge ${badgeCls}">${esc(p.verdict_label)}</span>
            <span class="text-muted tabular-nums">${p.total_km} km @ ${p.avg_kml_used} km/L</span>
          </div>
          <div class="grid grid-cols-3 gap-2 tabular-nums">
            <div><div class="text-[10px] text-muted uppercase">Fuel Needed</div><strong class="text-primary">${p.liters_needed} L</strong></div>
            <div><div class="text-[10px] text-muted uppercase">Est. Cost</div><strong class="text-primary">${fmtINR(p.est_cost_inr)}</strong></div>
            <div><div class="text-[10px] text-muted uppercase">Arrival Left</div><strong class="text-primary">${p.arrival_fuel_l} L (${p.arrival_fuel_pct}%)</strong></div>
          </div>
        </div>`;
    }
  });

  // Road-Trip Cost Split
  $("runSplitBtn")?.addEventListener("click", async () => {
    const r = await fetch("/api/trips/split", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: $("splitTitle")?.value || "Road Trip",
        people: Number($("splitPeople")?.value || 2),
        start_date: $("splitStart")?.value || "",
        end_date: $("splitEnd")?.value || "",
        distance_km: Number($("splitDistKm")?.value || 0),
        extra_tolls_inr: Number($("splitTolls")?.value || 0),
        fuel_mode: $("splitMode")?.value || "auto",
      }),
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.split) return showToast(j.error || "Split failed.", "danger");
    const sp = j.split;
    if ($("splitResult")) {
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
    }
  });

  // Emergency Card Save
  $("emergencyCardForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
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
    writeLocalJson(EM_KEY, body);
    const r = await fetch("/api/emergency-card", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const j = await r.json().catch(() => ({}));
    if (r.ok && j.dashboard) {
      onApplyDashboard(j.dashboard);
      showToast("Emergency Card saved (cached offline).", "success");
    }
  });
}
