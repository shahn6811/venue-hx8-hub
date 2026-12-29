import { flushQueue, getQueueStats, reviewQueue } from "./offline-queue.js";
import { isPrivacyMode } from "./demo-mode.js";
import { showBanner } from "./core.js";

let deferredPrompt = null;
let lastAuthExpired = false;

export function initPWA(onSyncComplete) {
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", () => {
      navigator.serviceWorker.register("/sw.js", { scope: "/" }).then((reg) => {
        reg.addEventListener("updatefound", () => {
          const worker = reg.installing;
          if (!worker) return;
          worker.addEventListener("statechange", () => {
            if (worker.state === "installed" && navigator.serviceWorker.controller) {
              showBanner("App update ready — reload to use the latest version.", "info");
            }
          });
        });
      }).catch(() => {});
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
  offBadge?.addEventListener("click", () => {
    if (lastAuthExpired) {
      window.location.href = "/login";
      return;
    }
    reviewQueue(isPrivacyMode()).catch(() => showBanner("Cannot access the offline queue.", "warning"));
  });

  async function updateNet() {
    try {
      const stats = await getQueueStats();
      if (!offBadge) return;
      if (!navigator.onLine) {
        lastAuthExpired = false;
        offBadge.classList.remove("hidden");
        offBadge.textContent = stats.total > 0 ? `Offline • ${stats.total} queued` : "Offline mode";
      } else if (stats.pending > 0) {
        offBadge.classList.remove("hidden");
        offBadge.textContent = `Syncing ${stats.pending}…`;
        const res = await flushQueue((n) => {
          showBanner(`Synced ${n} offline change(s)!`, "success");
          if (onSyncComplete) onSyncComplete();
        });
        if (res?.rejected > 0) {
          showBanner(`${res.rejected} change(s) need review. Open the pending badge.`, "warning");
        }
        if (res?.authExpired) {
          lastAuthExpired = true;
          const after = await getQueueStats();
          offBadge.textContent = `${after.total} pending (sign in)`;
          return;
        }
        lastAuthExpired = false;
        const after = await getQueueStats();
        if (after.total === 0) offBadge.classList.add("hidden");
        else if (after.retrying > 0) offBadge.textContent = `${after.total} pending · Retrying`;
        else offBadge.textContent = `${after.total} pending · Review`;
      } else if (stats.total > 0) {
        lastAuthExpired = false;
        offBadge.classList.remove("hidden");
        offBadge.textContent = stats.retrying > 0 && stats.rejected === 0
          ? `${stats.total} pending · Retrying`
          : `${stats.total} pending · Review`;
      } else {
        lastAuthExpired = false;
        offBadge.classList.add("hidden");
      }
    } catch {
      showBanner("Cannot sync offline queue right now.", "warning");
    }
  }

  window.addEventListener("online", updateNet);
  window.addEventListener("offline", updateNet);
  window.addEventListener("venue-queue-changed", updateNet);
  updateNet();
}
