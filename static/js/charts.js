import { getChartPalette } from "./theme.js";

const charts = {};

function makeTooltipOptions(pal) {
  const dark = document.documentElement.getAttribute("data-theme") === "dark";
  return {
    enabled: true,
    backgroundColor: dark ? "#181c27" : "#0b1220",
    titleColor: "#f3f5f8",
    bodyColor: "#cbd5e1",
    borderColor: dark ? "rgba(255,255,255,0.12)" : "rgba(15,23,42,0.18)",
    borderWidth: 1,
    padding: 10,
    cornerRadius: 8,
    displayColors: true,
    boxPadding: 4,
    titleFont: { size: 11, weight: "600" },
    bodyFont: { size: 11.5, weight: "500" },
    footerFont: { size: 10.5 },
  };
}

function upsertChart(key, canvasId, config) {
  if (typeof Chart === "undefined") return;
  const el = document.getElementById(canvasId);
  if (!el) return;
  if (charts[key]) {
    charts[key].data = config.data;
    charts[key].options = config.options;
    charts[key].update("none");
    return;
  }
  charts[key] = new Chart(el, config);
}

export function destroyChart(key) {
  if (charts[key]) {
    try { charts[key].destroy(); } catch {}
    delete charts[key];
  }
}

export function destroyAllCharts() {
  Object.keys(charts).forEach((k) => {
    try { charts[k].destroy(); } catch {}
    delete charts[k];
  });
}

export function renderLineChart(key, canvasId, labels, datasets, dualAxis = false, axisUnits = null) {
  const pal = getChartPalette();
  const yUnit = axisUnits?.y || "";
  const y1Unit = axisUnits?.y1 || "";
  const fmtUnit = (v, unit) => (unit.startsWith("₹") ? `₹${v}${unit.slice(1)}` : `${v}${unit}`);
  const xMaxTicks = window.innerWidth < 540 ? 5 : 8;
  const scales = {
    x: {
      ticks: { color: pal.muted, maxTicksLimit: xMaxTicks, font: { size: 10.5 } },
      grid: { color: pal.grid, drawTicks: false },
      border: { display: false },
    },
    y: {
      ticks: {
        color: pal.muted,
        font: { size: 10.5 },
        padding: 6,
        callback: yUnit ? (v) => fmtUnit(v, yUnit) : undefined,
      },
      grid: { color: pal.grid, drawTicks: false },
      border: { display: false },
    },
  };
  if (dualAxis) {
    scales.y1 = {
      position: "right",
      ticks: {
        color: pal.accentText || pal.accent,
        font: { size: 10.5 },
        padding: 6,
        callback: y1Unit ? (v) => fmtUnit(v, y1Unit) : undefined,
      },
      grid: { drawOnChartArea: false, drawTicks: false },
      border: { display: false },
    };
  }
  const tooltip = makeTooltipOptions(pal);
  tooltip.callbacks = {
    label: (ctx) => {
      const raw = ctx.parsed?.y;
      const val = Number.isFinite(raw) ? raw : "—";
      const unit = ctx.dataset?.yAxisID === "y1" ? y1Unit : yUnit;
      const txt = unit && Number.isFinite(raw) ? fmtUnit(raw, unit) : String(val);
      return ` ${ctx.dataset?.label || ""}: ${txt}`;
    },
  };
  upsertChart(key, canvasId, {
    type: "line",
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "index", intersect: false },
      elements: { line: { borderWidth: 2 }, point: { hoverRadius: 5, hitRadius: 10 } },
      plugins: {
        legend: { display: datasets.length > 1, position: "top", align: "end", labels: { color: pal.text, font: { size: 11 }, usePointStyle: true, boxWidth: 7, boxHeight: 7 } },
        tooltip,
      },
      scales,
    },
  });
}

export function renderBarChart(key, canvasId, labels, datasets, stacked = false, dualAxis = false, axisUnits = null) {
  const pal = getChartPalette();
  const yUnit = axisUnits?.y || "";
  const y1Unit = axisUnits?.y1 || "";
  const scales = {
    x: {
      stacked,
      ticks: { color: pal.muted, font: { size: 10.5 } },
      grid: { display: false },
      border: { display: false },
    },
    y: {
      stacked,
      ticks: {
        color: pal.muted,
        font: { size: 10.5 },
        padding: 6,
        callback: yUnit ? (v) => (yUnit === "₹" ? `₹${v}` : `${v}${yUnit}`) : undefined,
      },
      grid: { color: pal.grid, drawTicks: false },
      border: { display: false },
    },
  };
  if (dualAxis) {
    scales.y1 = {
      position: "right",
      ticks: {
        color: pal.okText || pal.ok,
        font: { size: 10.5 },
        padding: 6,
        callback: y1Unit ? (v) => `${v}${y1Unit}` : undefined,
      },
      grid: { drawOnChartArea: false, drawTicks: false },
      border: { display: false },
    };
  }
  upsertChart(key, canvasId, {
    type: "bar",
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { display: datasets.length > 1, position: "top", align: "end", labels: { color: pal.text, font: { size: 11 }, usePointStyle: true, boxWidth: 7, boxHeight: 7 } },
        tooltip: makeTooltipOptions(pal),
      },
      scales,
    },
  });
}

export function renderDonutChart(key, canvasId, labels, values, colors, unitPrefix = "") {
  const pal = getChartPalette();
  const tooltip = makeTooltipOptions(pal);
  if (unitPrefix) {
    tooltip.callbacks = {
      label: (ctx) => {
        const val = Number(ctx.parsed || 0);
        const fmt = unitPrefix === "₹"
          ? `₹${val.toLocaleString("en-IN", { minimumFractionDigits: Number.isInteger(val) ? 0 : 2, maximumFractionDigits: 2 })}`
          : `${unitPrefix}${val}`;
        return ` ${ctx.label}: ${fmt}`;
      },
    };
  }
  upsertChart(key, canvasId, {
    type: "doughnut",
    data: {
      labels,
      datasets: [{ data: values, backgroundColor: colors, borderColor: pal.border, borderWidth: 2, hoverOffset: 4 }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      cutout: "66%",
      plugins: {
        legend: { position: "right", labels: { color: pal.text, font: { size: 11 }, usePointStyle: true, boxWidth: 8, boxHeight: 8, padding: 12 } },
        tooltip,
      },
    },
  });
}
