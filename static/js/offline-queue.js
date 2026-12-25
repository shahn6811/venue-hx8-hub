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
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

export async function enqueueWrite(url, method, bodyObj) {
  const db = await openDB();
  if (!db) return false;
  return new Promise((resolve) => {
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).add({ url, method, body: bodyObj, ts: Date.now() });
    tx.oncomplete = () => resolve(true);
    tx.onerror = () => resolve(false);
  });
}

export async function getQueueCount() {
  const db = await openDB();
  if (!db) return 0;
  return new Promise((resolve) => {
    const tx = db.transaction(STORE, "readonly");
    const req = tx.objectStore(STORE).count();
    req.onsuccess = () => resolve(req.result || 0);
    req.onerror = () => resolve(0);
  });
}

export async function flushQueue(onSynced) {
  if (!navigator.onLine) return 0;
  const db = await openDB();
  if (!db) return 0;
  const items = await new Promise((resolve) => {
    const tx = db.transaction(STORE, "readonly");
    const req = tx.objectStore(STORE).getAll();
    req.onsuccess = () => resolve(req.result || []);
    req.onerror = () => resolve([]);
  });
  let synced = 0;
  for (const item of items) {
    try {
      const r = await fetch(item.url, {
        method: item.method,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(item.body),
      });
      if (r.ok) {
        await new Promise((resolve) => {
          const tx = db.transaction(STORE, "readwrite");
          tx.objectStore(STORE).delete(item.id);
          tx.oncomplete = () => resolve();
        });
        synced += 1;
      }
    } catch {
      break;
    }
  }
  if (synced > 0 && onSynced) onSynced(synced);
  return synced;
}

export async function smartWrite(url, method, bodyObj, onBanner) {
  if (!navigator.onLine) {
    await enqueueWrite(url, method, bodyObj);
    if (onBanner) onBanner("Offline: saved locally and queued to auto-sync when back online.", "warning");
    return { queued: true, ok: true };
  }
  try {
    const resp = await fetch(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(bodyObj),
    });
    const json = await resp.json();
    return { ok: resp.ok, status: resp.status, json };
  } catch {
    await enqueueWrite(url, method, bodyObj);
    if (onBanner) onBanner("Network unreachable: queued offline for auto-sync.", "warning");
    return { queued: true, ok: true };
  }
}
