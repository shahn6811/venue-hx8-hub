const DB_NAME = "venue_hub_offline_v1";
const STORE = "write_queue";

function openDB() {
  return new Promise((resolve, reject) => {
    if (!window.indexedDB) { resolve(null); return; }
    const req = indexedDB.open(DB_NAME, 1);
    req.onupgradeneeded = () => {
      if (!req.result.objectStoreNames.contains(STORE)) {
        req.result.createObjectStore(STORE, { keyPath: "id", autoIncrement: true });
      }
    };
    req.onsuccess = () => { req.result.onversionchange = () => req.result.close(); resolve(req.result); };
    req.onerror = () => reject(req.error);
  });
}

let flushInFlight = null;
let queueDemoMode = false;

export function setQueueDemoMode(on) {
  queueDemoMode = Boolean(on);
}

const operationId = () => globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`;

export function computeRetryDelayMs(attempts) {
  return Math.min(15 * 60_000, 15_000 * (2 ** Math.min(Math.max(0, attempts - 1), 6)));
}

export async function enqueueWrite(url, method, bodyObj, idemKey = operationId()) {
  if (queueDemoMode) return false;
  let db;
  try {
    db = await openDB();
  } catch {
    return false;
  }
  if (!db) return false;
  try {
    return await new Promise((resolve) => {
      const tx = db.transaction(STORE, "readwrite");
      tx.objectStore(STORE).add({
        url,
        method,
        body: bodyObj,
        idemKey,
        attempts: 0,
        ts: Date.now(),
      });
      tx.oncomplete = () => {
        window.dispatchEvent(new Event("venue-queue-changed"));
        resolve(true);
      };
      tx.onerror = () => resolve(false);
    });
  } finally {
    db.close();
  }
}

export async function getQueueStats() {
  let db;
  try {
    db = await openDB();
  } catch {
    return { total: 0, pending: 0, rejected: 0, retrying: 0 };
  }
  if (!db) return { total: 0, pending: 0, rejected: 0, retrying: 0 };
  try {
    const items = await new Promise((resolve) => {
      const tx = db.transaction(STORE, "readonly");
      const req = tx.objectStore(STORE).getAll();
      req.onsuccess = () => resolve(req.result || []);
      req.onerror = () => resolve([]);
    });
    const now = Date.now();
    let pending = 0;
    let rejected = 0;
    let retrying = 0;
    for (const item of items) {
      if (item.rejected) rejected += 1;
      else if (item.nextRetryAt && item.nextRetryAt > now) retrying += 1;
      else pending += 1;
    }
    return { total: items.length, pending, rejected, retrying };
  } finally {
    db.close();
  }
}

export async function getQueueCount() {
  const stats = await getQueueStats();
  return stats.total;
}

async function storeChange(store, action) {
  await new Promise((resolve, reject) => {
    const tx = store.transaction(STORE, "readwrite");
    action(tx.objectStore(STORE));
    tx.oncomplete = resolve;
    tx.onabort = () => reject(tx.error);
  });
}

export async function reviewQueue(privateMode) {
  if (flushInFlight) await flushInFlight;
  const db = await openDB();
  if (!db) return;
  let items = [];
  try {
    items = await new Promise((resolve, reject) => {
      const req = db.transaction(STORE).objectStore(STORE).getAll();
      req.onsuccess = () => resolve(req.result || []);
      req.onerror = () => reject(req.error);
    });
  } catch (err) {
    db.close();
    throw err;
  }
  const modal = document.createElement("dialog");
  modal.className = "card p-5 space-y-3 text-primary";
  modal.style.cssText = "margin:auto;width:min(92vw,440px);max-height:85vh;overflow:auto";
  const title = document.createElement("h2");
  title.textContent = "Offline changes";
  modal.append(title);
  const button = (parent, label, handle) => {
    const el = document.createElement("button");
    el.className = "btn btn-sm";
    el.textContent = label;
    el.onclick = handle;
    parent.append(el);
  };
  for (const item of items) {
    const box = document.createElement("section");
    box.className = "space-y-2";
    const statusText = item.rejected
      ? `Needs review (${item.rejected})`
      : (item.nextRetryAt && item.nextRetryAt > Date.now()
        ? `Retrying later (attempt ${item.attempts || 1}${item.lastStatus ? ` · HTTP ${item.lastStatus}` : ""})`
        : "Waiting");
    const label = document.createElement("p");
    label.textContent = `${privateMode ? "Change" : item.url.split("/")[2]} · ${statusText}`;
    box.append(label);
    if (item.rejected && privateMode) {
      const note = document.createElement("p");
      note.className = "text-xs text-muted";
      note.textContent = "Turn off Privacy Mode to edit and retry this change.";
      box.append(note);
    } else if (item.rejected && !privateMode) {
      const fields = [];
      for (const [name, val] of Object.entries(item.body || {})) {
        if (typeof val !== "string" && typeof val !== "number" && typeof val !== "boolean") continue;
        if (name === "id" || name.endsWith("_id")) continue;
        const field = document.createElement("label");
        field.textContent = name.replaceAll("_", " ");
        const input = document.createElement("input");
        if (typeof val === "boolean") {
          input.type = "checkbox";
          input.checked = val;
        } else {
          input.className = "app-input";
          input.value = String(val);
          if (typeof val === "number") { input.type = "number"; input.step = "any"; input.required = true; }
        }
        field.append(input);
        box.append(field);
        fields.push([name, input, typeof val]);
      }
      button(box, "Save and retry", async () => {
        if (flushInFlight) return;
        for (const [name, input, kind] of fields) {
          if (kind === "boolean") {
            item.body[name] = input.checked;
          } else {
            if (!input.reportValidity()) return;
            item.body[name] = kind === "number" ? Number(input.value) : input.value;
          }
        }
        delete item.rejected;
        delete item.nextRetryAt;
        item.attempts = 0;
        await storeChange(db, s => s.put(item));
        modal.close();
      });
    } else if (item.nextRetryAt && item.nextRetryAt > Date.now()) {
      button(box, "Retry now", async () => {
        if (flushInFlight) return;
        delete item.nextRetryAt;
        await storeChange(db, s => s.put(item));
        modal.close();
      });
    }
    button(box, "Discard", async () => {
      if (flushInFlight || !confirm("Discard this unsynced change permanently?")) return;
      await storeChange(db, s => s.delete(item.id));
      modal.close();
    });
    modal.append(box);
  }
  button(modal, "Close", () => modal.close());
  modal.onclose = () => {
    modal.remove();
    db.close();
    window.dispatchEvent(new Event("venue-queue-changed"));
  };
  document.body.append(modal);
  modal.showModal();
}

export async function confirmQueueRemoval() {
  if (flushInFlight) await flushInFlight;
  const db = await openDB();
  if (!db) return true;
  try {
    const count = await new Promise((resolve, reject) => {
      const req = db.transaction(STORE).objectStore(STORE).count();
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
    if (count && !confirm(`Signing out will discard ${count} unsynced change(s). Sign out anyway?`)) return false;
    await storeChange(db, s => s.clear());
    return true;
  } finally {
    db.close();
  }
}

export async function flushQueue(onSynced) {
  if (flushInFlight) return flushInFlight;
  flushInFlight = (async () => {
    if (queueDemoMode || !navigator.onLine) return { synced: 0, rejected: 0, retrying: 0, authExpired: false };
    let db;
    try {
      db = await openDB();
    } catch {
      return { synced: 0, rejected: 0, retrying: 0, authExpired: false };
    }
    if (!db) return { synced: 0, rejected: 0, retrying: 0, authExpired: false };
    try {
      const items = await new Promise((resolve) => {
        const tx = db.transaction(STORE, "readonly");
        const req = tx.objectStore(STORE).getAll();
        req.onsuccess = () => resolve(req.result || []);
        req.onerror = () => resolve([]);
      });
      const now = Date.now();
      let synced = 0;
      let rejected = 0;
      let retrying = 0;
      let authExpired = false;
      const removeItem = (id) =>
        new Promise((resolve) => {
          const tx = db.transaction(STORE, "readwrite");
          tx.objectStore(STORE).delete(id);
          tx.oncomplete = () => resolve();
          tx.onerror = () => resolve();
        });
      for (const item of items) {
        if (item.rejected) continue;
        if (item.nextRetryAt && item.nextRetryAt > now) continue;
        try {
          const r = await fetch(item.url, {
            method: item.method,
            headers: {
              "Content-Type": "application/json",
              ...(item.idemKey ? { "Idempotency-Key": item.idemKey } : {}),
            },
            body: JSON.stringify(item.body),
          });
          if (r.ok) {
            await removeItem(item.id);
            synced += 1;
          } else if (r.status === 401) {
            authExpired = true;
            break;
          } else if (r.status === 408 || r.status === 429 || r.status >= 500) {
            const attempts = (item.attempts || 0) + 1;
            const nextRetryAt = Date.now() + computeRetryDelayMs(attempts);
            await storeChange(db, s => s.put({ ...item, attempts, lastStatus: r.status, nextRetryAt }));
            retrying += 1;
            break;
          } else if (r.status >= 400 && r.status < 500) {
            await storeChange(db, s => s.put({ ...item, rejected: r.status }));
            rejected += 1;
          }
        } catch {
          const attempts = (item.attempts || 0) + 1;
          const nextRetryAt = Date.now() + computeRetryDelayMs(attempts);
          await storeChange(db, s => s.put({ ...item, attempts, lastStatus: 0, nextRetryAt })).catch(() => {});
          retrying += 1;
          break;
        }
      }
      if (synced > 0 || rejected > 0 || retrying > 0) window.dispatchEvent(new Event("venue-queue-changed"));
      if (synced > 0 && onSynced) onSynced(synced);
      return { synced, rejected, retrying, authExpired };
    } finally {
      db.close();
    }
  })();
  try {
    return await flushInFlight;
  } finally {
    flushInFlight = null;
  }
}

export async function smartWrite(url, method, bodyObj, onBanner) {
  if (queueDemoMode) {
    return { ok: false, status: 0, demoBlocked: true, json: { error: "Exit Demo Mode to save changes." } };
  }
  const key = operationId();
  if (!navigator.onLine) {
    const queued = await enqueueWrite(url, method, bodyObj, key);
    if (onBanner) {
      onBanner(
        queued ? "Offline: saved locally and queued to auto-sync when back online." : "Offline and local storage is unavailable — try again online.",
        queued ? "warning" : "danger"
      );
    }
    return { queued, ok: queued };
  }
  let resp;
  try {
    resp = await fetch(url, {
      method,
      headers: { "Content-Type": "application/json", "Idempotency-Key": key },
      body: JSON.stringify(bodyObj),
    });
  } catch {
    const queued = await enqueueWrite(url, method, bodyObj, key);
    if (onBanner) {
      onBanner(
        queued ? "Network unreachable: queued offline for auto-sync." : "Network unreachable and offline queue failed.",
        queued ? "warning" : "danger"
      );
    }
    return { queued, ok: queued };
  }
  if (resp.status === 401) {
    window.location.href = "/login";
    return { ok: false, status: 401, json: { error: "Session expired." } };
  }
  if (resp.status === 502 || resp.status === 503 || resp.status === 504) {
    const queued = await enqueueWrite(url, method, bodyObj, key);
    if (onBanner) {
      onBanner(
        queued ? `Server temporarily unavailable (HTTP ${resp.status}): queued offline for auto-sync.` : `Server temporarily unavailable (HTTP ${resp.status}).`,
        queued ? "warning" : "danger"
      );
    }
    return { queued, ok: queued, status: resp.status };
  }
  const json = await resp.json().catch(() => ({}));
  return { ok: resp.ok, status: resp.status, json };
}
