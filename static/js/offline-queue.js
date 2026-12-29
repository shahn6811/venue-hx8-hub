// All JSON writes enter IndexedDB before the network. A short cross-tab
// claim covers one request. Server receipts also cover a crash after commit.
const DB = "venue_hub_offline_v1", STORE = "write_queue", VERSION = 2;
const uid = () => crypto.randomUUID();
let scope = "", demo = false, generation = 0, running, dialog;
const controllers = new Set();
const blocked = () => demo || !scope || !!localStorage.getItem("hub-logout-pending");
const changes = () => window.dispatchEvent(new Event("venue-queue-changed"));
const bus = typeof BroadcastChannel === "function" && typeof document !== "undefined"
  ? new BroadcastChannel("venue-sync-v2") : null;
if (bus) bus.onmessage = changes;
function notify() { changes(); bus?.postMessage("changed"); }

export function setQueueContext(owner) {
  if (scope === owner) return;
  generation++;
  scope = owner || "";
  controllers.forEach(c => c.abort());
  dialog?.close();
  changes();
}

export function setQueueDemoMode(on) {
  demo = Boolean(on);
  if (demo) setQueueContext("");
}

export function computeRetryDelayMs(attempts) {
  return Math.min(900000, 15000 * 2 ** Math.min(Math.max(0, attempts - 1), 6));
}

function openDB() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DB, VERSION);
    let cancelled = false;
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains(STORE)) db.createObjectStore(STORE, { keyPath:"id", autoIncrement:true });
    };
    request.onblocked = () => { cancelled = true; reject(new Error("Close older tabs to upgrade storage.")); };
    request.onerror = () => reject(request.error);
    request.onsuccess = () => {
      const db = request.result;
      if (cancelled) return db.close();
      db.onversionchange = () => db.close();
      resolve(db);
    };
  });
}

// Read and conditionally mutate within the same transaction. Never announce
// success on request.onsuccess, since quota failures may still abort commit.
async function transaction(action, mode = "readwrite") {
  const db = await openDB();
  try {
    return await new Promise((resolve, reject) => {
      const tx = db.transaction(STORE, mode);
      const store = tx.objectStore(STORE);
      const req = store.getAll();
      let value;
      tx.oncomplete = () => resolve(value);
      tx.onabort = tx.onerror = () => reject(tx.error || new Error("Device storage failed"));
      req.onsuccess = () => {
        try { value = action(req.result, store); }
        catch (e) { tx.abort(); reject(e); }
      };
    });
  } finally { db.close(); }
}

const mine = item => item.version === VERSION && item.scope === scope && !!item.idemKey;
const group = row => row.method === "PATCH" || row.url.endsWith("/confirm")
  ? row.url.replace(/\/confirm$/, "") : row.idemKey;
function heads(items) {
  const seen = new Set();
  return items.filter(item => {
    const key = group(item);
    if (!mine(item) || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}
const due = row => Math.max(row.leaseUntil || 0, row.nextRetryAt || 0);
export async function getQueueStats() {
  if (blocked()) return {total:0, pending:0, rejected:0, retrying:0};
  return transaction(items => {
    const active = heads(items), now = Date.now();
    const times = active.filter(r => !r.rejected).map(due);
    return {
      total: items.length, pending: times.filter(t => t <= now).length,
      rejected: items.filter(r => !mine(r) || r.rejected).length,
      retrying: times.filter(t => t > now).length,
      next: Math.min(...times.filter(t => t > now))
    };
  }, "readonly");
}
export async function getQueueCount() { return (await getQueueStats()).total; }

async function stage(url, method, body, idemKey = uid()) {
  if (blocked()) throw new Error("Reconnect to verify the hub.");
  const owner = scope, epoch = generation;
  const item = {version:VERSION, scope:owner, url, method, body, idemKey, attempts:0, ts:Date.now()};
  return transaction((rows, store) => {
    if (epoch !== generation || blocked()) throw new Error("Session changed");
    const same = rows.find(r => mine(r) && r.url === url && r.method === method &&
      JSON.stringify(r.body) === JSON.stringify(body));
    if (same) return same;
    store.add(item);
    return item;
  });
}

export async function enqueueWrite(...args) {
  if (blocked()) return false;
  await stage(...args);
  notify();
  return true;
}

async function send(item, multipart = false) {
  const controller = new AbortController();
  controllers.add(controller);
  const timer = setTimeout(() => controller.abort(), multipart ? 55000 : 30000);
  try {
    const headers = {"Idempotency-Key":item.idemKey, "X-Venue-Scope":item.scope};
    if (!multipart) headers["Content-Type"] = "application/json";
    const response = await fetch(item.url, {
      method:item.method, headers, body:multipart ? item.body : JSON.stringify(item.body),
      signal:controller.signal, redirect:"error", cache:"no-store"
    });
    const json = await response.json().catch(() => ({}));
    const status = response.status;
    const field = {costs:"cost", refuels:"refuel", trips:"trip", tyres:"tyre_log",
      reminders:"reminder", geofences:"geofence", documents:"document"}[item.url.split("/")[2]];
    const ok = json?.[field]?.id != null && response.ok && response.headers.get("X-Venue-Receipt") === item.idemKey &&
      response.headers.get("content-type")?.includes("application/json") && !!json && !json.error;
    return {ok:Boolean(ok), status, json};
  } catch { return {ok:false,status:0,json:{}}; }
  finally { clearTimeout(timer); controllers.delete(controller); }
}

const temporary = status => status < 400 || [408,425,429].includes(status) || status >= 500;

async function flush(onSynced) {
  const result = {synced:0, rejected:0, retrying:0, authExpired:false, replies:new Map()};
  const epoch = generation;
  const active = () => epoch === generation && !blocked() && navigator.onLine;
  while (active()) {
    const item = await transaction((rows, store) => {
      if (!active()) return;
      const row = heads(rows).find(r => !r.rejected && due(r) <= Date.now());
      if (!row) return;
      row.claim = uid();
      row.leaseUntil = Date.now() + 45000;
      store.put(row);
      return row;
    });
    if (!item || !active()) break;
    const reply = await send(item);
    const {status, ok} = reply;
    const saved = await transaction((rows, store) => {
      const current = rows.find(r => r.id === item.id && r.claim === item.claim);
      if (!current) return false;
      if (ok) store.delete(item.id);
      else {
        delete current.claim;
        delete current.leaseUntil;
        current.lastStatus = status;
        if (status === 401) current.nextRetryAt = Date.now() + 15000;
        else if (temporary(status)) current.nextRetryAt = Date.now() + computeRetryDelayMs(++current.attempts);
        else {
          current.rejected = status;
          current.error = String(reply.json?.error || "Check the saved details.").slice(0,240);
        }
        store.put(current);
      }
      return true;
    });
    if (!saved || epoch !== generation) break;
    result.replies.set(item.idemKey, reply);
    if (ok) result.synced++;
    else if (status === 401) { result.authExpired = true; window.dispatchEvent(new Event("venue-auth-required")); break; }
    else if (temporary(status)) result.retrying++;
    else result.rejected++;
  }
  if (result.synced && epoch === generation) onSynced?.(result.synced);
  return result;
}

export function flushQueue(onSynced) {
  if (!running) {
    running = flush(onSynced).finally(() => { running = null; });
  }
  return running;
}

export async function smartWrite(url, method, body, banner) {
  if (demo) return {ok:false,demoBlocked:true,json:{error:"Exit demo first."}};
  if (blocked() || ("vehicle_id" in body && !body.vehicle_id)) {
    return {ok:false,json:{error:"Reconnect and select a vehicle before saving."}};
  }
  let item;
  try {
    item = await stage(url, method, body);
    if (navigator.onLine) {
      const result = await flushQueue();
      const reply = result.replies.get(item.idemKey);
      if (result.synced && (!reply?.json?.dashboard || result.synced > 1))
        window.dispatchEvent(new Event("venue-refresh-dashboard"));
      if (reply?.ok) return reply;
      if (reply && reply.status !== 401 && !temporary(reply.status)) {
        banner?.("Saved for review. Open Offline changes to correct it.", "warning");
        return {...reply, queued:true};
      }
    }
    banner?.("Saved on this device. Open Offline changes for sync status.", "warning");
    return {ok:true, queued:true};
  } catch {
    return {ok:false, json:{error:"Could not verify local storage. Check Offline changes before retrying."}};
  } finally { notify(); }
}

// Online-only uploads keep an operation ID for the exact same form and
// bytes. Never persist the receipt photo or document itself in the queue.
export async function uploadOnce(url, method, body) {
  if (blocked() || !navigator.onLine) throw new Error("Reconnect to upload.");
  const epoch = generation;
  const hash = async bytes => Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))).join(".");
  const parts = [];
  for (const [name, value] of body) parts.push([name, typeof value === "string" ? value :
    [value.name, await hash(await value.arrayBuffer())]]);
  const slot = "venue-upload-" + await hash(new TextEncoder().encode(JSON.stringify([scope,url,method,parts])));
  if (epoch !== generation || blocked()) throw new Error("Session changed");
  const idemKey = sessionStorage.getItem(slot) || uid();
  sessionStorage.setItem(slot, idemKey);
  const reply = await send({url,method,body,scope,idemKey}, true);
  if (reply.ok) sessionStorage.removeItem(slot);
  if (!reply.ok && !reply.json?.error) throw new Error("Upload unconfirmed");
  return reply;
}

export function closeQueue() { dialog?.close(); }

export async function reviewQueue(privateMode) {
  if (blocked()) return;
  const epoch = generation;
  const rows = await transaction(items => items, "readonly");
  if (blocked() || epoch !== generation) return;
  closeQueue();
  const modal = document.createElement("dialog");
  dialog = modal;
  modal.className = "card p-5 space-y-3 text-primary offline-review";
  modal.setAttribute("aria-label","Offline changes");
  const add = (parent, tag, text) => {
    const el = document.createElement(tag);
    el.textContent = text;
    parent.append(el);
    return el;
  };
  const button = (parent, text, fn) => {
    const el = add(parent,"button",text);
    el.className = "btn";
    el.onclick = async () => {
      try { await fn(); }
      catch { add(parent,"p","The queue changed or storage failed. Reopen to check."); }
    };
  };
  add(modal, "h2", "Offline changes");
  if (!rows.length) add(modal, "p", "All caught up. No changes waiting on this device.");
  for (const item of rows) {
    const box = add(modal,"section","");
    if (!mine(item)) {
      add(box,"p","Older version or different account. Isolated from sync. Check the original records before discarding.");
    } else {
      const title = privateMode ? "Change" : [item.url.split("/")[2], item.body.title || item.body.name,
        item.body.vehicle_id && "Vehicle " + item.body.vehicle_id,
        (item.body.amount || item.body.cost_inr) && "₹" + (item.body.amount || item.body.cost_inr)
      ].filter(Boolean).join(" · ");
      add(box,"strong",title);
      add(box,"p",new Date(item.ts).toLocaleString());
      const waiting = due(item) > Date.now();
      const state = item.rejected ? "Review · HTTP " + item.rejected :
        item.claim && waiting ? "Sending…" : item.lastStatus === 401 ? "Sign in to continue" :
        waiting ? "Next retry " + new Date(due(item)).toLocaleTimeString() : "Waiting for sync";
      add(box,"p",state);
      if (item.rejected && !privateMode) add(box,"p",item.error);
    }
    if (item.claim && due(item) > Date.now()) continue;
    const change = async (remove, body) => {
      await transaction((items, store) => {
        const latest = items.find(r => r.id === item.id);
        if (blocked() || epoch !== generation || !latest || JSON.stringify(latest) !== JSON.stringify(item)) {
          throw new Error("Stale review");
        }
        if (remove) store.delete(item.id);
        else {
          if (body) {
            latest.body = body;
            latest.idemKey = uid();
          }
          delete latest.rejected;
          delete latest.error;
          latest.nextRetryAt = 0;
          latest.attempts = 0;
          store.put(latest);
        }
      });
      modal.close();
      notify();
    };
    if (mine(item) && !item.rejected) {
      if (item.lastStatus === 401) button(box,"Sign in",()=>location.assign("/login"));
      else button(box,"Retry now",()=>change(false));
    } else if (mine(item) && [400,422].includes(item.rejected) && !privateMode) {
      const fields = [];
      for (const [name, val] of Object.entries(item.body)) {
        if (name === "id" || name.endsWith("_id") || name === "edit_revision" || typeof val === "object" && val !== null) continue;
        const label = add(box,"label",name.replaceAll("_"," "));
        const input = add(label,"input","");
        input.className = "app-input";
        if (typeof val === "boolean") { input.type = "checkbox"; input.checked = val; }
        else {
          if (typeof val === "number") { input.type="number"; input.step="any"; input.required=true; }
          input.value = val ?? "";
        }
        fields.push([name,input,val]);
      }
      button(box,"Save and retry",async()=>{
        const body = {...item.body};
        for (const [name,input,val] of fields) {
          if (!input.reportValidity()) return;
          body[name] = typeof val === "number" ? input.valueAsNumber : typeof val === "boolean"
            ? input.checked : val === null && !input.value ? null : input.value;
        }
        await change(false,body);
      });
    } else if (mine(item)) {
      add(box,"p",privateMode ? "Turn off privacy to review." : "Compare with the latest record before discarding and re-entering.");
    }
    button(box,"Discard",()=>confirm("Discard this change permanently?") && change(true));
  }
  button(modal,"Close",()=>modal.close());
  modal.onclose = () => { modal.remove(); if (dialog === modal) dialog = null; };
  document.body.append(modal);
  modal.showModal();
}

export async function confirmQueueRemoval() {
  const count = await transaction(rows => rows.length, "readonly");
  return !count || confirm(`Sign out and discard ${count} device change(s), including isolated entries? A request already sent may have committed.`);
}

export async function clearQueue() {
  await transaction((_, store) => store.clear());
  notify();
}
