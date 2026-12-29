import {clearQueue, confirmQueueRemoval, setQueueContext} from "./offline-queue.js";
import {forgetPack} from "./offline-pack.js";

const PENDING = "hub-logout-pending";
const marker = localStorage.getItem("hub-signout");
export const pendingLogout = () => !!localStorage.getItem(PENDING);
function lock() {
  document.documentElement.style.display = "none";
  setQueueContext("");
  location.replace("/static/offline.html");
}
export function watchSession() {
  for (const key of ["venue_parking_note_offline","venue_emergency_card_offline","venue_last_station"])
    localStorage.removeItem(key);
  void window.caches?.delete("venue-docs-v1");
  window.addEventListener("storage", e => {
    if ((e.key === PENDING && e.newValue) || e.key === "hub-signout") lock();
  });
  window.addEventListener("pageshow", () => {
    if (pendingLogout() || localStorage.getItem("hub-signout") !== marker) lock();
  });
  if (pendingLogout()) lock();
}
export async function signOut() {
  let discard = false;
  try { discard = await confirmQueueRemoval(); }
  catch {
    if (!confirm("Storage unavailable. Lock now and clear pending changes when storage returns?")) return;
    discard = true;
  }
  if (!discard) return;
  localStorage.setItem(PENDING, String(Date.now()));
  localStorage.setItem("hub-signout", String(Date.now()));
  forgetPack();
  localStorage.removeItem("hub-last-sync");
  lock();
}
export async function finishLogout() {
  const pending = localStorage.getItem(PENDING);
  if (!pending) return;
  const request = fetch("/logout", {method:"POST",headers:{Accept:"application/json"},
    redirect:"error",signal:AbortSignal.timeout(10000)}).then(async r => {
      if (!r.ok || !(await r.json()).ok) throw new Error("Sign-out pending");
    });
  await Promise.all([request, clearQueue(), window.caches?.delete("venue-docs-v1")]);
  if (localStorage.getItem(PENDING) === pending) {
    localStorage.removeItem(PENDING);
    location.replace("/login");
  }
}
