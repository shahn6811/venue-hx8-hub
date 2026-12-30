import { esc, fmtDist, fmtDur, fmtEcon, fmtINR, fmtSpeed, fmtVol, monthLabel } from "./core.js";
import { maskStation, maskText } from "./demo-mode.js";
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

function fmtGroupHeading(key, groupBy) {
  if (groupBy === "month") return monthLabel(key);
  if (groupBy === "week") return `Week ${key}`;
  if (groupBy === "year") return `Year ${key}`;
  const d = new Date(key + "T00:00:00+05:30");
  if (Number.isNaN(d.getTime())) return key;
  return d.toLocaleDateString("en-IN", { weekday: "short", day: "numeric", month: "short", year: "numeric" });
}

export async function loadAndRenderTimeline({ groupBy, kind, q, offset, limit, vehicleId, onOpenTrip, onOpenTab, onResetPage, onRetry, onClearFilters }) {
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
  container.innerHTML = `<div class="card p-6 text-center text-xs text-muted">Loading timeline…</div>`;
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

  container.innerHTML = data.groups.map((g) => `
    <div class="space-y-2.5">
      <div class="tl-group-hdr">
        <span class="micro-label">${esc(fmtGroupHeading(g.group, groupBy))}</span>
        <span class="tl-group-count">${g.items.length} event${g.items.length === 1 ? "" : "s"}</span>
      </div>
      <div class="tl-group">
        ${g.items.map((it) => {
          const isTrip = it.kind === "trip" && it.ref;
          const tabMap = { fuel: "fuel", cost: "costs", tyre: "vault", document: "vault", alert: "health" };
          const targetTab = tabMap[it.kind] || "";
          const clickable = Boolean(isTrip || targetTab);
          const safeKind = KIND_ICONS[it.kind] ? it.kind : "dwell";
          const badgeCls = it.badge === "recovered" || it.badge === "expiring_soon"
            ? "badge-warn"
            : it.badge === "expired" || it.severity === "danger"
              ? "badge-danger"
              : it.badge === "active" || it.badge === "full" || it.badge === "income"
                ? "badge-ok"
                : "";
          const badgeTxt = it.badge ? String(it.badge).replace(/_/g, " ") : "";
          const chips = [];
          if (it.distance_km != null) chips.push(fmtDist(it.distance_km, 1));
          if (it.duration_min != null) chips.push(fmtDur(it.duration_min));
          if (it.avg_kml != null && it.avg_kml > 0) chips.push(fmtEcon(it.avg_kml));
          if (it.max_speed_kmh != null && it.max_speed_kmh > 0) chips.push(`max ${fmtSpeed(it.max_speed_kmh)}`);
          if (it.cost_inr != null && it.cost_inr > 0) chips.push(`${it.is_income ? "+" : ""}${fmtINR(it.cost_inr)}`);
          if (it.odometer_km != null) chips.push(`odo ${fmtDist(it.odometer_km, 0)}`);
          if (it.battery_drain_pct != null) {
            chips.push(`12V −${it.battery_drain_pct}%${it.battery_drain_per_day != null ? ` (${it.battery_drain_per_day}%/d)` : ""}`);
          }
          const rawTitle = it.kind === "fuel" && it.liters_actual != null
            ? `Refuel — ${fmtVol(it.liters_actual, 1)} ${it.fuel_type || "Petrol"}`
            : String(it.title || "").replace(/\bFuelio\b/gi, "CSV");
          const timeLbl = it.kind === "document" ? "expiry" : String(it.timestamp || "").slice(11, 16) || String(it.timestamp || "").slice(0, 10);
          const ctaLbl = isTrip ? "Route →" : targetTab ? "Open →" : "";
          const clickAttr = isTrip
            ? `role="button" tabindex="0" data-tl-trip-id="${it.ref.id}" data-tl-trip-src="${esc(it.ref.source)}"`
            : targetTab
              ? `role="button" tabindex="0" data-tl-open-tab="${targetTab}"`
              : "";
          return `
            <div class="tl-item">
              <span class="tl-dot ${safeKind}" aria-hidden="true"></span>
              <div class="tl-event-card text-xs ${clickable ? "is-clickable" : ""}" ${clickAttr}>
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="flex items-center gap-2 min-w-0">
                    <span class="tl-kind-chip ${safeKind}" aria-hidden="true">${icon(KIND_ICONS[safeKind] || "clock", 13)}</span>
                    <strong class="text-primary font-semibold truncate">${esc(maskText(rawTitle))}</strong>
                    ${badgeTxt ? `<span class="badge ${badgeCls}">${esc(badgeTxt)}</span>` : ""}
                  </div>
                  <div class="flex items-center gap-2 shrink-0">
                    <span class="text-[11px] text-muted tabular-nums">${esc(timeLbl)}</span>
                    ${ctaLbl ? `<span class="text-[11px] font-semibold text-accent">${ctaLbl}</span>` : ""}
                  </div>
                </div>
                ${it.subtitle ? `<div class="text-secondary mt-1.5 truncate">${esc((it.kind === "fuel" ? maskStation(it.subtitle) : maskText(it.subtitle)).replace(/\bFuelio\b/gi, "CSV"))}</div>` : ""}
                ${chips.length ? `<div class="tl-chips-row">${chips.map((c) => `<span class="tl-chip">${esc(c)}</span>`).join("")}</div>` : ""}
              </div>
            </div>`;
        }).join("")}
      </div>
    </div>`).join("");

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
  if (onOpenTab) {
    container.querySelectorAll("[data-tl-open-tab]").forEach((el) => {
      const open = () => onOpenTab(el.dataset.tlOpenTab);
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
