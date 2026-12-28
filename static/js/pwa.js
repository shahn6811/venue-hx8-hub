import { flushQueue, getQueueCount, reviewQueue } from "./offline-queue.js";
import { isPrivacyMode } from "./demo-mode.js";
import { showBanner } from "./core.js";

let deferredPrompt = null;

export function initPWA(onSyncComplete) {
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", () => {
      navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {});
    });
  }

  const installBtn = document.getElementById("pwaInstallBtn");
  window.addEventListener("beforeinstallprompt", (e) => {
    e.preventDefault();
    deferredPrompt = e;
    if (installBtn) installBtn.classList.remove("hidden");
  });

  if (installBtn) {
    installBtn.addEventListener("click", async () => {
      if (!deferredPrompt) return;
      deferredPrompt.prompt();
      await deferredPrompt.userChoice;
      deferredPrompt = null;
      installBtn.classList.add("hidden");
    });
  }

  const offBadge = document.getElementById("offlineBadge");
  offBadge?.addEventListener("click", () => reviewQueue(isPrivacyMode()).catch(() => showBanner("Cannot access the offline queue.", "warning")));
  async function updateNet() {
    const q = await getQueueCount();
    if (!offBadge) return;
    if (!navigator.onLine) {
      offBadge.classList.remove("hidden");
      offBadge.textContent = q > 0 ? `Offline • ${q} queued` : "Offline mode";
    } else if (q > 0) {
      offBadge.classList.remove("hidden");
      offBadge.textContent = `Syncing ${q}…`;
      const res = await flushQueue((n) => {
        showBanner(`Synced ${n} offline change(s)!`, "success");
        if (onSyncComplete) onSyncComplete();
      });
      if (res?.rejected > 0) {
        showBanner(`${res.rejected} change(s) need review. Open the pending badge.`, "warning");
      }
      if (res?.authExpired) {
        offBadge.textContent = `${q} pending (sign in)`;
        return;
      }
      const left = await getQueueCount();
      if (left === 0) offBadge.classList.add("hidden");
      else offBadge.textContent = `${left} pending · Review`;
    } else {
      offBadge.classList.add("hidden");
    }
  }

  window.addEventListener("online", updateNet);
  window.addEventListener("offline", updateNet);
  window.addEventListener("venue-queue-changed", updateNet);
  updateNet();
}
