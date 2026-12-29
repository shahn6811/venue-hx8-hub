const CACHE_VERSION = "venue-hub-v3.41.0";
const DOCS_CACHE = "venue-docs-v1";
const SHELL_ASSETS = [
  "/",
  "/manifest.webmanifest",
  "/static/css/tailwind.built.css",
  "/static/vendor/chart.umd.min.js",
  "/static/vendor/leaflet.css",
  "/static/vendor/leaflet.js",
  "/static/vendor/fonts/fonts.css",
  "/static/vendor/fonts/font_1.woff2",
  "/static/vendor/fonts/font_2.woff2",
  "/static/vendor/images/layers.png",
  "/static/vendor/images/layers-2x.png",
  "/static/vendor/images/marker-icon.png",
  "/static/vendor/images/marker-icon-2x.png",
  "/static/vendor/images/marker-shadow.png",
  "/static/css/styles.css",
  "/static/css/hybrid.css",
  "/static/icons/icon.svg",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
  "/static/js/icons.js",
  "/static/js/core.js",
  "/static/js/theme.js",
  "/static/js/demo-mode.js",
  "/static/js/offline-queue.js",
  "/static/js/pwa.js",
  "/static/js/charts.js",
  "/static/js/maps.js",
  "/static/js/timeline.js",
  "/static/js/features.js",
  "/static/js/guide.js",
  "/static/js/app.js",
  "/static/js/trip-detector.js",
  "/static/js/hybrid.js",
  "/static/js/hybrid-map.js",

];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_VERSION)
      .then(async (cache) => {
        const results = await Promise.allSettled(SHELL_ASSETS.map((u) => cache.add(u)));
        const failed = SHELL_ASSETS.filter((_, i) => results[i].status === "rejected");
        if (failed.length) console.warn("[SW] Failed to precache:", failed);
      })
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k !== CACHE_VERSION && k !== DOCS_CACHE).map((k) => caches.delete(k))
      ))
      .then(() => self.clients.claim())
  );
});

// Client message channel to silently prefetch or evict Glovebox documents for offline basement/checkpoint access
self.addEventListener("message", (event) => {
  const data = event.data || {};
  if (data.type === "PREFETCH_DOCS" && Array.isArray(data.urls)) {
    event.waitUntil(
      caches.open(DOCS_CACHE).then(async (cache) => {
        const cachedUrls = [];
        for (const u of data.urls) {
          try {
            const existing = await cache.match(u);
            if (existing) {
              cachedUrls.push(u);
            } else {
              const resp = await fetch(u);
              if (resp.ok) {
                await cache.put(u, resp);
                cachedUrls.push(u);
              }
            }
          } catch {}
        }
        if (cachedUrls.length) {
          const clients = await self.clients.matchAll();
          clients.forEach((c) => c.postMessage({ type: "DOCS_CACHED", urls: cachedUrls }));
        }
      })
    );
  } else if (data.type === "EVICT_DOC" && data.url) {
    event.waitUntil(caches.open(DOCS_CACHE).then((c) => c.delete(data.url)));
  } else if (data.type === "CLEAR_ALL_CACHES") {
    event.waitUntil(caches.keys().then((keys) => Promise.all(keys.map((k) => caches.delete(k)))));
  }
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);

  // Never cache live polls, secrets, auth, trash, raw payloads, exports, backups, or uploads
  if (
    url.hostname.endsWith(".tile.openstreetmap.org") || url.hostname === "tile.openstreetmap.org" ||
    url.pathname === "/phone-gps" ||
    url.pathname === "/login" ||
    url.pathname === "/logout" ||
    (url.pathname.startsWith("/api/") && !url.pathname.startsWith("/api/documents/file/"))
  ) {
    return;
  }

  // Dedicated offline-first Glovebox document cache (survives shell updates & basement signal loss!)
  if (url.pathname.startsWith("/api/documents/file/")) {
    event.respondWith(
      caches.open(DOCS_CACHE).then((cache) =>
        cache.match(req).then((cached) => {
          const network = fetch(req).then(async (resp) => {
            if (resp.ok) {
              await cache.put(req, resp.clone());
            } else if (resp.status === 401) {
              await caches.delete(DOCS_CACHE);
            } else if (resp.status === 403 || resp.status === 404) {
              await cache.delete(req);
            }
            return resp;
          }).catch(() => cached);
          return cached || network;
        })
      )
    );
    return;
  }

  // HTML navigations, API GETs, and JS/CSS modules: network-first (prevents ES module version skew)
  if (
    req.mode === "navigate" ||
    url.pathname === "/" ||
    url.pathname.startsWith("/api/") ||
    url.pathname.startsWith("/static/js/") ||
    url.pathname.startsWith("/static/css/")
  ) {
    event.respondWith(
      fetch(req)
        .then((resp) => {
        if (resp.ok && !resp.redirected && url.origin === self.location.origin) {
            const copy = resp.clone();
            caches.open(CACHE_VERSION).then((c) => c.put(req, copy));
          }
          return resp;
        })
        .catch(() => caches.match(req))
    );
    return;
  }

  // Icons & static media: stale-while-revalidate for instant loads
  event.respondWith(
    caches.match(req).then((cached) => {
      const fetchPromise = fetch(req)
        .then((resp) => {
          if (resp.ok && url.origin === self.location.origin) {
            const copy = resp.clone();
            caches.open(CACHE_VERSION).then((c) => c.put(req, copy));
          }
          return resp;
        })
        .catch(() => cached);
      return cached || fetchPromise;
    })
  );
});
