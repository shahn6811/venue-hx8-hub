import {finishLogout,pendingLogout} from "./session-lock.js";
import {openPack,packInfo,forgetPack} from "./offline-pack.js";
const el = id => document.getElementById(id);
const status = el("status");
const urls = [];
function lock() {
  for (const url of urls.splice(0)) URL.revokeObjectURL(url);
  el("details").replaceChildren();
  el("pass").value="";
  el("lock").hidden=true;
  el("remove").hidden = el("unlock").hidden = !packInfo() || pendingLogout();
}
lock();
const last = Number(localStorage.getItem("hub-last-sync"));
if (last) el("age").textContent = "Last dashboard sync · " + new Date(last).toLocaleString();
if (location.pathname === "/phone-gps") status.textContent = "Phone tracking needs an online session and permission.";
async function retry() {
  if (pendingLogout()) {
    lock();
    status.textContent = "Locked on this device. Reconnect to finish signing out.";
    try { await finishLogout(); }
    catch { status.textContent = "Sign-out pending. Check your connection and device storage, then retry."; }
  } else if (navigator.onLine) location.replace(location.pathname === "/static/offline.html" ? "/" : location.href);
  else status.textContent = "Still offline. Your dashboard will reconnect when the network returns.";
}
if (pendingLogout()) retry();
window.addEventListener("online",retry);
window.addEventListener("storage",lock);
navigator.serviceWorker?.addEventListener("message", e => {
  if (e.data?.type === "PACK_REVOKED") { forgetPack(); lock(); }
});
window.addEventListener("pagehide",lock);
document.addEventListener("visibilitychange",()=>{if(document.hidden) lock();});
el("retry").onclick=retry;
el("lock").onclick=lock;
el("remove").onclick=()=>{forgetPack();lock();};
el("unlock").onsubmit=async e=>{
  e.preventDefault();
  try {
    const {data,read} = await openPack(el("pass").value);
    const root=el("details");
    const list = Object.entries({...data.contacts,...data.spot}).filter(([,v])=>v)
      .map(([k,v])=>k.replaceAll("_"," ")+" · "+v);
    root.textContent=list.join("\n");
    for (const [index,[name,title]] of data.files.entries()) {
      const blob = new Blob([await read(index)], {type:"application/octet-stream"});
      const a=document.createElement("a");
      a.href=URL.createObjectURL(blob);
      urls.push(a.href);
      a.download=name;
      a.textContent="Download · "+title;
      root.append(a);
    }
    if (document.hidden || !packInfo()) return lock();
    el("unlock").hidden=true;
    el("lock").hidden=false;
    status.textContent="Saved copy · locks in one minute. Downloads remain on your device.";
    setTimeout(lock,Math.min(60000,packInfo().until-Date.now()));
  } catch { lock();status.textContent="Could not unlock. Check the passphrase or save a fresh copy."; }
  finally { el("pass").value=""; }
};