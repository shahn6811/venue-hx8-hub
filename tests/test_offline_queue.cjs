const assert = require("node:assert/strict");

// Minimal in-memory IndexedDB stub for Node testing of offline-queue.js
const rows = [];
let nextId = 1;

function makeReq(resultFn) {
  const req = { result: undefined, error: null, onsuccess: null, onerror: null };
  queueMicrotask(() => {
    try {
      req.result = resultFn();
      if (req.onsuccess) req.onsuccess({ target: req });
    } catch (e) {
      req.error = e;
      if (req.onerror) req.onerror({ target: req });
    }
  });
  return req;
}

function makeTx() {
  const tx = { oncomplete: null, onabort: null, onerror: null, error: null };
  const store = {
    add(v) {
      const r = makeReq(() => {
        const item = { ...v, id: nextId++ };
        rows.push(item);
        return item.id;
      });
      queueMicrotask(() => tx.oncomplete && tx.oncomplete());
      return r;
    },
    put(v) {
      const r = makeReq(() => {
        const i = rows.findIndex((x) => x.id === v.id);
        if (i >= 0) rows[i] = { ...v };
        else rows.push({ ...v });
        return v.id;
      });
      queueMicrotask(() => tx.oncomplete && tx.oncomplete());
      return r;
    },
    delete(id) {
      const r = makeReq(() => {
        const i = rows.findIndex((x) => x.id === id);
        if (i >= 0) rows.splice(i, 1);
      });
      queueMicrotask(() => tx.oncomplete && tx.oncomplete());
      return r;
    },
    clear() {
      const r = makeReq(() => { rows.length = 0; });
      queueMicrotask(() => tx.oncomplete && tx.oncomplete());
      return r;
    },
    count() { return makeReq(() => rows.length); },
    getAll() { return makeReq(() => rows.map((x) => ({ ...x }))); },
  };
  tx.objectStore = () => store;
  return tx;
}

globalThis.window = {
  location: { href: "/" },
  dispatchEvent: () => true,
  indexedDB: {
    open() {
      const req = { result: null, error: null, onupgradeneeded: null, onsuccess: null, onerror: null };
      queueMicrotask(() => {
        const db = {
          objectStoreNames: { contains: () => true },
          createObjectStore() {},
          transaction() { return makeTx(); },
          close() {},
          onversionchange: null,
        };
        req.result = db;
        req.onsuccess && req.onsuccess();
      });
      return req;
    },
  },
};
globalThis.indexedDB = globalThis.window.indexedDB;
Object.defineProperty(globalThis, "navigator", { value: { onLine: true }, configurable: true });
globalThis.Event = class Event { constructor(t) { this.type = t; } };

(async () => {
  const q = await import("../static/js/offline-queue.js");

  // 1. Exponential backoff caps cleanly at 15 min
  assert.equal(q.computeRetryDelayMs(1), 15_000);
  assert.equal(q.computeRetryDelayMs(2), 30_000);
  assert.equal(q.computeRetryDelayMs(20), 15 * 60_000);

  // 2. Demo mode blocks enqueue & smartWrite
  q.setQueueDemoMode(true);
  assert.equal(await q.enqueueWrite("/api/costs", "POST", { title: "Demo" }), false);
  const demoRes = await q.smartWrite("/api/costs", "POST", { title: "Demo" });
  assert.equal(demoRes.demoBlocked, true);
  assert.equal(rows.length, 0);
  q.setQueueDemoMode(false);

  // 3. HTTP 400 / 500 are NOT queued offline; HTTP 503 IS queued offline
  globalThis.fetch = async () => ({ ok: false, status: 400, json: async () => ({ error: "bad" }) });
  const r400 = await q.smartWrite("/api/geofences", "POST", { name: "X" });
  assert.equal(r400.ok, false);
  assert.equal(r400.queued, undefined);
  assert.equal(rows.length, 0);

  globalThis.fetch = async () => ({ ok: false, status: 500, json: async () => ({ error: "boom" }) });
  const r500 = await q.smartWrite("/api/geofences", "POST", { name: "X" });
  assert.equal(r500.status, 500);
  assert.equal(rows.length, 0);

  globalThis.fetch = async () => ({ ok: false, status: 503, json: async () => ({}) });
  const r503 = await q.smartWrite("/api/costs", "POST", { title: "Wash", amount: 200 });
  assert.equal(r503.queued, true);
  assert.equal(rows.length, 1);

  // 4. flushQueue on 429 records backoff metadata and stops retrying
  globalThis.fetch = async () => ({ ok: false, status: 429 });
  const flushRes = await q.flushQueue();
  assert.equal(flushRes.retrying, 1);
  assert.equal(rows[0].attempts, 1);
  assert.equal(rows[0].lastStatus, 429);
  assert.ok(rows[0].nextRetryAt > Date.now());

  const stats = await q.getQueueStats();
  assert.deepEqual(stats, { total: 1, pending: 0, rejected: 0, retrying: 1 });

  console.log("offline-queue tests passed");
})();
