(() => {
  const $ = (id) => document.getElementById(id);
  const scheme = matchMedia("(prefers-color-scheme: light)");
  function theme() {
    const mode = localStorage.getItem("venue_theme") || "dark";
    const light = mode === "light" || (mode === "system" && scheme.matches);
    document.documentElement.dataset.theme = light ? "light" : "dark";
    document.querySelector('meta[name="theme-color"]').content = light ? "#f6f7f9" : "#0c1018";
  }
  theme();
  scheme.addEventListener("change", theme);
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
  let offset = 0;
  let masked = localStorage.getItem("venue_privacy") === "1" || sessionStorage.getItem("gps-hidden") === "1";
  let uploadController;
  let activeBatch = [];
  let single = false;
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
    $("queue").textContent = queue.length ? queue.length + (masked ? " unsent · paused until shown" : " unsent · retrying in this tab") : "";
    $("discard").hidden = !queue.length || !!mode;
  }
  function append(events) {
    queue.push(...events);
    // In-flight samples have their own allowance until the server replies.
    const excess = queue.length - activeBatch.length - 720;
    if (excess > 0) {
      queue.splice(activeBatch.length, excess);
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
      uploadController?.abort();
      activeBatch = [];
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
    $("error").textContent = "Check sign-in and the phone trips switch in Features.";
  }
  async function flush() {
    if ((localStorage.getItem("hub-signout") || "") !== signout) return signOut();
    if (sending || blocked || masked || !queue.length || !navigator.onLine) return;
    sending = true;
    const token = generation;
    try {
      while (queue.length && token === generation && !masked) {
        const batch = activeBatch = queue.slice(0, single ? 1 : 60);
        uploadController = new AbortController();
        const r = await fetch("/api/tracking", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ points: batch }),
          signal: AbortSignal.any([uploadController.signal, AbortSignal.timeout(15000)]),
        });
        if (token !== generation) return;
        if ([401, 403].includes(r.status)) return signOut();
        if (r.status === 400 && batch.length > 1) {
          single = true;
          continue;
        }
        if (r.status === 400) {
          $("error").textContent = "Skipped an invalid or expired fix. Check your phone clock.";
        } else if (!r.ok || (await r.json()).accepted !== batch.length) break;
        if (token !== generation) return;
        const sent = new Set(batch);
        queue = queue.filter(point => !sent.has(point));
        single = false;
        activeBatch = [];
        save();
      }
      if (!queue.length) void refresh();
    } catch {
      if (!masked && !blocked) $("network").textContent = "Offline";
    } finally {
      activeBatch = [];
      if (queue.length > 720) append([]);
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
    offset = 0;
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
    const page = offset;
    const selected = $("trips").value;
    const token = generation;
    try {
      const r = await fetch("/api/tracking?offset=" + page + (selected ? "&trip=" + encodeURIComponent(selected) : ""), {
        cache: "no-store",
        signal: AbortSignal.timeout(12000),
      });
      if ([401, 403].includes(r.status)) return signOut();
      if (!r.ok) throw Error();
      const data = await r.json();
      if (masked || blocked || token !== generation || page !== offset || selected !== $("trips").value) return;
      $("older").disabled = !data.more;
      $("newer").disabled = !offset;
      $("fit").disabled = !data.vehicle && !data.route.length;
      $("fit").textContent = selected || offset ? "Fit route" : "Fit both pins";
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
        ? (data.now - Date.parse(data.vehicle.location_time.replace(" ", "T") + "+05:30") > 1800000 ? "Stale · " : "Vehicle GPS · ") + data.vehicle.location_time + " IST"
        : selected || offset ? "Hidden in history" : "No vehicle fix";
      $("trips").disabled = false;
      $("trips").replaceChildren(
        new Option(offset ? "First on this page" : "Follow latest", ""),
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
      if (!masked && !blocked && (page !== offset || selected !== $("trips").value)) void refresh();
    }
  }
  function mask(on) {
    masked = on;
    sessionStorage.setItem("gps-hidden", on ? "1" : "0");
    $("older").hidden = $("newer").hidden = $("erase").hidden = on;
    $("fit").disabled = on;
    if (masked) {
      uploadController?.abort();
      generation++;
      stop();
      clearViewer();
      $("network").textContent = "Private";
    } else { void refresh(); void flush(); }
    ui();
  }
  $("older").onclick = () => { offset += 20; $("trips").value = ""; $("trips").onchange(); };
  $("newer").onclick = () => { offset = Math.max(0, offset - 20); $("trips").value = ""; $("trips").onchange(); };
  $("erase").onclick = async () => {
    if (mode || queue.length) {
      $("error").textContent = "Stop recording and sync or discard pending fixes first.";
      return;
    }
    if (!confirm("Delete all shared phone history for everyone? Other devices may still upload queued trips. Backups are unchanged.")) return;
    try {
      const response = await fetch("/api/phone-history", {method:"DELETE", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({confirm:"delete-phone-history"})});
      if (!response.ok) throw Error();
      generation++;
      clearViewer();
      offset = 0;
      void refresh();
    } catch { $("error").textContent = "Could not delete phone history."; }
  };
  $("enable").onclick = () => {
    if (confirm("Are you in the Venue? Detection follows this phone even on other journeys. Stop tracking before switching vehicles.")) enable(true);
  };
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
    if (e.key === "venue_theme") theme();
    if (e.key === "hub-signout") signOut();
    if (e.key === "venue_privacy" && e.newValue === "1") mask(true);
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
  const badge = $("network");
  new MutationObserver(() => {
    badge.dataset.state = badge.textContent.startsWith("Synced") ? "ok" : badge.textContent === "Offline" ? "error" : "paused";
  }).observe(badge, {childList:true});
  mask(masked);
  setInterval(tick, 8000);
})();
