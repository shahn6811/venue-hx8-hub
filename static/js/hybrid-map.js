// Both viewers use the same map. Coordinates and credentials stay out of page URLs.
(function () {
  let map, layer, key, observer, frame;
  function render(data) {
    const el = document.getElementById("trackMap");
    if (!data || (!data.route.length && !data.vehicle)) {
      observer?.disconnect();
      frame = window.fitHybridRoute = undefined;
      if (map) map.remove();
      map = layer = key = null;
      el.textContent = data ? "Waiting for a recorded location" : "Map hidden";
      return;
    }
    if (map && map.onlineTiles !== !!data.external_location) {
      render(null);
    }
    if (!map) {
      el.textContent = "";
      map = L.map(el, { attributionControl: true, scrollWheelZoom: false });
      map.onlineTiles = !!data.external_location;
      if (!map.onlineTiles) map.attributionControl.addAttribution("Local view · online maps off");
      if (map.onlineTiles) L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
        attribution: "© OpenStreetMap contributors",
        maxZoom: 18,
      }).addTo(map);
      layer = L.layerGroup().addTo(map);
      if (typeof ResizeObserver !== "undefined") {
        observer = new ResizeObserver(() => {
          if (!map) return;
          map.invalidateSize({ animate: false });
          frame?.();
        });
        observer.observe(el);
      }
    }
    const next = JSON.stringify([
      data.current?.trip,
      data.current?.last,
      data.current?.state,
      data.current?.fixes,
      data.vehicle,
    ]);
    if (next === key) return;
    key = next;
    layer.clearLayers();
    const route = data.route.map((p) => [p.lat, p.lon]);
    const bounds = [...route];
    function mark(pos, color, label, direction) {
      L.circleMarker(pos, { radius: 8, weight: 3, color: "#fff", fillColor: color, fillOpacity: 1 })
        .bindTooltip(label, { permanent: true, direction, offset: [0, direction === "top" ? -9 : 9] })
        .addTo(layer);
    }
    if (data.vehicle) {
      const pos = [data.vehicle.lat, data.vehicle.lon];
      bounds.push(pos);
      mark(pos, "#524cdc", "Vehicle · last fix", "bottom");
    }
    if (route.length) {
      L.polyline(route, { color: "#007968", weight: 4 }).addTo(layer);
      mark(
        route[route.length - 1],
        "#008570",
        "Phone · " +
          (data.current.state === "live" ? "live" : data.current.state === "ended" ? "end" : "last fix"),
        "top",
      );
    }
    map.invalidateSize();
    const follow = data.current?.state === "live" && route.length;
    frame = () =>
      map.fitBounds(follow ? route.slice(-8) : bounds, { padding: [62, 65], maxZoom: 16, animate: false });
    frame();
    window.fitHybridRoute = () => map?.fitBounds(bounds, { padding: [62, 65], maxZoom: 16 });
  }
  window.renderHybrid = render;
})();
