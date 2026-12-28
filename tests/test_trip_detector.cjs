const assert = require("node:assert/strict");
const { reset, feed, finish, expire } = require("../static/js/trip-detector");
let trip = 0;
const state = reset();
function gps(t, lon, s = null, a = 5) {
  return feed(state, { t: t * 1000, lat: 20, lon, a, s }, () => "test_record_" + ++trip);
}
assert.deepEqual(gps(0, 71), []);
assert.deepEqual(gps(5, 71.00001), []);
assert.deepEqual(gps(10, 71.001, 50, 85), []);
assert.deepEqual(gps(11, 71.00003), []);
assert.deepEqual(gps(16, 71.00082), []);
assert.deepEqual(gps(16, 71.0021), []);
assert.equal(gps(21, 71.00161).length, 3);
assert.equal(gps(27, 75).length, 0);
assert.equal(gps(27, 71.0024).length, 1);
assert.equal(gps(32, 71.0024, 0).length, 0);
assert.equal(expire(state, 206999).length, 0);
const end = expire(state, 207000);
assert.equal(end[0].end, true);
assert.equal(end[0].t, 27000);
assert.equal(finish(state).length, 0);
assert.equal(gps(210, 71.0024).length, 0);
assert.equal(gps(216, 71.0031).length, 0);
assert.equal(gps(222, 71.0038)[0].trip, "test_record_2");
assert.equal(finish(state)[0].end, true);
console.log("Phone detector passed: jitter, accuracy, duplicate time, jumps, idle, restart, stop");
