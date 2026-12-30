const VALID_TRIP_FILTERS = new Set(["all", "bluelink", "phone", "manual", "work", "private", "sparse", "recovered", "gps"]);
const savedTripFilter = (() => { try { const v = localStorage.getItem("venue_trip_filter") || "all"; return VALID_TRIP_FILTERS.has(v) ? v : "all"; } catch { return "all"; } })();

export const state = {
  data: null,
  unit: localStorage.getItem("venue_unit") || "metric",
  activeTab: "overview",
  activeFuelSub: "list",
  activeTripSub: "list",
  tripFilter: savedTripFilter,
  period: localStorage.getItem("venue_period") || "all",
  vehicleId: null,
  costCatFilter: "all",
  selectedTrip: null,
  timelineGroup: "day",
  timelineKind: "all",
  timelineOffset: 0,
  snapOffset: 0,
  nextPollIn: null,
  forceCooldown: 0,
  calcSeeded: false,
};

export const $ = (id) => document.getElementById(id);

export function esc(v) {
  return String(v ?? "—")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

export function fmtDist(km, decimals = 1) {
  if (km === null || km === undefined) return "—";
  if (state.unit === "imperial") return `${(Number(km) * 0.621371).toFixed(decimals)} mi`;
  return `${Number(km).toFixed(decimals)} km`;
}

export function fmtSpeed(kmh) {
  if (kmh === null || kmh === undefined) return "—";
  if (state.unit === "imperial") return `${(Number(kmh) * 0.621371).toFixed(0)} mph`;
  return `${Number(kmh).toFixed(1)} km/h`;
}

export function fmtEcon(kml) {
  if (kml === null || kml === undefined) return "—";
  if (state.unit === "imperial") return `${(Number(kml) * 2.35215).toFixed(1)} mpg`;
  return `${Number(kml).toFixed(2)} km/L`;
}

export function fmtVol(liters, decimals = 2) {
  if (liters === null || liters === undefined) return "—";
  if (state.unit === "imperial") return `${(Number(liters) * 0.264172).toFixed(decimals)} gal`;
  return `${Number(liters).toFixed(decimals)} L`;
}

export function fmtCostPerDist(inrPerKm) {
  if (inrPerKm === null || inrPerKm === undefined) return "—";
  if (state.unit === "imperial") return `${fmtINR(Number(inrPerKm) / 0.621371)}/mi`;
  return `${fmtINR(inrPerKm)}/km`;
}

export function fmtPricePerVol(inrPerL) {
  if (inrPerL === null || inrPerL === undefined) return "—";
  if (state.unit === "imperial") return `${fmtINR(Number(inrPerL) / 0.264172)}/gal`;
  return `${fmtINR(inrPerL)}/L`;
}

export function fmtDur(min) {
  if (min === null || min === undefined) return "—";
  const m = Math.round(Number(min));
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 48) return `${h}h ${m % 60}m`;
  return `${Math.floor(h / 24)}d ${h % 24}h`;
}

export function fmtINR(v) {
  if (v === null || v === undefined || v === "") return "—";
  const n = Number(v);
  if (!Number.isFinite(n)) return "—";
  return `₹${n.toLocaleString("en-IN", { minimumFractionDigits: Number.isInteger(n) ? 0 : 2, maximumFractionDigits: 2 })}`;
}

export function monthLabel(ym) {
  if (!ym || ym.length < 7) return ym || "Unknown";
  const [y, m] = ym.split("-");
  const names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return `${names[Number(m) - 1] || m} ${y}`;
}

export function parseIstMs(ts) {
  if (!ts) return NaN;
  const raw = String(ts).trim().replace(" ", "T");
  const hasTz = /[zZ]$|[+-]\d{2}:?\d{2}$/.test(raw);
  const ms = new Date(hasTz ? raw : `${raw}+05:30`).getTime();
  return Number.isFinite(ms) ? ms : NaN;
}

export function relativeAge(ts) {
  if (!ts) return "no data";
  const ms = parseIstMs(ts);
  if (!Number.isFinite(ms)) return String(ts);
  const sec = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (sec < 60) return `${sec}s ago`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m ago`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ${Math.floor((sec % 3600) / 60)}m ago`;
  return `${Math.floor(sec / 86400)}d ago`;
}

export function showBanner(msg, type = "info") {
  const el = $("statusBanner");
  if (!el) return;
  const map = {
    info: "banner-info",
    success: "banner-ok",
    warning: "banner-warn",
    danger: "banner-danger",
  };
  el.className = `card status-banner px-4 py-2.5 flex items-center justify-between gap-3 text-xs sm:text-sm ${map[type] || map.info}`;
  el.classList.remove("hidden");
  $("statusBannerText").textContent = msg;
}

export function hideBanner() {
  const el = $("statusBanner");
  if (el) el.classList.add("hidden");
}

export function statusTile(label, value, ok = true, sub = "") {
  return `
    <div class="card-subtle px-3 py-2.5" style="border-color:${ok ? "var(--border)" : "rgba(244,63,94,0.45)"};background:${ok ? "var(--surface-2)" : "var(--danger-bg)"}">
      <div class="text-[10px] uppercase tracking-wider text-muted font-semibold">${esc(label)}</div>
      <div class="font-bold mt-0.5 text-sm" style="color:${ok ? "var(--text)" : "var(--danger-text)"}">${esc(value)}</div>
      ${sub ? `<div class="text-[10px] text-muted mt-0.5">${esc(sub)}</div>` : ""}
    </div>`;
}

export function debounce(fn, ms = 220) {
  let t;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}
