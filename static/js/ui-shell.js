/**
 * Phase 1 UI Shell Engine:
 * - Unified modal/sheet stack with focus trapping, restoration, scroll-lock & swipe-to-dismiss
 * - Branded non-blocking confirmDialog / promptDialog (replaces window.confirm / window.prompt)
 * - Actionable toast queue (max 3, dismiss button, pause-on-hover, inline Undo action)
 * - OS-aware shortcut hints & '?' cheat-sheet helper
 * - Per-vehicle accent color tags (localStorage, zero DB migration)
 */
import { $, esc } from "./core.js";
import { icon } from "./icons.js";

const overlayStack = [];
const overlayMeta = new Map();

export const isMacPlatform = () =>
  /mac|iphone|ipad|ipod/i.test(navigator.userAgentData?.platform || navigator.platform || "");

export const cmdShortcutLabel = () => (isMacPlatform() ? "⌘K" : "Ctrl K");

export function isFormDirty(formId) {
  const form = $(formId);
  if (!form || !form.elements) return false;
  return Array.from(form.elements).some((el) => {
    if (!el || el.disabled || el.dataset?.ignoreDirty === "1" || el.type === "hidden" || el.type === "submit" || el.type === "button") return false;
    if (el.type === "file") return (el.files?.length || 0) > 0;
    if (el.type === "checkbox" || el.type === "radio") return el.checked !== el.defaultChecked;
    if (el.tagName === "SELECT") {
      return Array.from(el.options).some((opt) => opt.selected !== opt.defaultSelected);
    }
    return el.defaultValue != null && el.value !== el.defaultValue;
  });
}

function getFocusable(root) {
  if (!root) return [];
  const sel = 'button:not([disabled]), [href], input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';
  return Array.from(root.querySelectorAll(sel)).filter((el) => {
    if (el.closest("[hidden]") || el.closest(".hidden")) return false;
    const style = window.getComputedStyle(el);
    return style.display !== "none" && style.visibility !== "hidden" && (el.offsetWidth > 0 || el.offsetHeight > 0);
  });
}

function syncBodyLock() {
  document.body.classList.toggle("modal-open", overlayStack.length > 0);
}

export function isOverlayOpen(id) {
  const el = $(id);
  return Boolean(el && !el.classList.contains("hidden"));
}

export function topOverlayId() {
  while (overlayStack.length && !isOverlayOpen(overlayStack[overlayStack.length - 1])) {
    overlayStack.pop();
  }
  return overlayStack[overlayStack.length - 1] || null;
}

export function openOverlay(id, opts = {}) {
  const el = $(id);
  if (!el) return;
  const alreadyOpen = !el.classList.contains("hidden");
  if (!alreadyOpen) {
    const active = document.activeElement;
    const fallbackOrigin = opts.origin || (active && active !== document.body && active.offsetWidth ? active : null);
    overlayMeta.set(id, { ...opts, origin: fallbackOrigin });
    const idx = overlayStack.indexOf(id);
    if (idx !== -1) overlayStack.splice(idx, 1);
    overlayStack.push(id);
    el.classList.remove("hidden");
    const panel = el.querySelector(".modal-panel");
    if (panel) panel.style.transform = "";
    syncBodyLock();
    if (opts.triggerEl) opts.triggerEl.setAttribute("aria-expanded", "true");
  }
  const target = opts.focusEl || getFocusable(el)[0];
  if (target && typeof target.focus === "function") {
    requestAnimationFrame(() => target.focus());
  }
}

export async function closeOverlay(id, { force = false, silent = false } = {}) {
  const el = $(id);
  if (!el || el.classList.contains("hidden")) return true;
  const meta = overlayMeta.get(id) || {};
  if (!force && meta.dirtyForms?.length) {
    const dirty = meta.isDirty ? meta.isDirty() : meta.dirtyForms.some((fid) => isFormDirty(fid));
    if (dirty) {
      const ok = await confirmDialog({
        title: "Discard unsaved changes?",
        body: "You have unsaved entries in this form. Closing now will discard them.",
        confirmText: "Discard",
        cancelText: "Keep editing",
        destructive: true,
      });
      if (!ok) return false;
    }
  }
  el.classList.add("hidden");
  const panel = el.querySelector(".modal-panel");
  if (panel) panel.style.transform = "";
  const idx = overlayStack.indexOf(id);
  if (idx !== -1) overlayStack.splice(idx, 1);
  syncBodyLock();
  if (meta.triggerEl) meta.triggerEl.setAttribute("aria-expanded", "false");
  if (!silent && typeof meta.onClose === "function") meta.onClose();
  if (!silent && meta.restoreFocus !== false) {
    const orig = meta.origin;
    const target = orig && document.contains(orig) && !orig.disabled && orig.offsetWidth
      ? orig
      : ($("mobileMoreBtn")?.offsetWidth ? $("mobileMoreBtn") : null);
    target?.focus();
  }
  overlayMeta.delete(id);
  return true;
}

export function handleOverlayKeydown(e) {
  if (document.querySelector("dialog[open]")) return false;
  const topId = topOverlayId();
  if (!topId) return false;
  const modal = $(topId);
  const meta = overlayMeta.get(topId) || {};
  if (e.key === "Escape") {
    e.preventDefault();
    if (typeof meta.onEscape === "function") meta.onEscape();
    else void closeOverlay(topId);
    return true;
  }
  if (e.key === "Tab") {
    const items = getFocusable(modal);
    if (!items.length) { e.preventDefault(); return true; }
    const idx = items.indexOf(document.activeElement);
    e.preventDefault();
    const next = idx === -1 ? 0 : (idx + (e.shiftKey ? -1 : 1) + items.length) % items.length;
    items[next]?.focus();
    return true;
  }
  return false;
}

export function wireOverlayShell() {
  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    backdrop.addEventListener("click", (e) => {
      if (e.target !== backdrop) return;
      const meta = overlayMeta.get(backdrop.id) || {};
      if (typeof meta.onBackdrop === "function") meta.onBackdrop();
      else void closeOverlay(backdrop.id);
    });

    // Real mobile swipe-to-dismiss on bottom sheet handle / header
    const panel = backdrop.querySelector(".modal-panel");
    if (!panel) return;
    let startY = null;
    let currentY = 0;
    let dragging = false;
    panel.addEventListener("touchstart", (e) => {
      if (window.innerWidth > 767 || e.touches.length !== 1) return;
      const fromHandle = e.target.closest(".sheet-drag-handle, .pump-sheet-head");
      if (!fromHandle) return;
      startY = e.touches[0].clientY;
      currentY = 0;
      dragging = true;
      panel.style.transition = "none";
    }, { passive: true });
    panel.addEventListener("touchmove", (e) => {
      if (!dragging || startY === null) return;
      const dy = e.touches[0].clientY - startY;
      if (dy > 0) {
        currentY = dy;
        panel.style.transform = `translateY(${dy}px)`;
      }
    }, { passive: true });
    panel.addEventListener("touchend", () => {
      if (!dragging) return;
      dragging = false;
      panel.style.transition = "transform 180ms cubic-bezier(0.16, 1, 0.3, 1)";
      if (currentY > 90) {
        void closeOverlay(backdrop.id).then((closed) => {
          if (!closed) panel.style.transform = "";
        });
      } else {
        panel.style.transform = "";
      }
      startY = null;
      currentY = 0;
    });
  });
}

let dialogResolve = null;

export function confirmDialog({
  title = "Confirm action",
  body = "Are you sure you want to continue?",
  confirmText = "Confirm",
  cancelText = "Cancel",
  destructive = false,
} = {}) {
  const dlg = $("confirmDialog");
  if (!dlg || typeof dlg.showModal !== "function") {
    return Promise.resolve(window.confirm(`${title}\n\n${body}`));
  }
  if (dialogResolve) {
    try { dlg.close("cancel"); } catch {}
    dialogResolve(false);
    dialogResolve = null;
  }
  $("confirmDialogTitle").textContent = title;
  $("confirmDialogBody").textContent = body;
  const okBtn = $("confirmDialogOk");
  const cancelBtn = $("confirmDialogCancel");
  okBtn.textContent = confirmText;
  cancelBtn.textContent = cancelText;
  okBtn.className = destructive ? "btn btn-danger btn-sm" : "btn btn-primary btn-sm";
  return new Promise((resolve) => {
    dialogResolve = resolve;
    const finish = (val) => {
      if (dialogResolve !== resolve) return;
      dialogResolve = null;
      if (dlg.open) dlg.close(val ? "ok" : "cancel");
      resolve(val);
    };
    okBtn.onclick = () => finish(true);
    cancelBtn.onclick = () => finish(false);
    dlg.oncancel = (ev) => { ev.preventDefault(); finish(false); };
    dlg.showModal();
    cancelBtn.focus();
  });
}

export function promptDialog({
  title = "Enter value",
  body = "",
  label = "Value",
  defaultValue = "",
  inputType = "text",
  placeholder = "",
  min,
  step,
  confirmText = "Save",
} = {}) {
  const dlg = $("promptDialog");
  if (!dlg || typeof dlg.showModal !== "function") {
    return Promise.resolve(window.prompt(body || title, defaultValue));
  }
  $("promptDialogTitle").textContent = title;
  $("promptDialogBody").textContent = body;
  $("promptDialogBody").classList.toggle("hidden", !body);
  $("promptDialogLabel").textContent = label;
  const input = $("promptDialogInput");
  input.type = inputType;
  input.value = defaultValue ?? "";
  input.placeholder = placeholder;
  if (min !== undefined) input.min = String(min); else input.removeAttribute("min");
  if (step !== undefined) input.step = String(step); else input.removeAttribute("step");
  $("promptDialogOk").textContent = confirmText;

  return new Promise((resolve) => {
    let settled = false;
    const done = (val) => {
      if (settled) return;
      settled = true;
      if (dlg.open) dlg.close();
      resolve(val);
    };
    $("promptDialogCancel").onclick = () => done(null);
    $("promptDialogForm").onsubmit = (e) => {
      e.preventDefault();
      done(input.value);
    };
    dlg.oncancel = (ev) => { ev.preventDefault(); done(null); };
    dlg.showModal();
    input.focus();
    if (inputType === "text" || inputType === "number") input.select();
  });
}

const MAX_TOASTS = 3;

export function showToast(msg, type = "info", opts = {}) {
  const host = $("toastContainer");
  if (!host) return;
  const text = typeof opts.mask === "function" ? opts.mask(String(msg ?? "")) : String(msg ?? "");
  const cls = type === "success" ? "toast-ok" : type === "warning" ? "toast-warn" : type === "danger" ? "toast-danger" : "";
  const ic = type === "success" ? "check" : type === "warning" || type === "danger" ? "alert" : "sparkles";
  const color = type === "success" ? "var(--ok-text)" : type === "warning" ? "var(--warn-text)" : type === "danger" ? "var(--danger-text)" : "var(--accent-text)";

  while (host.children.length >= MAX_TOASTS) {
    host.firstElementChild?.remove();
  }

  const el = document.createElement("div");
  el.className = `toast ${cls}`;
  el.setAttribute("role", type === "danger" ? "alert" : "status");
  const undoHtml = opts.undo
    ? `<button type="button" class="toast-undo">${esc(opts.undo.label || "Undo")}</button>`
    : "";
  el.innerHTML = `<span style="color:${color}" aria-hidden="true">${icon(ic, 14)}</span><span class="flex-1 leading-snug">${esc(text)}</span>${undoHtml}<button type="button" class="toast-close" aria-label="Dismiss notification">×</button>`;
  host.appendChild(el);

  const dismiss = () => {
    if (!el.parentNode) return;
    el.style.opacity = "0";
    el.style.transform = "translateY(6px)";
    el.style.transition = "all 180ms ease";
    setTimeout(() => el.remove(), 190);
  };

  let remaining = opts.duration || (opts.undo ? 5500 : 3600);
  let started = Date.now();
  let timer = setTimeout(dismiss, remaining);
  const pause = () => {
    clearTimeout(timer);
    remaining = Math.max(800, remaining - (Date.now() - started));
  };
  const resume = () => {
    started = Date.now();
    clearTimeout(timer);
    timer = setTimeout(dismiss, remaining);
  };
  el.addEventListener("mouseenter", pause);
  el.addEventListener("mouseleave", resume);
  el.addEventListener("focusin", pause);
  el.addEventListener("focusout", resume);
  el.querySelector(".toast-close")?.addEventListener("click", () => { clearTimeout(timer); dismiss(); });
  if (opts.undo?.onClick) {
    el.querySelector(".toast-undo")?.addEventListener("click", async (e) => {
      e.currentTarget.disabled = true;
      clearTimeout(timer);
      await opts.undo.onClick();
      dismiss();
    });
  }
}

export const VEHICLE_ACCENT_SWATCHES = [
  { id: "indigo", label: "Indigo", hex: "#4f46e5" },
  { id: "emerald", label: "Emerald", hex: "#059669" },
  { id: "sky", label: "Sky", hex: "#0284c7" },
  { id: "amber", label: "Amber", hex: "#d97706" },
  { id: "rose", label: "Rose", hex: "#e11d48" },
  { id: "violet", label: "Violet", hex: "#7c3aed" },
];

export function getVehicleAccent(vehicleId) {
  try {
    const map = JSON.parse(localStorage.getItem("venue_vehicle_colors") || "{}");
    const hex = map[String(vehicleId || 1)];
    if (VEHICLE_ACCENT_SWATCHES.some((s) => s.hex === hex)) return hex;
  } catch {}
  return "#4f46e5";
}

export function setVehicleAccent(vehicleId, hex) {
  try {
    const map = JSON.parse(localStorage.getItem("venue_vehicle_colors") || "{}");
    map[String(vehicleId || 1)] = hex;
    localStorage.setItem("venue_vehicle_colors", JSON.stringify(map));
  } catch {}
  applyVehicleAccent(vehicleId);
}

export function applyVehicleAccent(vehicleId) {
  const hex = getVehicleAccent(vehicleId);
  document.documentElement.style.setProperty("--veh-accent", hex);
}

export function openShortcutSheet() {
  openOverlay("shortcutModal", { focusEl: $("closeShortcutModalBtn") });
}
