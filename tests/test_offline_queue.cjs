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
    getAll() {
      const req = makeReq(() => structuredClone(rows));
      queueMicrotask(() => queueMicrotask(() => tx.oncomplete?.()));
      return req;
    },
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

  globalThis.localStorage = {getItem: () => null};
  q.setQueueContext("fixture");
  const response = (status, key, body = {}) => new Response(JSON.stringify(body), {
    status, headers: {"Content-Type":"application/json", "X-Venue-Receipt":key}
  });
  let sent = [];
  globalThis.fetch = async (_, options) => {
    sent.push(options.headers["Idempotency-Key"]);
    return response(500, sent.at(-1));
  };
  const body = {vehicle_id:1, title:"Wash", amount:200};
  const failed = await q.smartWrite("/api/costs","POST",body);
  assert.equal(failed.queued, true);
  assert.equal(rows[0].attempts, 1);
  assert.equal(rows[0].lastStatus, 500);
  await q.smartWrite("/api/costs","POST",body);
  assert.equal(rows.length, 1);
  assert.equal(sent.length, 1);
  rows[0].nextRetryAt = 0;
  globalThis.fetch = async () => new Response("<html>Login</html>",{status:200});
  assert.equal((await q.flushQueue()).retrying, 1);
  rows[0].nextRetryAt = 0;
  globalThis.fetch = async (_, options) => {
    sent.push(options.headers["Idempotency-Key"]);
    return response(201, sent.at(-1),{cost:{id:7}});
  };
  assert.equal((await q.flushQueue()).synced, 1);
  assert.equal(sent[0],sent[1]);
  assert.equal(rows.length, 0);

  for (const amount of [10,20]) await q.enqueueWrite("/api/costs/1","PATCH",{amount});
  const order = [];
  globalThis.fetch = async (_, options) => {
    order.push(JSON.parse(options.body).amount);
    return response(order.length === 1 ? 503 : 200,options.headers["Idempotency-Key"],{cost:{id:1}});
  };
  await q.flushQueue();
  await q.flushQueue();
  assert.deepEqual(order,[10]);
  rows[0].nextRetryAt = 0;
  await q.flushQueue();
  assert.deepEqual(order,[10,10,20]);
  await q.enqueueWrite("/api/costs","POST",body);
  q.setQueueContext("different");
  assert.equal((await q.flushQueue()).synced,0);
  assert.equal((await q.getQueueStats()).rejected,1);
  q.setQueueContext("fixture");
  globalThis.fetch = async () => response(429,"");
  assert.equal((await q.flushQueue()).retrying,1);
  assert.equal(rows[0].lastStatus,429);
  await q.clearQueue();
  // Missing record, expired authentication, stale edit and storage failure.
  await q.enqueueWrite("/api/costs","POST",body);
  globalThis.fetch = async (_, opts) => response(200,opts.headers["Idempotency-Key"],{});
  assert.equal((await q.flushQueue()).retrying,1);
  rows[0].nextRetryAt = 0;
  globalThis.fetch = async () => response(401,"");
  assert.equal((await q.flushQueue()).authExpired,true);
  assert.equal(rows.length,1);
  rows[0].nextRetryAt = 0;
  globalThis.fetch = async () => response(409,"",{error:"Changed"});
  assert.equal((await q.flushQueue()).rejected,1);
  assert.equal((await q.getQueueStats()).pending,0);
  await q.clearQueue();

  const slots = new Map();
  globalThis.sessionStorage = {
    getItem:k=>slots.get(k), setItem:(k,v)=>slots.set(k,v), removeItem:k=>slots.delete(k)
  };
  const ids = [];
  globalThis.fetch = async (_, opts) => {
    ids.push(opts.headers["Idempotency-Key"]);
    return response(ids.length === 1 ? 500 : 201,ids.at(-1),{document:{id:9}});
  };
  const form = new FormData();
  form.append("file",new Blob(["synthetic"]),"example.pdf");
  await assert.rejects(q.uploadOnce("/api/documents","POST",form));
  assert.equal((await q.uploadOnce("/api/documents","POST",form)).ok,true);
  assert.equal(ids[0],ids[1]);
  assert.equal(slots.size,0);

  globalThis.indexedDB = undefined;
  assert.equal((await q.smartWrite("/api/costs","POST",body)).ok,false);
  console.log("Offline queue tests passed");
})();
