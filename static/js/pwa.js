import {flushQueue, getQueueStats, reviewQueue, setQueueContext} from "./offline-queue.js";
import {isPrivacyMode} from "./demo-mode.js";
import {showBanner, state} from "./core.js";
import {watchSession, pendingLogout} from "./session-lock.js";
import {savePack, forgetPack} from "./offline-pack.js";
export {signOut} from "./session-lock.js";
export {forgetPack,checkPack} from "./offline-pack.js";

function installUI() {
  const help = document.getElementById("installHelp");
  const button = document.getElementById("pwaInstallBtn");
  let prompt = window.venueInstallPrompt;
  function installed() {
    button.hidden = true;
    help.textContent = "Installed on this device";
  }
  window.addEventListener("beforeinstallprompt", event => {
    event.preventDefault();
    prompt = event;
    button.classList.remove("hidden");
  });
  if (prompt) button.classList.remove("hidden");
  window.addEventListener("appinstalled", installed);
  if (matchMedia("(display-mode: standalone)").matches || navigator.standalone) installed();
  help.onclick = button.onclick = async () => {
    if (prompt) {
      const offer = prompt;
      prompt = window.venueInstallPrompt = null;
      try {
        await offer.prompt();
        if ((await offer.userChoice).outcome === "accepted") return installed();
      } catch {}
    }
    document.getElementById("installDialog").showModal();
  };
  if (!("serviceWorker" in navigator)) {
    showBanner("Offline startup unavailable. Use HTTPS in a supported browser.", "warning");
    return;
  }
  const update = document.getElementById("updateHub");
  navigator.serviceWorker.register("/sw.js", {scope:"/",updateViaCache:"none"}).then(reg=>{
    const ready = () => {
      if (!reg.waiting || !navigator.serviceWorker.controller) return;
      update.hidden = false;
      update.onclick = () => {
        if (!navigator.onLine || !confirm("Reload the app? Unsubmitted form entries will be lost. Queued changes are kept.")) return;
        navigator.serviceWorker.addEventListener("controllerchange",()=>location.reload(),{once:true});
        reg.waiting?.postMessage({type:"ACTIVATE_UPDATE"});
      };
    };
    const watch = () => reg.installing?.addEventListener("statechange",ready);
    reg.addEventListener("updatefound",watch);
    watch();
    ready();
  }).catch(()=>showBanner("Offline setup failed. Reconnect and reload to retry.", "warning"));
}

export function initPWA(onSyncComplete) {
  watchSession();
  if (pendingLogout()) return;
  installUI();
  window.addEventListener("venue-refresh-dashboard",()=>onSyncComplete());
  navigator.serviceWorker?.addEventListener("message", event => {
    if (event.data?.type === "PACK_REVOKED") void forgetPack();
  });
  const form = document.getElementById("savePack");
  const message = document.getElementById("packStatus");
  if (form && message) {
    form.onsubmit = async event => {
      event.preventDefault();
      const pass = form.elements.pass;
      if (isPrivacyMode() || !navigator.onLine) {
        message.textContent = "Connect and leave privacy mode to save a copy.";
        pass.value = "";
        return;
      }
      const button = form.querySelector("button");
      if (button) button.disabled = true;
      message.textContent = "Protecting this device copy…";
      try {
        await savePack(state.data,pass.value,()=>state.data);
        message.textContent = "Copy saved for 24 hours. Open the offline screen to unlock.";
      } catch { message.textContent = "Copy unavailable. Verify access, storage and connection."; }
      finally { pass.value = ""; if (button) button.disabled = false; }
    };
  }
  const forgetBtn = document.getElementById("forgetPack");
  if (forgetBtn) {
    forgetBtn.onclick = async () => {
      await forgetPack();
      if (message) message.textContent = "Device copy removed.";
    };
  }

  const badge = document.getElementById("offlineBadge");
  let timer, busy = false, dirty = false, auth = false;
  badge.onclick = () => {
    if (auth) return location.assign("/login");
    reviewQueue(isPrivacyMode()).catch(()=>showBanner("Cannot access device storage.", "warning"));
  };
  async function update() {
    if (busy) { dirty = true; return; }
    if (pendingLogout()) return;
    busy = true;
    clearTimeout(timer);
    try {
      let stats = await getQueueStats();
      if (navigator.onLine && stats.pending && !auth) {
        badge.classList.remove("hidden");
        badge.textContent = "Syncing " + stats.pending;
        const result = await flushQueue();
        if (result.synced) {
          showBanner(`Synced ${result.synced} change(s).`, "success");
          onSyncComplete();
        }
        if (result.authExpired) auth = true;
        stats = await getQueueStats();
      }
      badge.classList.toggle("hidden", navigator.onLine && !stats.total && !auth);
      badge.textContent = auth ? "Sign in" : !navigator.onLine ? (stats.total ? `Offline · ${stats.total}` : "Offline") :
        stats.rejected ? `Review · ${stats.total}` : `Pending · ${stats.total}`;
      if (!auth && navigator.onLine) {
        if (stats.pending) timer = setTimeout(update, 500);
        else if (Number.isFinite(stats.next)) timer = setTimeout(update, Math.max(100,stats.next-Date.now()));
      }
    } catch {
      badge.classList.remove("hidden");
      badge.textContent = "Storage error";
      showBanner("Unable to verify changes on this device. Check storage before retrying.", "warning");
    } finally {
      busy = false;
      if (dirty) { dirty = false; void update(); }
    }
  }
  for (const event of ["online","offline","venue-queue-changed","pageshow"]) window.addEventListener(event,update);
  document.addEventListener("visibilitychange",()=>{ if (!document.hidden) void update(); });
  window.addEventListener("venue-auth-required",()=>{
    auth = true;
    forgetPack();
    void update();
  });
  update();
}
