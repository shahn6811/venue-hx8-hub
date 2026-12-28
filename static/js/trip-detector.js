/* Shared with Venue HX8 mobile. Times are Unix milliseconds and speeds are km/h. */
(function () {
  const idleMs = 180000;
  function metres(a, b) {
    const rad = Math.PI / 180;
    const x =
      Math.sin(((a.lat - b.lat) * rad) / 2) ** 2 +
      Math.cos(a.lat * rad) * Math.cos(b.lat * rad) * Math.sin(((a.lon - b.lon) * rad) / 2) ** 2;
    return 12742000 * Math.asin(Math.sqrt(Math.min(1, x)));
  }
  function reset(manual = false) {
    return { manual, last: null, start: null, trip: '', lastSent: null, moving: 0 };
  }
  function finish(state) {
    const events = state.lastSent ? [{ ...state.lastSent, end: true }] : [];
    Object.assign(state, reset());
    return events;
  }
  function expire(state, now) {
    if (state.trip && now - state.moving >= idleMs) return finish(state);
    return [];
  }
  function feed(state, input, id) {
    const { t, lat, lon, a, s } = input;
    if (
      ![t, lat, lon, a].every(Number.isFinite) ||
      !Number.isSafeInteger(t) ||
      a < 0 ||
      a > 50 ||
      Math.abs(lat) > 90 ||
      Math.abs(lon) > 180 ||
      (!lat && !lon) ||
      (s != null && (!Number.isFinite(s) || s < 0 || s > 250))
    )
      return [];
    const events = expire(state, t);
    const old = state.last;
    const gap = old ? t - old.t : Infinity;
    if (gap < 5000) return events;
    const distance = old ? metres(old, input) : 0;
    const speed = (distance * 3600) / gap;
    if (speed > 250) return events;
    const point = { t, lat, lon, a, s: s == null ? speed : s };
    state.last = point;
    if (gap > 60000) state.start = null;
    if (!state.trip && !state.manual) {
      // Require sustained driving speed AND real displacement. A single GPS spike,
      // walking, and stationary fixes should not start or upload a route.
      if (!old || gap > 60000 || point.s < 12 || speed < 8) {
        state.start = null;
        return events;
      }
      if (!state.start) {
        state.start = old;
        return events;
      }
      if (t - state.start.t < 10000 || metres(state.start, point) < Math.max(45, a + state.start.a))
        return events;
    }
    if (!state.trip) {
      state.trip = id();
      state.moving = t;
      if (state.start) {
        events.push({ ...state.start, trip: state.trip }, { ...old, trip: state.trip });
        state.start = null;
      }
    } else {
      const moved = metres(state.lastSent, point);
      if (point.s < 5 || moved < Math.max(8, (point.a + state.lastSent.a) / 2)) return events;
      state.moving = t;
    }
    state.lastSent = { ...point, trip: state.trip };
    events.push(state.lastSent);
    return events;
  }
  const detector = { reset, feed, finish, expire };
  if (typeof module !== 'undefined' && module.exports) module.exports = detector;
  else globalThis.TripDetector = detector;
})();
