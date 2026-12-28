(() => {
  const $ = (id) => document.getElementById(id);
  const detector = window.TripDetector;
  const state = detector.reset();
  const key = "phone-trip-outbox-v1";
  let watch = null,
    lock,
    mode = "",
    sending = false,
    reading = false;
  let queue = [],
    blocked = false,
    generation = 0;
  const signout = localStorage.getItem("hub-signout") || "";
  let masked = localStorage.getItem("venue_privacy") === "1";
  const stamp = (t) =>
    new Date(t).toLocaleString("en-IN", {
      day: "numeric",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      timeZone: "Asia/Kolkata",
    }) + " IST";
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) || "[]");
    if (saved?.account === signout && Array.isArray(saved.points))
      queue = saved.points.filter((p) => p.t > Date.now() - 86400000);
  } catch {}
  function save() {
    try {
      sessionStorage.setItem(key, JSON.stringify({ account: signout, points: queue }));
    } catch {
      $("error").textContent = "Storage unavailable. Keep this tab open to retry.";
    }
    $("queue").textContent = queue.length ? queue.length + " unsent · retrying in this tab" : "";
    $("discard").hidden = !queue.length || !!mode;
  }
  function append(events) {
    queue.push(...events);
    if (queue.length > 720) {
      queue = queue.slice(-720);
      $("error").textContent = "Offline buffer full. Only the latest 720 fixes are retained.";
    }
    save();
  }
  function ui() {
    $("enable").hidden = $("manual").hidden = !!mode;
    $("enable").disabled = $("manual").disabled = masked || blocked;
    $("stop").hidden = !mode;
    $("finish").hidden = !state.trip || mode !== "auto";
    $("mask").textContent = masked ? "Show map" : "Hide map";
    $("mode").textContent = state.trip
      ? "Recording phone trip"
      : mode === "auto"
        ? "Watching for a drive"
        : mode
          ? "Waiting for GPS"
          : "Tracking off";
    $("hint").textContent = masked
      ? "Location is hidden. This browser is not recording."
      : mode
        ? document.hidden
          ? "Paused until this page is visible."
          : state.trip
            ? "Only the phone marker moves with you."
            : mode === "auto"
              ? "Waiting for sustained driving speed."
              : "Waiting for a precise position."
        : "Detect drives automatically or start recording now.";
    save();
  }
  function clearViewer() {
    window.renderHybrid(null);
    $("vehicle").textContent = $("phone").textContent = "Hidden";
    $("trips").replaceChildren(new Option("Follow latest", ""));
    $("trips").disabled = true;
  }
  function stop(discard = false) {
    if (watch != null) navigator.geolocation.clearWatch(watch);
    watch = null;
    lock?.release().catch(() => {});
    lock = null;
    mode = "";
    const last = detector.finish(state);
    if (discard) {
      generation++;
      queue = [];
    } else append(last);
    ui();
    if (!discard) void flush();
  }
  function signOut() {
    blocked = true;
    stop(true);
    clearViewer();
    $("network").textContent = "Signed out";
    $("error").textContent = "Sign in and reopen Hybrid GPS.";
  }
  async function flush() {
    if ((localStorage.getItem("hub-signout") || "") !== signout) return signOut();
    if (sending || blocked || masked || !queue.length || !navigator.onLine) return;
    sending = true;
    const token = generation;
    try {
      while (queue.length && token === generation && !masked) {
        const batch = queue.slice(0, 60);
        const r = await fetch("/api/tracking", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ points: batch }),
          signal: AbortSignal.timeout(15000),
        });
        if (token !== generation) return;
        if ([401, 403].includes(r.status)) return signOut();
        if (!r.ok || (await r.json()).accepted !== batch.length) {
          if (r.status === 400)
            $("error").textContent = "Invalid batch. Check your clock or discard unsent fixes.";
          break;
        }
        queue.splice(0, batch.length);
        save();
      }
      if (!queue.length) void refresh();
    } catch {
      $("network").textContent = "Offline";
    } finally {
      sending = false;
    }
  }
  async function keepScreenOn() {
    if (mode && !document.hidden && navigator.wakeLock) {
      try {
        const screen = await navigator.wakeLock.request("screen");
        if (!mode) await screen.release();
        else lock = screen;
      } catch {}
    }
  }
  function enable(auto) {
    if (mode || masked || blocked) return;
    $("trips").value = "";
    void refresh();
    if (!navigator.geolocation || !window.isSecureContext) {
      $("error").textContent = "Use HTTPS and allow location on this device.";
      return;
    }
    mode = auto ? "auto" : "manual";
    Object.assign(state, detector.reset(!auto));
    $("error").textContent = "";
    ui();
    watch = navigator.geolocation.watchPosition(
      (pos) => {
        if (!mode || document.hidden) return;
        const c = pos.coords;
        if (c.accuracy > 50 || Math.abs(pos.timestamp - Date.now()) > 30000) {
          $("error").textContent = "Waiting for a recent fix within 50 m.";
          return;
        }
        $("error").textContent = "";
        const events = detector.feed(
          state,
          {
            t: Math.round(pos.timestamp),
            lat: c.latitude,
            lon: c.longitude,
            a: c.accuracy,
            s: c.speed == null || c.speed < 0 ? null : c.speed * 3.6,
          },
          () => crypto.randomUUID(),
        );
        append(events);
        if (mode === "manual" && !state.trip && !state.manual) return stop();
        ui();
        void flush();
      },
      (err) => {
        if (err.code === 1) stop();
        $("error").textContent =
          err.code === 1
            ? "Allow precise location in your browser settings."
            : "Waiting for GPS reception.";
      },
      { enableHighAccuracy: true, maximumAge: 0, timeout: 30000 },
    );
    void keepScreenOn();
  }
  async function refresh() {
    if (masked || blocked || document.hidden || reading) return;
    reading = true;
    const selected = $("trips").value;
    const token = generation;
    try {
      const r = await fetch("/api/tracking" + (selected ? "?trip=" + encodeURIComponent(selected) : ""), {
        cache: "no-store",
        signal: AbortSignal.timeout(12000),
      });
      if ([401, 403].includes(r.status)) return signOut();
      if (!r.ok) throw Error();
      const data = await r.json();
      if (masked || blocked || token !== generation || selected !== $("trips").value) return;
      const trip = data.current;
      const pin = data.route.at(-1);
      $("network").textContent = "Synced · " + new Date().toLocaleTimeString();
      $("phone").textContent =
        trip && pin
          ? (trip.state === "live" ? "Live" : trip.state === "stale" ? "Signal lost" : "Ended") +
            " · " +
            stamp(pin.t) +
            " · ±" +
            Math.ceil(pin.accuracy) +
            " m"
          : "No phone trip";
      $("vehicle").textContent = data.vehicle
        ? "Last fix · " + data.vehicle.location_time + " IST"
        : "No vehicle fix";
      $("trips").disabled = false;
      $("trips").replaceChildren(
        new Option("Follow latest", ""),
        ...data.trips.map(
          (t) => new Option(stamp(t.start) + " · " + t.state + " · " + t.fixes + " fixes", t.trip),
        ),
      );
      $("trips").value = trip ? selected : "";
      window.renderHybrid(data);
    } catch {
      if (!masked && !blocked) {
        $("network").textContent = "Offline";
        $("phone").textContent = "Offline · last view only";
        window.renderHybrid(null);
      }
    } finally {
      reading = false;
      if (!masked && !blocked && selected !== $("trips").value) void refresh();
    }
  }
  function mask(on) {
    masked = on;
    if (masked) {
      stop();
      clearViewer();
      $("network").textContent = "Private";
    } else void refresh();
    ui();
  }
  $("enable").onclick = () => enable(true);
  $("manual").onclick = () => enable(false);
  $("stop").onclick = () => stop();
  $("finish").onclick = () => {
    append(detector.finish(state));
    ui();
    void flush();
  };
  $("discard").onclick = () => {
    if (confirm("Discard all unsent phone fixes?")) stop(true);
  };
  $("trips").onchange = () => {
    window.renderHybrid(null);
    $("phone").textContent = "Loading trip…";
    void refresh();
  };
  $("fit").onclick = () => window.fitHybridRoute?.();
  $("mask").onclick = () => {
    if (!masked && mode && !confirm("Hiding the map stops browser recording. Continue?")) return;
    if (masked && localStorage.getItem("venue_privacy") === "1") {
      $("error").textContent = "Turn off privacy mode on the dashboard first.";
      return;
    }
    mask(!masked);
  };
  window.addEventListener("storage", (e) => {
    if (e.key === "hub-signout") signOut();
    if (e.key === "venue_privacy") mask(e.newValue === "1");
  });
  window.addEventListener("online", () => {
    void flush();
    void refresh();
  });
  window.addEventListener("pagehide", () => {
    stop();
    clearViewer();
  });
  window.addEventListener("pageshow", (e) => {
    if (e.persisted) tick();
  });
  function tick() {
    if (state.trip) {
      const end = detector.expire(state, Date.now());
      if (end.length) {
        append(end);
        if (mode === "manual") stop();
        else ui();
      }
    }
    void flush();
    void refresh();
  }
  document.addEventListener("visibilitychange", () => {
    ui();
    if (!document.hidden) {
      tick();
      void keepScreenOn();
    }
  });
  mask(masked);
  setInterval(tick, 8000);
})();
