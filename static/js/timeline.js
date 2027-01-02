import { esc, fmtDist, fmtDur, fmtEcon, fmtINR, fmtSpeed, fmtVol, monthLabel, state } from "./core.js";
import { isPrivacyMode, maskStation, maskText } from "./demo-mode.js";
import { icon } from "./icons.js";

let timelineSeq = 0;
let timelineAbort = null;

export function abortTimelineRequest() {
  try { timelineAbort?.abort(); } catch {}
  timelineAbort = null;
}

const KIND_ICONS = {
  trip: "route",
  dwell: "parking",
  fuel: "fuel",
  cost: "card",
  tyre: "disc",
  document: "file",
  alert: "alert",
};

function cleanBrand(str) {
  return String(str || "")
    .replace(/\bFuelio\s+CSV\b/gi, "CSV")
    .replace(/\bFuelio\b/gi, "CSV")
    .replace(/\b12v\b/g, "12V")
    .replace(/\bCsv\b/g, "CSV");
}

function fmtOdo(km) {
  const imp = state.unit === "imperial";
  const val = Number(km) * (imp ? 0.621371 : 1);
  return `odo ${val.toLocaleString("en-IN", { maximumFractionDigits: 0 })} ${imp ? "mi" : "km"}`;
}

function todayIstKey() {
  return new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
}

function isFutureGroup(key, groupBy) {
  const today = todayIstKey();
  if (groupBy === "day") return /^\d{4}-\d{2}-\d{2}$/.test(key) && key > today;
  if (groupBy === "month") return /^\d{4}-\d{2}$/.test(key) && key > today.slice(0, 7);
  if (groupBy === "year") return /^\d{4}$/.test(key) && key > today.slice(0, 4);
  return false;
}

function fmtGroupHeading(key, groupBy) {
  if (groupBy === "month") return monthLabel(key);
  if (groupBy === "week") {
    const m = /^(\d{4})-W(\d{2})$/.exec(String(key));
    return m ? `${m[1]} · Week ${Number(m[2])}` : `Week ${key}`;
  }
  if (groupBy === "year") return `Year ${key}`;
  const d = new Date(key + "T00:00:00+05:30");
  if (Number.isNaN(d.getTime())) return key;
  return d.toLocaleDateString("en-IN", { timeZone: "Asia/Kolkata", weekday: "short", day: "numeric", month: "short", year: "numeric" });
}

const BADGE_LABELS = {
  phone_fused: "Phone GPS",
  phone_only: "Phone only",
  bluelink: "Bluelink",
  manual: "Manual",
};

function renderTimelineGroupsHtml(groups, groupBy, { onTripAttr = true, onTabAttr = true, onEditAttr = true } = {}) {
  const priv = isPrivacyMode();
  return groups.map((g) => {
    const upcoming = isFutureGroup(g.group, groupBy);
    let totalKm = 0;
    let totalSpend = 0;
    for (const it of g.items) {
      if (it.kind === "trip" && Number.isFinite(Number(it.distance_km))) totalKm += Number(it.distance_km);
      if ((it.kind === "fuel" || (it.kind === "cost" && !it.is_income)) && Number.isFinite(Number(it.cost_inr)) && Number(it.cost_inr) > 0) {
        totalSpend += Number(it.cost_inr);
      }
    }
    const rollup = [];
    if (totalKm > 0) rollup.push(fmtDist(totalKm, 1));
    if (totalSpend > 0) rollup.push(`${fmtINR(totalSpend)} spent`);
    rollup.push(`${g.items.length} event${g.items.length === 1 ? "" : "s"}`);
    return `
    <div class="space-y-2.5">
      <div class="tl-group-hdr">
        <span class="flex items-center gap-2 min-w-0">
          <span class="micro-label">${esc(fmtGroupHeading(g.group, groupBy))}</span>
          ${upcoming ? '<span class="badge badge-warn">Upcoming</span>' : ""}
        </span>
        <span class="tl-group-count">${esc(rollup.join(" · "))}</span>
      </div>
      <div class="tl-group">
        ${g.items.map((it) => {
          const isTrip = it.kind === "trip" && it.ref && onTripAttr;
          const isFuelEdit = it.kind === "fuel" && it.ref?.id != null && onEditAttr && !priv;
          const isCostEdit = it.kind === "cost" && it.ref?.id != null && onEditAttr && !priv;
          const tabMap = { fuel: "fuel", cost: "costs", tyre: "vault", document: "vault", alert: "health" };
          const focusMap = { tyre: "tyreForm", document: "docSearchInput" };
          const targetTab = onTabAttr ? (tabMap[it.kind] || "") : "";
          const focusId = focusMap[it.kind] || "";
          const clickable = Boolean(isTrip || isFuelEdit || isCostEdit || targetTab);
          const safeKind = KIND_ICONS[it.kind] ? it.kind : "dwell";
          const alertTone = safeKind === "alert"
            ? (it.severity === "danger" ? "is-danger" : it.severity === "warning" ? "is-warn" : "is-info")
            : "";
          const badgeCls = it.badge === "recovered" || it.badge === "expiring_soon" || it.severity === "warning"
            ? "badge-warn"
            : it.badge === "expired" || it.severity === "danger"
              ? "badge-danger"
              : it.badge === "active" || it.badge === "full" || it.badge === "income"
                ? "badge-ok"
                : it.badge === "phone_fused" || it.badge === "phone_only" || it.badge === "bluelink" || (safeKind === "alert" && it.severity === "info")
                  ? "badge-accent"
                  : "";
          const rawBadge = it.badge ? String(it.badge) : "";
          const badgeTxt = BADGE_LABELS[rawBadge] || cleanBrand(rawBadge.replace(/_/g, " "));
          const chips = [];
          if (it.distance_km != null) chips.push(fmtDist(it.distance_km, 1));
          if (it.duration_min != null) chips.push(fmtDur(it.duration_min));
          if (it.avg_kml != null && it.avg_kml > 0) chips.push(fmtEcon(it.avg_kml));
          if (it.max_speed_kmh != null && it.max_speed_kmh > 0) chips.push(`max ${fmtSpeed(it.max_speed_kmh)}`);
          if (it.cost_inr != null && it.cost_inr > 0) {
            const est = it.kind === "trip" ? " est" : "";
            chips.push(`${it.is_income ? "+" : ""}${fmtINR(it.cost_inr)}${est}`);
          }
          if (it.odometer_km != null) chips.push(fmtOdo(it.odometer_km));
          if (it.battery_drain_pct != null) {
            chips.push(it.battery_drain_pct === 0
              ? "12V steady"
              : `12V −${it.battery_drain_pct}%${it.battery_drain_per_day != null ? ` (${it.battery_drain_per_day}%/d)` : ""}`);
          }
          let titleTxt = it.kind === "fuel" && it.liters_actual != null
            ? `Refuel — ${fmtVol(it.liters_actual, 1)} ${it.fuel_type || "Petrol"}`
            : cleanBrand(it.title || "");
          let subTxt = it.subtitle ? cleanBrand(it.subtitle) : "";
          if (priv) {
            if (it.kind === "trip") {
              titleTxt = "Drive (Masked)";
              subTxt = "Route hidden in Privacy Mode";
            } else if (it.kind === "dwell") {
              subTxt = "Location hidden in Privacy Mode";
            } else if (it.kind === "fuel") {
              subTxt = subTxt ? maskStation(subTxt) : "";
            } else if (it.kind === "cost") {
              titleTxt = /\b(toll|fastag|plaza|expressway|sea\s*link|highway)\b/i.test(titleTxt)
                ? "Toll / FASTag (Masked)"
                : maskText(titleTxt);
              subTxt = maskText(subTxt);
            } else {
              titleTxt = maskText(titleTxt);
              subTxt = maskText(subTxt);
            }
          }
          if (/^Source:\s+/i.test(subTxt)) subTxt = BADGE_LABELS[subTxt.slice(8).trim()] || subTxt.slice(8).replace(/_/g, " ");
          if (subTxt && badgeTxt && subTxt.toLowerCase() === badgeTxt.toLowerCase()) subTxt = "";
          const timeLbl = it.kind === "document" ? "expiry" : String(it.timestamp || "").slice(11, 16) || String(it.timestamp || "").slice(0, 10);
          const ctaLbl = isTrip ? "Route →" : (isFuelEdit || isCostEdit) ? "Edit →" : targetTab ? "Open →" : "";
          const ariaLbl = isTrip
            ? `Open route for ${titleTxt}`
            : isFuelEdit
              ? `Edit fill-up ${titleTxt}`
              : isCostEdit
                ? `Edit cost ${titleTxt}`
                : targetTab
                  ? `Open ${targetTab} for ${titleTxt}`
                  : "";
          const clickAttr = isTrip
            ? `role="button" tabindex="0" aria-label="${esc(ariaLbl)}" data-tl-trip-id="${it.ref.id}" data-tl-trip-src="${esc(it.ref.source)}"`
            : isFuelEdit
              ? `role="button" tabindex="0" aria-label="${esc(ariaLbl)}" data-tl-fuel-id="${it.ref.id}"`
              : isCostEdit
                ? `role="button" tabindex="0" aria-label="${esc(ariaLbl)}" data-tl-cost-id="${it.ref.id}"`
                : targetTab
                  ? `role="button" tabindex="0" aria-label="${esc(ariaLbl)}" data-tl-open-tab="${targetTab}"${focusId ? ` data-tl-focus="${focusId}"` : ""}`
                  : "";
          const isSleepInfo = safeKind === "alert" && it.severity === "info" && /sleep/i.test(String(it.title || ""));
          const iconName = isSleepInfo ? "moon" : (KIND_ICONS[safeKind] || "clock");
          return `
            <div class="tl-item">
              <span class="tl-dot ${safeKind} ${alertTone}" aria-hidden="true"></span>
              <div class="tl-event-card text-xs ${clickable ? "is-clickable" : ""}" ${clickAttr}>
                <div class="flex items-start justify-between gap-2 flex-nowrap">
                  <div class="flex flex-wrap items-center gap-1.5 min-w-0 flex-1">
                    <span class="tl-kind-chip ${safeKind} ${alertTone}" aria-hidden="true">${icon(iconName, 13)}</span>
                    <strong class="text-primary font-semibold truncate">${esc(titleTxt)}</strong>
                    ${badgeTxt ? `<span class="badge ${badgeCls}">${esc(badgeTxt)}</span>` : ""}
                  </div>
                  <div class="flex items-center gap-2 shrink-0 pt-0.5">
                    <span class="text-[11px] text-muted tabular-nums whitespace-nowrap">${esc(timeLbl)}</span>
                    ${ctaLbl ? `<span class="text-[11px] font-semibold text-accent whitespace-nowrap">${ctaLbl}</span>` : ""}
                  </div>
                </div>
                ${subTxt ? `<div class="text-secondary mt-1.5 truncate">${esc(subTxt)}</div>` : ""}
                ${chips.length ? `<div class="tl-chips-row">${chips.map((c) => `<span class="tl-chip">${esc(c)}</span>`).join("")}</div>` : ""}
              </div>
            </div>`;
        }).join("")}
      </div>
    </div>`;
  }).join("");
}

export function renderDemoTimeline(host, { groupBy, kind, q, onOpenTab }) {
  const today = todayIstKey();
  const sample = [
    { kind: "trip", timestamp: `${today} 09:10:00`, title: "Morning Airport Run", subtitle: "Home → Airport", distance_km: 34.6, duration_min: 52, avg_kml: 14.4, cost_inr: 241.5, badge: "phone_fused" },
    { kind: "dwell", timestamp: `${today} 10:05:00`, title: "Parked", subtitle: "At Terminal 2 Multi-Level", duration_min: 185, battery_drain_pct: 0, battery_drain_per_day: 0, badge: "parked" },
    { kind: "fuel", timestamp: `${today} 13:20:00`, title: "Refuel — 29.8 L Petrol 95", subtitle: "Highway COCO Station", liters_actual: 29.8, fuel_type: "Petrol 95", cost_inr: 2882.26, avg_kml: 13.83, odometer_km: 12480, badge: "full" },
    { kind: "cost", timestamp: `${today} 14:00:00`, title: "FASTag Toll", subtitle: "Tolls", cost_inr: 110, badge: "Tolls" },
    { kind: "tyre", timestamp: `${today} 16:15:00`, title: "Tyres: Nitrogen Top-Up", subtitle: "FL 33 / FR 33 / RL 32 / RR 32 PSI", odometer_km: 12480, badge: "Air Top-Up" },
    { kind: "alert", timestamp: `${today} 17:40:00`, title: "Low 12V Battery", subtitle: "Auxiliary battery dipped to 74% (sample alert).", severity: "warning", badge: "warning" },
  ];
  const ql = String(q || "").trim().toLowerCase();
  const filtered = sample.filter((it) => (kind === "all" || it.kind === kind) && (!ql || `${it.title} ${it.subtitle} ${it.badge}`.toLowerCase().includes(ql)));
  const key = groupBy === "year" ? today.slice(0, 4) : groupBy === "month" ? today.slice(0, 7) : today;
  if (!filtered.length) {
    host.innerHTML = `<div class="card p-8 text-center text-xs text-muted">No demo timeline entries match your filters.</div>`;
    return 0;
  }
  host.innerHTML = renderTimelineGroupsHtml([{ group: key, items: filtered }], groupBy === "week" ? "day" : groupBy, { onTripAttr: false, onTabAttr: true, onEditAttr: false });
  if (onOpenTab) {
    host.querySelectorAll("[data-tl-open-tab]").forEach((el) => {
      const open = () => onOpenTab(el.dataset.tlOpenTab, el.dataset.tlFocus || "");
      el.addEventListener("click", open);
      el.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } });
    });
  }
  return filtered.length;
}

export async function loadAndRenderTimeline({ groupBy, kind, q, offset, limit, vehicleId, onOpenTrip, onOpenFuel, onOpenCost, onOpenTab, onResetPage, onRetry, onClearFilters }) {
  const container = document.getElementById("timelineContainer");
  const metaEl = document.getElementById("timelineMeta");
  const prevBtn = document.getElementById("tlPrevBtn");
  const nextBtn = document.getElementById("tlNextBtn");
  if (!container) return;

  const mySeq = ++timelineSeq;
  try { timelineAbort?.abort(); } catch {}
  const ctrl = new AbortController();
  timelineAbort = ctrl;
  const qs = new URLSearchParams({ group_by: groupBy, kind, q, offset: String(offset), limit: String(limit) });
  if (vehicleId) qs.set("vehicle_id", String(vehicleId));
  container.innerHTML = `<div class="space-y-2.5" aria-busy="true">${'<div class="tl-skeleton skeleton"></div>'.repeat(3)}</div>`;
  const renderErr = (msg) => {
    if (metaEl) metaEl.textContent = "—";
    if (prevBtn) prevBtn.disabled = true;
    if (nextBtn) nextBtn.disabled = true;
    container.innerHTML = `<div class="card p-6 text-center text-xs text-muted space-y-2"><div>${esc(msg)}</div>${onRetry ? '<button type="button" id="tlRetryBtn" class="btn btn-sm btn-primary">Retry</button>' : ""}</div>`;
    if (onRetry) container.querySelector("#tlRetryBtn")?.addEventListener("click", onRetry);
  };
  let r;
  try {
    r = await fetch(`/api/timeline?${qs.toString()}`, { signal: ctrl.signal });
  } catch (err) {
    if (err?.name === "AbortError" || mySeq !== timelineSeq) return;
    renderErr("Offline — timeline unavailable right now.");
    return;
  }
  if (mySeq !== timelineSeq) return;
  if (r.status === 401) {
    if (metaEl) metaEl.textContent = "—";
    if (prevBtn) prevBtn.disabled = true;
    if (nextBtn) nextBtn.disabled = true;
    window.location.href = "/login";
    return;
  }
  if (!r.ok) {
    renderErr(`Failed to load timeline (HTTP ${r.status}).`);
    return;
  }
  const data = await r.json();
  if (mySeq !== timelineSeq) return;
  if (timelineAbort === ctrl) timelineAbort = null;
  const total = Number(data.total || 0);
  if (total === 0) {
    metaEl.textContent = "0 events";
  } else if (offset >= total) {
    metaEl.textContent = `Page past end (${total} events)`;
  } else {
    metaEl.textContent = `Showing ${offset + 1}–${Math.min(total, offset + limit)} of ${total} events`;
  }
  prevBtn.disabled = offset <= 0;
  nextBtn.disabled = offset + limit >= total;

  if (!data.groups.length) {
    const isPastEnd = total > 0 && offset >= total;
    const isFiltered = kind !== "all" || Boolean(String(q || "").trim());
    container.innerHTML = `<div class="card p-8 text-center text-xs text-muted space-y-2.5">
      <div>${isPastEnd ? `This page is past the end (${total} total events).` : "No timeline entries match your filters."}</div>
      <div class="flex justify-center gap-2">
        ${isPastEnd && onResetPage ? '<button type="button" id="tlPageOneBtn" class="btn btn-sm btn-primary">Back to Page 1</button>' : ""}
        ${!isPastEnd && isFiltered && onClearFilters ? '<button type="button" id="tlEmptyClearBtn" class="btn btn-sm">Clear filters</button>' : ""}
      </div>
    </div>`;
    if (onResetPage) container.querySelector("#tlPageOneBtn")?.addEventListener("click", onResetPage);
    if (onClearFilters) container.querySelector("#tlEmptyClearBtn")?.addEventListener("click", onClearFilters);
    return;
  }

  container.innerHTML = renderTimelineGroupsHtml(data.groups, groupBy);

  if (onOpenTrip) {
    container.querySelectorAll("[data-tl-trip-id]").forEach((el) => {
      const open = () => onOpenTrip(Number(el.dataset.tlTripId), el.dataset.tlTripSrc);
      el.addEventListener("click", open);
      el.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          open();
        }
      });
    });
  }
  if (onOpenFuel) {
    container.querySelectorAll("[data-tl-fuel-id]").forEach((el) => {
      const open = () => onOpenFuel(Number(el.dataset.tlFuelId));
      el.addEventListener("click", open);
      el.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } });
    });
  }
  if (onOpenCost) {
    container.querySelectorAll("[data-tl-cost-id]").forEach((el) => {
      const open = () => onOpenCost(Number(el.dataset.tlCostId));
      el.addEventListener("click", open);
      el.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } });
    });
  }
  if (onOpenTab) {
    container.querySelectorAll("[data-tl-open-tab]").forEach((el) => {
      const open = () => onOpenTab(el.dataset.tlOpenTab, el.dataset.tlFocus || "");
      el.addEventListener("click", open);
      el.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          open();
        }
      });
    });
  }
}
