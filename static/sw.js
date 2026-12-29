// Only an inert, locked landing page and its dependencies work offline.
// Owner HTML, document URLs and API traffic always require the server.
const CACHE_VERSION = "venue-hub-v5-__BUILD__";
const OFFLINE = "/static/offline.html";
const ESSENTIAL = [OFFLINE, "/static/js/offline-page.js", "/static/js/offline-pack.js",
  "/static/js/offline-queue.js", "/static/js/session-lock.js", "/static/icons/icon-192.png"];

self.addEventListener("install", event => {
  event.waitUntil(caches.open(CACHE_VERSION).then(cache =>
    cache.addAll(ESSENTIAL.map(url => new Request(url, {cache:"reload", redirect:"error"})))));
});
self.addEventListener("message", event => {
  if (event.data?.type === "ACTIVATE_UPDATE") event.waitUntil(self.skipWaiting());
});
self.addEventListener("activate", event => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if ((key.startsWith("venue-hub-v") && key !== CACHE_VERSION) || key === "venue-docs-v1")
        await caches.delete(key);
    }
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", event => {
  const req = event.request;
  const url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin) return;
  if (url.pathname.startsWith("/api/documents/file/")) {
    event.respondWith((async () => {
      const response = await fetch(req, {cache:"no-store"});
      if ([401,403,404].includes(response.status) || response.redirected) {
        await caches.delete("venue-sealed-v1");
        for (const client of await self.clients.matchAll()) client.postMessage({type:"PACK_REVOKED"});
      }
      return response;
    })());
    return;
  }
  if (url.pathname.startsWith("/api/")) return;
  const navigation = req.mode === "navigate" && ["/","/login","/phone-gps",OFFLINE].includes(url.pathname);
  if (!navigation && !ESSENTIAL.includes(url.pathname)) return;
  event.respondWith((async () => {
    try {
      const response = await fetch(req);
      if (!navigation || response.status < 500) return response;
    } catch {}
    const shell = await caches.open(CACHE_VERSION);
    return await shell.match(navigation ? OFFLINE : url.pathname) ||
      new Response("Reconnect to open Venue Hub.", {status:503});
  })());
});
