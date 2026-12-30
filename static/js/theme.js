import { icon } from "./icons.js";

let themeListeners = [];

export function getSavedThemeMode() {
  return localStorage.getItem("venue_theme") || "dark"; // dark | light | system
}

export function resolveTheme(mode) {
  if (mode === "system") {
    return window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  }
  return mode === "light" ? "light" : "dark";
}

export function applyTheme(mode) {
  localStorage.setItem("venue_theme", mode);
  const resolved = resolveTheme(mode);
  document.documentElement.setAttribute("data-theme", resolved);
  document.documentElement.classList.toggle("dark", resolved === "dark");
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", resolved === "dark" ? "#07090e" : "#f2f4f8");
  const label = document.getElementById("themeLabel");
  if (label) label.textContent = mode === "system" ? "Auto" : resolved === "light" ? "Light" : "Dark";
  const btnIcon = document.getElementById("themeIcon");
  if (btnIcon) btnIcon.innerHTML = icon(resolved === "light" ? "sun" : "moon", 15);
  themeListeners.forEach((cb) => cb(resolved));
}

export function cycleTheme() {
  const cur = getSavedThemeMode();
  const next = cur === "dark" ? "light" : cur === "light" ? "system" : "dark";
  applyTheme(next);
}

export function onThemeChange(cb) {
  themeListeners.push(cb);
}

export function getChartPalette() {
  const light = document.documentElement.getAttribute("data-theme") === "light";
  return {
    text: light ? "#334155" : "#bcc5d3",
    muted: light ? "#475569" : "#8a95a8",
    grid: light ? "rgba(15, 23, 42, 0.06)" : "rgba(255, 255, 255, 0.06)",
    border: light ? "#ffffff" : "#11141c",
    accent: light ? "#4f46e5" : "#6366f1",
    accentText: light ? "#4338ca" : "#a5b4fc",
    accentSoft: light ? "rgba(79, 70, 229, 0.12)" : "rgba(99, 102, 241, 0.18)",
    ok: light ? "#059669" : "#10b981",
    okText: light ? "#065f46" : "#6ee7b7",
    okSoft: light ? "rgba(5, 150, 105, 0.10)" : "rgba(16, 185, 129, 0.16)",
    warn: light ? "#d97706" : "#f59e0b",
    warnSoft: light ? "rgba(217, 119, 6, 0.12)" : "rgba(245, 158, 11, 0.16)",
    danger: light ? "#dc2626" : "#ef4444",
  };
}

export function initTheme() {
  applyTheme(getSavedThemeMode());
  window.matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => {
    if (getSavedThemeMode() === "system") applyTheme("system");
  });
}
