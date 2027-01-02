import { state, esc, fmtDist, fmtEcon, fmtINR, fmtPricePerVol, fmtSpeed, fmtVol, relativeAge, parseIstMs } from "./core.js";
import { isPrivacyMode } from "./demo-mode.js";
import { icon } from "./icons.js";

const maps = {};
const layers = {};
const observers = {};
const lastViews = {};
let playbackTimer = null;
let playbackMarker = null;
let lastOverviewSig = "";
let lastFuelSig = "";

let routeVersion = 0;
export const onlineMaps = () => !isPrivacyMode() && state.data?.feature_flags?.external_location === true;
export function recenterMap(key) {
  refitMap(key);
}
function isValidCoord(lat, lon) {
  return Number.isFinite(Number(lat)) && Number.isFinite(Number(lon)) &&
    Math.abs(Number(lat)) <= 90 && Math.abs(Number(lon)) <= 180 &&
    !(Math.abs(Number(lat)) < 1e-6 && Math.abs(Number(lon)) < 1e-6);
}
function approxMeters(lat1, lon1, lat2, lon2) {
  const R = 6371000;
  const rad = Math.PI / 180;
  const dLat = (lat2 - lat1) * rad;
  const dLon = (lon2 - lon1) * rad;
  const a = Math.sin(dLat / 2) ** 2 + Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}
function attachThemedTiles(map, el) {
  if (!onlineMaps()) {
    el.classList.remove("themed-tiles");
    map.attributionControl.addAttribution("Local view · online maps off");
    return;
  }
  const cartoKey = document.querySelector('meta[name="venue-carto-key"]')?.content?.trim() || "";
  const useCarto = state.data?.feature_flags?.geo_resilience === true && Boolean(cartoKey);
  if (useCarto) {
    const isLight = document.documentElement.dataset.theme === "light";
    const variant = isLight ? "light_all" : "dark_all";
    // CartoDB native dark_all/light_all raster tiles require ?key= — never double-invert with CSS --tile-filter
    el.classList.remove("themed-tiles");
    const cartoLayer = L.tileLayer(
      `https://{s}.basemaps.cartocdn.com/rastertiles/${variant}/{z}/{x}/{y}{r}.png?key=${encodeURIComponent(cartoKey)}`,
      {
        maxZoom: 19,
        subdomains: "abcd",
        attribution: "© OpenStreetMap contributors © CARTO",
      },
    ).addTo(map);
    let cartoErrs = 0;
    let fellBack = false;
    cartoLayer.on("tileerror", () => {
      if (fellBack) return;
      cartoErrs += 1;
      if (cartoErrs >= 3) {
        fellBack = true;
        map.removeLayer(cartoLayer);
        el.classList.add("themed-tiles");
        L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
          maxZoom: 18,
          attribution: "© OpenStreetMap contributors",
        }).addTo(map);
      }
    });
  } else {
    // Free, zero-API-key OpenStreetMap tiles themed via CSS --tile-filter
    el.classList.add("themed-tiles");
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 18,
      attribution: "© OpenStreetMap contributors",
    }).addTo(map);
  }
}
export function renderHomePreviewMap(elId, lat, lon) {
  if (typeof L === "undefined") return null;
  const el = document.getElementById(elId);
  if (!el) return null;
  el.textContent = "";
  const map = L.map(elId, { attributionControl: true }).setView([lat, lon], 16);
  attachThemedTiles(map, el);
  L.circle([lat, lon], { radius: 250, color: "#4f46e5" }).addTo(map);
  L.marker([lat, lon]).addTo(map);
  return map;
}
function refitMap(key) {
  const map = maps[key];
  if (!map) return;
  const el = map.getContainer();
  if (!el || el.offsetWidth === 0 || el.offsetHeight === 0) return;
  map.invalidateSize({ animate: false });
  const v = lastViews[key];
  if (v?.bounds?.length >= 2) {
    map.fitBounds(v.bounds, v.options || { padding: [25, 25], maxZoom: 14, animate: false });
  } else if (v?.center) {
    map.setView(v.center, v.zoom ?? 13, { animate: false });
  }
}
export function clearLocationMaps() {
  routeVersion++;
  stopPlayback();
  playbackMarker = null;
  lastOverviewSig = "";
  lastFuelSig = "";
  for (const key of Object.keys(observers)) {
    observers[key].disconnect();
    delete observers[key];
  }
  document.querySelector(".trip-map-frame .no-gps-overlay")?.remove();
  for (const key of Object.keys(maps)) {
    const el = maps[key].getContainer();
    maps[key].remove();
    delete maps[key];
    delete layers[key];
    delete lastViews[key];
    el.textContent = isPrivacyMode() ? "Location hidden in privacy mode" : "";
  }
}

export function ensureMap(key, elId) {
  if (typeof L === "undefined") return null;
  const el = document.getElementById(elId);
  if (!el) return null;
  if (isPrivacyMode()) {
    el.textContent = "Location hidden in privacy mode";
    return null;
  }
  if (!maps[key]) {
    el.textContent = "";
    maps[key] = L.map(elId, { attributionControl: true }).setView([22.5, 78.9], 5);
    attachThemedTiles(maps[key], el);
    layers[key] = L.layerGroup().addTo(maps[key]);
    if (typeof ResizeObserver !== "undefined") {
      let wasHidden = el.offsetWidth === 0 || el.offsetHeight === 0;
      const ro = new ResizeObserver(() => {
        const w = el.offsetWidth;
        const h = el.offsetHeight;
        if (w === 0 || h === 0) {
          wasHidden = true;
          return;
        }
        if (wasHidden) {
          wasHidden = false;
          refitMap(key);
        } else {
          maps[key]?.invalidateSize({ animate: false });
        }
      });
      ro.observe(el);
      observers[key] = ro;
    }
  }
  return maps[key];
}

export function invalidateMap(key) {
  if (!maps[key]) return;
  requestAnimationFrame(() => refitMap(key));
  setTimeout(() => refitMap(key), 180);
}

export function stopPlayback() {
  if (playbackTimer) {
    clearInterval(playbackTimer);
    playbackTimer = null;
  }
  const btn = document.getElementById("playToggleBtn");
  if (btn) btn.textContent = "Play";
}

export function overviewSegments(points) {
  const segments = [];
  let previous;
  for (const point of points) {
    const gap = previous ? parseIstMs(point.location_time) - parseIstMs(previous.location_time) : NaN;
    if (!point.journey_id || point.journey_id !== previous?.journey_id || !(gap > 0 && gap <= 30 * 60000))
      segments.push([]);
    segments[segments.length - 1].push(point);
    previous = point;
  }
  return segments;
}

export function renderOverviewMap(points, opts = {}) {
  const key = opts.mapKey || "overview";
  const elId = opts.elId || "overviewMap";
  const metaEl = document.getElementById("miniMapMeta");
  const overlay = document.getElementById("overviewMapOverlay");
  const ovTitle = document.getElementById("overviewMapOverlayTitle");
  const ovSub = document.getElementById("overviewMapOverlaySub");
  const ovBtn = document.getElementById("overviewEnableMapsBtn");
  const validPts = (points || []).filter((p) => isValidCoord(p?.lat, p?.lon));
  const recenterBtn = key === "overview" ? document.getElementById("overviewMapRecenterBtn") : null;
  const expandBtn = key === "overview" ? document.getElementById("overviewMapExpandBtn") : null;
  const setOverviewBtns = (enabled, reason = "") => {
    if (recenterBtn) { recenterBtn.disabled = !enabled; recenterBtn.title = enabled ? "Recenter map" : reason; }
    if (expandBtn) { expandBtn.disabled = !enabled; expandBtn.title = enabled ? "Expand map" : reason; }
  };
  if (isPrivacyMode()) {
    if (key === "overview") lastOverviewSig = "";
    layers[key]?.clearLayers();
    if (key === "overview") {
      setOverviewBtns(false, "Turn off Privacy Mode to use GPS map.");
      if (metaEl) metaEl.textContent = "GPS masked";
      if (overlay) {
        overlay.classList.remove("hidden");
        if (ovTitle) ovTitle.textContent = "Location hidden";
        if (ovSub) ovSub.textContent = "Turn off Privacy Mode to view GPS history.";
        if (ovBtn) ovBtn.classList.add("hidden");
      }
    }
    return;
  }
  if (!onlineMaps()) {
    if (key === "overview") lastOverviewSig = "";
    layers[key]?.clearLayers();
    if (key === "overview") {
      setOverviewBtns(false, "Enable Online Maps in Feature Flags first.");
      if (metaEl) metaEl.textContent = validPts.length ? "Maps off" : "Awaiting GPS";
      if (overlay) {
        overlay.classList.remove("hidden");
        if (ovTitle) ovTitle.textContent = "Online maps are off";
        if (ovSub) ovSub.textContent = "Privacy default — enable in Feature Flags to load street tiles.";
        if (ovBtn) ovBtn.classList.remove("hidden");
      }
    }
    return;
  }
  if (!validPts.length) {
    if (key === "overview") lastOverviewSig = "";
    layers[key]?.clearLayers();
    if (key === "overview") {
      setOverviewBtns(false, "No GPS coordinates recorded yet.");
      if (metaEl) metaEl.textContent = "Awaiting GPS";
      if (overlay) {
        overlay.classList.remove("hidden");
        if (ovTitle) ovTitle.textContent = "No GPS points yet";
        if (ovSub) ovSub.textContent = "Map will populate after the next dated vehicle location fix.";
        if (ovBtn) ovBtn.classList.add("hidden");
      }
    }
    return;
  }
  if (key === "overview") {
    overlay?.classList.add("hidden");
    setOverviewBtns(true);
  }
  const map = ensureMap(key, elId);
  if (!map) return;
  const layer = layers[key];
  const last = validPts[validPts.length - 1];
  const sig = `${document.documentElement.dataset.theme}|${JSON.stringify(validPts.map((p) => [p.location_time, p.lat, p.lon, p.journey_id, p.point_source]))}`;
  const source = last.point_source === "phone" ? "Phone" : last.point_source === "vehicle" ? "Vehicle" : "GPS";
  const lastMs = parseIstMs(last.location_time);
  const isStale = !Number.isFinite(lastMs) || Date.now() - lastMs > 1800000;
  if (key === "overview") {
    if (metaEl) metaEl.textContent = `${source} · ${relativeAge(last.location_time)}${isStale ? " · stale" : ""}`;
    const legDot = document.querySelector(".overview-map-legend .leg-latest");
    if (legDot) {
      legDot.classList.toggle("is-stale", isStale);
      if (legDot.nextSibling) legDot.nextSibling.textContent = isStale ? "Latest fix (stale)" : "Latest fix";
    }
  }
  if (key === "overview" && sig === lastOverviewSig) return;
  if (key === "overview") lastOverviewSig = sig;
  layer.clearLayers();
  const lls = validPts.map((p) => [Number(p.lat), Number(p.lon)]);
  let prevDwell = null;
  for (const segment of overviewSegments(validPts)) {
    if (segment.length > 1) {
      L.polyline(segment.map((p) => [Number(p.lat), Number(p.lon)]), { color: "#6366f1", weight: 3.5, opacity: 0.9 }).addTo(layer);
    } else if (segment[0] !== last) {
      const p = segment[0];
      // Collapse consecutive parked dwell points within 25 m
      if (prevDwell && approxMeters(Number(prevDwell.lat), Number(prevDwell.lon), Number(p.lat), Number(p.lon)) < 25) continue;
      prevDwell = p;
      L.circleMarker([Number(p.lat), Number(p.lon)], { radius: 3.5, color: "#94a3b8", fillColor: "#6366f1", fillOpacity: 0.7 })
        .bindPopup(`Dwell · ${esc(p.location_time || "unknown")} IST`).addTo(layer);
    }
  }
  const latStr = Number(last.lat).toFixed(5);
  const lonStr = Number(last.lon).toFixed(5);
  const walkUrl = `https://www.google.com/maps/dir/?api=1&destination=${encodeURIComponent(`${latStr},${lonStr}`)}&travelmode=walking`;
  const popupHtml = `<div style="min-width:170px;font-size:12px;line-height:1.45">
    <strong>${esc(source)} GPS${isStale ? " · Stale" : ""}</strong><br/>
    <span>${esc(last.location_time || "Unknown time")} IST (${esc(relativeAge(last.location_time))})</span><br/>
    <span style="font-variant-numeric:tabular-nums;opacity:0.8">${esc(latStr)}, ${esc(lonStr)}</span>
    <div style="display:flex;gap:8px;margin-top:6px">
      <a href="${esc(walkUrl)}" target="_blank" rel="noopener noreferrer" style="color:#4f46e5;font-weight:600">Walk →</a>
      <button type="button" data-copy-coords="${esc(`${latStr}, ${lonStr}`)}" style="border:0;background:transparent;color:#4f46e5;font-weight:600;cursor:pointer;padding:0">Copy</button>
    </div>
  </div>`;
  L.circleMarker([Number(last.lat), Number(last.lon)], { radius: 6.5, color: "#fff", weight: 2, fillColor: isStale ? "#f59e0b" : "#10b981", fillOpacity: 1 })
    .bindPopup(popupHtml).addTo(layer);
  if (lls.length >= 2) {
    lastViews[key] = { bounds: lls, options: { padding: [22, 22], maxZoom: 15, animate: false } };
    map.fitBounds(lls, lastViews[key].options);
  } else {
    lastViews[key] = { center: [Number(last.lat), Number(last.lon)], zoom: 14 };
    map.setView([Number(last.lat), Number(last.lon)], 14, { animate: false });
  }
  invalidateMap(key);
}

export function renderFuelMap(refuels, opts = {}) {
  const overlay = document.getElementById("fuelMapOverlay");
  const ovTitle = document.getElementById("fuelMapOverlayTitle");
  const ovSub = document.getElementById("fuelMapOverlaySub");
  const ovBtn = document.getElementById("fuelEnableMapsBtn");
  const metaEl = document.getElementById("fuelMapMeta");
  const allFills = refuels || [];
  const gpsFills = allFills.filter((r) => isValidCoord(r.lat, r.lon));
  const recenterBtn = document.getElementById("fuelMapRecenterBtn");
  const setFuelRecenter = (enabled, reason = "") => {
    if (!recenterBtn) return;
    recenterBtn.disabled = !enabled;
    recenterBtn.title = enabled ? "Recenter fill-up map" : reason;
  };
  if (isPrivacyMode()) {
    lastFuelSig = "";
    layers.fuel?.clearLayers();
    setFuelRecenter(false, "Turn off Privacy Mode to use fill-up map.");
    if (metaEl) metaEl.textContent = "Hidden in privacy mode";
    if (overlay) {
      overlay.classList.remove("hidden");
      if (ovTitle) ovTitle.textContent = "Locations hidden";
      if (ovSub) ovSub.textContent = "Turn off Privacy Mode to view fill-up station pins.";
      if (ovBtn) ovBtn.classList.add("hidden");
    }
    return;
  }
  if (!onlineMaps()) {
    lastFuelSig = "";
    layers.fuel?.clearLayers();
    setFuelRecenter(false, "Enable Online Maps in Feature Flags first.");
    if (metaEl) metaEl.textContent = `${gpsFills.length} of ${allFills.length} fills geotagged`;
    if (overlay) {
      overlay.classList.remove("hidden");
      if (ovTitle) ovTitle.textContent = "Online maps are off";
      if (ovSub) ovSub.textContent = "Privacy default — enable in Feature Flags to load street tiles.";
      if (ovBtn) ovBtn.classList.remove("hidden");
    }
    return;
  }
  if (!gpsFills.length) {
    lastFuelSig = "";
    layers.fuel?.clearLayers();
    setFuelRecenter(false, "No geotagged fill-ups yet.");
    if (metaEl) metaEl.textContent = `0 of ${allFills.length} fills geotagged`;
    if (overlay) {
      overlay.classList.remove("hidden");
      if (ovTitle) ovTitle.textContent = "No geotagged fill-ups yet";
      if (ovSub) ovSub.textContent = "Add lat/lon inside a fill-up entry to pin petrol stations here.";
      if (ovBtn) ovBtn.classList.add("hidden");
    }
    return;
  }
  setFuelRecenter(true);
  if (metaEl) metaEl.textContent = `${gpsFills.length} of ${allFills.length} fills geotagged`;
  overlay?.classList.add("hidden");
  const map = ensureMap("fuel", "fuelLogMap");
  if (!map) return;
  const avgKml = Number(opts.avgKml || state.data?.fuelio?.stats?.weighted_avg_kml || 0);
  const sig = `${document.documentElement.dataset.theme}|${state.unit}|${avgKml.toFixed(2)}|${gpsFills.map((r) => `${r.id}:${r.lat}:${r.lon}:${r.effective_cost_inr ?? r.cost_inr}:${r.liters_actual}:${r.price_per_l}:${r.computed_kml}`).join("|")}`;
  if (sig === lastFuelSig) return;
  lastFuelSig = sig;
  const layer = layers.fuel;
  layer.clearLayers();
  const lls = [];
  gpsFills.forEach((r) => {
    const lat = Number(r.lat), lon = Number(r.lon);
    lls.push([lat, lon]);
    const costTxt = (r.effective_cost_inr ?? r.cost_inr) != null ? fmtINR(r.effective_cost_inr ?? r.cost_inr) : "—";
    const volTxt = r.liters_actual != null ? fmtVol(r.liters_actual, 2) : "—";
    const priceTxt = r.price_per_l != null ? fmtPricePerVol(r.price_per_l) : "—";
    const kml = r.computed_kml != null ? Number(r.computed_kml) : null;
    const pinColor = (kml != null && avgKml > 0)
      ? (kml >= avgKml + 0.5 ? "#10b981" : kml <= avgKml - 1.0 ? "#f59e0b" : "#4f46e5")
      : "#4f46e5";
    const kmlLine = kml != null ? ` · <strong>${esc(fmtEcon(kml))}</strong>` : "";
    const gmaps = `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(`${lat},${lon}`)}`;
    const popup = `<div style="min-width:170px;font-size:12px;line-height:1.45">
      <strong>${esc(r.station || "Fill-Up")}</strong><br/>
      <span style="opacity:.8">${esc(String(r.event_time || "").slice(0, 16))} IST · ${esc(r.fuel_type || "")}</span><br/>
      <span>${esc(costTxt)} · ${esc(volTxt)} · ${esc(priceTxt)}${kmlLine}</span>
      <div style="display:flex;gap:10px;margin-top:6px">
        <a href="${esc(gmaps)}" target="_blank" rel="noopener noreferrer" style="color:#4f46e5;font-weight:600">Maps →</a>
        <button type="button" data-map-edit-refuel="${esc(r.id)}" style="border:0;background:transparent;color:#4f46e5;font-weight:600;cursor:pointer;padding:0">Edit</button>
      </div>
    </div>`;
    L.circleMarker([lat, lon], { radius: 7.5, color: "#fff", weight: 2, fillColor: pinColor, fillOpacity: 0.95 })
      .bindPopup(popup)
      .addTo(layer);
  });
  lastViews.fuel = { bounds: lls, options: { padding: [30, 30], maxZoom: 14, animate: false } };
  map.fitBounds(lls, lastViews.fuel.options);
  invalidateMap("fuel");
}

export function focusStationOnMap(lat, lon) {
  const map = maps.stations;
  if (!map || !Number.isFinite(Number(lat)) || !Number.isFinite(Number(lon))) return;
  map.invalidateSize({ animate: false });
  map.setView([Number(lat), Number(lon)], 15, { animate: true });
}

export function renderStationsMap(visited, favs, latest, extraOsm = [], routeCoords = []) {
  const map = ensureMap("stations", "stationsMap");
  if (!map) return;
  const layer = layers.stations;
  layer.clearLayers();
  const lls = [];
  if (routeCoords.length >= 2) {
    L.polyline(routeCoords, { color: "#10b981", weight: 4, opacity: 0.85 }).addTo(layer);
    routeCoords.forEach((c) => lls.push(c));
  }
  (visited || []).forEach((s) => {
    if (s.lat != null && s.lon != null) {
      lls.push([s.lat, s.lon]);
      const pTxt = s.last_price_l != null ? ` · Last ${esc(fmtPricePerVol(s.last_price_l))}` : "";
      L.circleMarker([s.lat, s.lon], { radius: 7.5, color: "#fff", weight: 1.5, fillColor: "#6366f1", fillOpacity: 0.95 })
        .bindPopup(isPrivacyMode() ? "<strong>Visited Station (masked)</strong>" : `<strong>${esc(s.name)}</strong><br/>Visits: ${s.visits}${pTxt}`).addTo(layer);
    }
  });
  (favs || []).forEach((s) => {
    if (s.lat != null && s.lon != null) {
      lls.push([s.lat, s.lon]);
      const meta = [s.brand ? esc(s.brand) : "", s.last_price_l != null ? esc(fmtPricePerVol(s.last_price_l)) : ""].filter(Boolean).join(" · ");
      L.circleMarker([s.lat, s.lon], { radius: 7.5, color: "#fff", weight: 1.5, fillColor: "#f59e0b", fillOpacity: 0.95 })
        .bindPopup(isPrivacyMode() ? "<strong>Favorite Station (masked)</strong>" : `<strong>${esc(s.name)}</strong>${meta ? `<br/>${meta}` : ""}`).addTo(layer);
    }
  });
  extraOsm.forEach((s) => {
    if (s.lat == null || s.lon == null) return;
    lls.push([s.lat, s.lon]);
    const distRaw = s.distance_from_route_km ?? s.distance_km;
    const osmMeta = [s.brand ? esc(s.brand) : "", distRaw != null ? esc(fmtDist(distRaw, 2)) : ""].filter(Boolean).join(" · ");
    L.circleMarker([s.lat, s.lon], { radius: 6.5, color: "#fff", weight: 1.5, fillColor: "#64748b", fillOpacity: 0.92 })
      .bindPopup(`<strong>${esc(s.name)}</strong>${osmMeta ? `<br/>${osmMeta}` : ""}`).addTo(layer);
  });
  if (latest?.lat != null && latest?.lon != null) {
    const c = [latest.lat, latest.lon];
    lls.push(c);
    L.circleMarker(c, { radius: 6, color: "#fff", weight: 2, fillColor: "#10b981", fillOpacity: 1 })
      .bindPopup(isPrivacyMode() ? "Vehicle Location (masked)" : `Vehicle GPS · ${esc(relativeAge(latest.location_time || latest.vehicle_time))}`).addTo(layer);
  }
  document.getElementById("stMapEmpty")?.classList.toggle("hidden", lls.length > 0);
  if (lls.length >= 2) {
    lastViews.stations = { bounds: lls, options: { padding: [25, 25], maxZoom: 14, animate: false } };
    map.fitBounds(lls, lastViews.stations.options);
  } else if (lls.length === 1) {
    lastViews.stations = { center: lls[0], zoom: 13 };
    map.setView(lls[0], 13, { animate: false });
  } else {
    delete lastViews.stations;
  }
  invalidateMap("stations");
}

export async function renderJourneyPlaybackMap(id, source, pts, onRouteReady, recorded = true) {
  stopPlayback();
  const version = ++routeVersion;
  const map = ensureMap("journey", "journeyMap");
  const removeNoGps = () => {
    document.querySelector(".trip-map-frame .no-gps-overlay")?.remove();
    document.querySelector("#journeyMap .no-gps-overlay")?.remove();
  };
  if (!map) {
    removeNoGps();
    return [];
  }
  const layer = layers.journey;
  layer.clearLayers();
  playbackMarker = null;
  if (!pts || !pts.length) {
    delete lastViews.journey;
    if (onRouteReady) onRouteReady([], false, []);
    const mapEl = document.getElementById("journeyMap");
    const host = mapEl?.closest(".trip-map-frame") || mapEl;
    if (host) {
      let notice = host.querySelector(".no-gps-overlay");
      if (!notice) {
        notice = document.createElement("div");
        notice.className = "no-gps-overlay";
        host.appendChild(notice);
      }
      const noGpsDesc = source === "bluelink"
        ? "Hyundai India CCU pushed odometer telemetry without GPS for this drive gap. No route coordinates were recorded."
        : "No start/end coordinates were entered for this manual or imported trip.";
      notice.innerHTML =
        `<div class="no-gps-ico">${icon("pin", 22)}</div>` +
        '<div class="no-gps-title">No GPS Breadcrumbs Recorded</div>' +
        `<div class="no-gps-desc">${esc(noGpsDesc)}</div>`;
    }
    setTimeout(() => map.invalidateSize(), 120);
    return [];
  }
  removeNoGps();

  const fixes = pts.map(p => [p.lat, p.lon]);
  let routePoints = fixes;
  let estimated = false, fallback = false;
  if (routePoints.length >= 2) {
    L.circleMarker(routePoints[0], { radius: 6, color: "#fff", fillColor: "#10b981", fillOpacity: 1 }).bindPopup("Start").addTo(layer);
    L.circleMarker(routePoints[routePoints.length - 1], { radius: 6, color: "#fff", fillColor: "#ef4444", fillOpacity: 1 }).bindPopup("End").addTo(layer);
    if (onlineMaps() && routePoints.length <= 10 && (recorded || source !== "bluelink")) {
      try {
        const rr = await fetch(`/api/journeys/${id}/route?source=${encodeURIComponent(source)}`);
        if (rr.ok) {
          const rj = await rr.json();
          fallback = Boolean(rj.error);
          if (rj.points && rj.points.length >= 2) {
            routePoints = rj.points;
            estimated = Boolean(rj.estimated);
          }
        } else fallback = true;
      } catch { fallback = true; }
    }
    if (version !== routeVersion || isPrivacyMode() || state.selectedTrip?.id !== id || state.selectedTrip?.source !== source) return [];
    const speedBucketColor = (kmh) => {
      if (kmh < 15) return "#f59e0b";
      if (kmh < 45) return "#6366f1";
      return "#10b981";
    };
    const hasSpeedData = recorded && !estimated && pts.length >= 2 && pts.some((p) => Number.isFinite(Number(p.gps_speed_kmh)));
    if (hasSpeedData) {
      // Group contiguous equal-color segments into minimal Leaflet polylines for 60fps rendering.
      let segColor = null;
      let segCoords = [];
      for (let i = 0; i < pts.length - 1; i++) {
        const a = pts[i], b = pts[i + 1];
        let spd = Number.isFinite(Number(b.gps_speed_kmh)) ? Number(b.gps_speed_kmh) : NaN;
        if (!Number.isFinite(spd)) {
          const dtS = (_parseLocalMs(b.location_time) - _parseLocalMs(a.location_time)) / 1000;
          spd = dtS > 0 ? Math.min(180, (approxMeters(a.lat, a.lon, b.lat, b.lon) / 1000) / (dtS / 3600)) : 25;
        }
        const col = speedBucketColor(spd);
        if (col !== segColor) {
          if (segCoords.length >= 2) {
            L.polyline(segCoords, { color: segColor, weight: 4.2, opacity: 0.94 }).bindPopup("Recorded GPS (speed-colored)").addTo(layer);
          }
          segColor = col;
          segCoords = [[a.lat, a.lon], [b.lat, b.lon]];
        } else {
          segCoords.push([b.lat, b.lon]);
        }
      }
      if (segCoords.length >= 2) {
        L.polyline(segCoords, { color: segColor, weight: 4.2, opacity: 0.94 }).bindPopup("Recorded GPS (speed-colored)").addTo(layer);
      }
      // Drop subtle dwell markers wherever vehicle stayed within 40m (or <2 km/h) for >= 2 min (max 12 pins).
      let stopStartIdx = -1;
      let stopPins = 0;
      for (let i = 0; i < pts.length && stopPins < 12; i++) {
        const rawSpd = pts[i].gps_speed_kmh;
        const isStopped = rawSpd !== null && rawSpd !== undefined && rawSpd !== "" && Number.isFinite(Number(rawSpd)) && Number(rawSpd) < 2;
        if (isStopped && stopStartIdx === -1) {
          stopStartIdx = i;
        } else if ((!isStopped || i === pts.length - 1) && stopStartIdx !== -1) {
          const endIdx = isStopped ? i : i - 1;
          const anchor = pts[stopStartIdx];
          const moved = approxMeters(anchor.lat, anchor.lon, pts[endIdx].lat, pts[endIdx].lon);
          const dwellS = (_parseLocalMs(pts[endIdx].location_time) - _parseLocalMs(anchor.location_time)) / 1000;
          if (dwellS >= 120 && moved <= 45) {
            stopPins += 1;
            const mins = Math.max(2, Math.round(dwellS / 60));
            L.circleMarker([anchor.lat, anchor.lon], {
              radius: 5, color: "#fff", weight: 1.5, fillColor: "#f59e0b", fillOpacity: 0.95,
            }).bindPopup(`Stopped · ${mins} min`).addTo(layer);
          }
          stopStartIdx = -1;
        }
      }
    } else {
      L.polyline(routePoints, { color: estimated ? "#64748b" : "#6366f1", weight: 4, opacity: 0.92,
        dashArray: recorded && !estimated ? null : "6 8" })
        .bindPopup(estimated ? "Estimated road route" : recorded ? "Recorded GPS" : "Endpoints only").addTo(layer);
    }
    const fitOpts = { padding: [22, 22], maxZoom: 15, animate: false };
    lastViews.journey = { bounds: routePoints, options: fitOpts };
    map.fitBounds(routePoints, fitOpts);
  } else {
    L.circleMarker(routePoints[0], { radius: 7, color: "#fff", fillColor: "#6366f1", fillOpacity: 1 }).addTo(layer);
    lastViews.journey = { center: routePoints[0], zoom: 13 };
    map.setView(routePoints[0], 13);
  }

  // A road estimate may be drawn underneath the track. Only fixes drive the clock.
  if (recorded && routePoints.length >= 2) {
    routePoints = fixes;
    playbackMarker = L.circleMarker(routePoints[0], { radius: 7, color: "#fff", weight: 2, fillColor: "#f59e0b", fillOpacity: 1 }).addTo(layer);
  }
  setTimeout(() => map.invalidateSize(), 120);
  if (onRouteReady) onRouteReady(routePoints, estimated, recorded ? pts : [], fallback);
  return routePoints;
}

export function setPlaybackIndex(routePoints, idx) {
  if (!playbackMarker || !routePoints || !routePoints.length) return;
  const i = Math.max(0, Math.min(routePoints.length - 1, idx));
  playbackMarker.setLatLng(routePoints[i]);
}

function _parseLocalMs(raw) {
  if (!raw) return NaN;
  const norm = String(raw).trim().replace(" ", "T");
  return Date.parse(/(?:Z|[+-]\d\d:\d\d)$/i.test(norm) ? norm : `${norm}+05:30`);
}

export function formatPlaybackLabel(routePoints, idx, snaps, metaPts = null) {
  if (!routePoints || !routePoints.length) return "—";
  const i = Math.max(0, Math.min(routePoints.length - 1, idx));
  const ptMeta = metaPts && metaPts.length === routePoints.length ? metaPts[i] : null;
  if (ptMeta?.location_time) {
    const stamp = _parseLocalMs(ptMeta.location_time);
    const previous = _parseLocalMs(metaPts?.[i - 1]?.location_time);
    const gap = Number.isFinite(stamp) && Number.isFinite(previous) && stamp - previous > 120000 ? "Gap | " : "";
    let nearest, tolerance = 60001;
    for (const snap of snaps || []) {
      const delta = Math.abs(_parseLocalMs(snap.vehicle_time) - stamp);
      if (delta < tolerance) { nearest = snap; tolerance = delta; }
    }
    const speed = ptMeta.gps_speed_kmh ?? nearest?.wheel_speed_kmh;
    return `${gap}${String(ptMeta.location_time).slice(11, 19)} | ${speed == null ? "Speed unknown" : fmtSpeed(speed)} | ${i + 1}/${routePoints.length}`;
  }
  return `Point ${i + 1} / ${routePoints.length}`;
}

export function togglePlayback(routePoints, sliderEl, labelEl, btnEl, snaps, metaPts = null, speedMul = 1, onStep = null) {
  if (playbackTimer) {
    stopPlayback();
    return;
  }
  if (!routePoints || routePoints.length < 2) return;
  const mul = Math.max(0.5, Number(speedMul) || 1);
  btnEl.textContent = "Pause";
  let idx = Number(sliderEl.value) || 0;
  if (idx >= routePoints.length - 1) idx = 0;
  const hasTimes = Array.isArray(metaPts) && metaPts.length === routePoints.length;
  const times = hasTimes ? metaPts.map((p) => _parseLocalMs(p.location_time)) : [];
  const start = hasTimes ? times[idx] : NaN;
  const span = hasTimes ? times[times.length - 1] - start : NaN;
  if (Number.isFinite(start) && Number.isFinite(span) && span > 0) {
    const clock = performance.now();
    const duration = Math.max(2000, Math.min(60000, span / 60) / mul);
    playbackTimer = setInterval(() => {
      const elapsed = Math.min(1, (performance.now() - clock) / duration);
      while (idx + 1 < times.length && times[idx + 1] <= start + elapsed * span) idx += 1;
      sliderEl.value = idx;
      setPlaybackIndex(routePoints, idx);
      labelEl.textContent = formatPlaybackLabel(routePoints, idx, snaps, metaPts);
      if (typeof onStep === "function") onStep(idx);
      if (elapsed === 1) stopPlayback();
    }, 100);
    return;
  }
  const stepMs = Math.max(20, Math.round(80 / mul));
  playbackTimer = setInterval(() => {
    idx += 1;
    if (idx >= routePoints.length) {
      stopPlayback();
      return;
    }
    sliderEl.value = idx;
    setPlaybackIndex(routePoints, idx);
    labelEl.textContent = formatPlaybackLabel(routePoints, idx, snaps, metaPts);
    if (typeof onStep === "function") onStep(idx);
  }, stepMs);
}
