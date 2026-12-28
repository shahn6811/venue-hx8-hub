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

const operationId = () => globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`;

export async function enqueueWrite(url, method, bodyObj, idemKey = operationId()) {
  let db;
  try {
    db = await openDB();
  } catch {
    return false;
  }
  if (!db) return false;
  return new Promise((resolve) => {
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).add({
      url,
      method,
      body: bodyObj,
      idemKey,
      ts: Date.now(),
    });
    tx.oncomplete = () => {
      window.dispatchEvent(new Event("venue-queue-changed"));
      resolve(true);
    };
    tx.onerror = () => resolve(false);
  });
}

export async function getQueueCount() {
  let db;
  try {
    db = await openDB();
  } catch {
    return 0;
  }
  if (!db) return 0;
  return new Promise((resolve) => {
    const tx = db.transaction(STORE, "readonly");
    const req = tx.objectStore(STORE).count();
    req.onsuccess = () => resolve(req.result || 0);
    req.onerror = () => resolve(0);
  });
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
  const items = await new Promise((resolve, reject) => {
    const req = db.transaction(STORE).objectStore(STORE).getAll();
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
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
    const label = document.createElement("p");
    label.textContent = (privateMode ? "Change" : item.url.split("/")[2]) +
      (item.rejected ? " · Needs review (" + item.rejected + ")" : " · Waiting");
    box.append(label);
    if (item.rejected && !privateMode) {
      const fields = [];
      for (const [name, val] of Object.entries(item.body)) {
        if (typeof val !== "string" && typeof val !== "number") continue;
        if (name === "id" || name.endsWith("_id")) continue;
        const field = document.createElement("label");
        field.textContent = name.replaceAll("_", " ");
        const input = document.createElement("input");
        input.className = "app-input";
        input.value = String(val);
        if (typeof val === "number") { input.type = "number"; input.step = "any"; input.required = true; }
        field.append(input);
        box.append(field);
        fields.push([name, input]);
      }
      button(box, "Save and retry", async () => {
        if (flushInFlight) return;
        for (const [name, input] of fields) {
          if (!input.reportValidity()) return;
          item.body[name] = input.type === "number" ? Number(input.value) : input.value;
        }
        delete item.rejected;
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
  const count = await new Promise((resolve, reject) => {
    const req = db.transaction(STORE).objectStore(STORE).count();
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
  if (count && !confirm(`Signing out will discard ${count} unsynced change(s). Sign out anyway?`)) return false;
  await storeChange(db, s => s.clear());
  db.close();
  return true;
}

export async function flushQueue(onSynced) {
  if (flushInFlight) return flushInFlight;
  flushInFlight = (async () => {
    if (!navigator.onLine) return { synced: 0, rejected: 0, authExpired: false };
    let db;
    try {
      db = await openDB();
    } catch {
      return { synced: 0, rejected: 0, authExpired: false };
    }
    if (!db) return { synced: 0, rejected: 0, authExpired: false };
try {
    const items = await new Promise((resolve) => {
      const tx = db.transaction(STORE, "readonly");
      const req = tx.objectStore(STORE).getAll();
      req.onsuccess = () => resolve(req.result || []);
      req.onerror = () => resolve([]);
    });
    let synced = 0;
    let rejected = 0;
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
        } else if (r.status >= 400 && r.status < 500 && r.status !== 408 && r.status !== 429) {
          await storeChange(db, s => s.put({ ...item, rejected: r.status }));
          rejected += 1;
        }
      } catch {
        break;
      }
    }
    if (synced > 0 || rejected > 0) window.dispatchEvent(new Event("venue-queue-changed"));
    if (synced > 0 && onSynced) onSynced(synced);
    return { synced, rejected, authExpired };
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
  try {
    const resp = await fetch(url, {
      method,
      headers: { "Content-Type": "application/json", "Idempotency-Key": key },
      body: JSON.stringify(bodyObj),
    });
    if (resp.status === 401) {
      window.location.href = "/login";
      return { ok: false, status: 401, json: { error: "Session expired." } };
    }
    if (resp.status >= 500) throw new Error("Temporary server failure");
    const json = await resp.json().catch(() => ({}));
    return { ok: resp.ok, status: resp.status, json };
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
}
