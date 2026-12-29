# Hybrid GPS

## Start here

The hub uses saved vehicle GPS without requiring a phone. **Features → Optional phone trips** is off by default. Enable it on the hub before opening Hybrid GPS. **Online maps and place names** separately enables external tiles, parking reverse geocoding and automatic road estimates. Manual station, weather, navigation and route searches still use external services when requested.

Use **Home → Hybrid GPS** or **More → Hybrid GPS** in the updated standalone mobile app. Confirm that the phone is in the Venue. Allow precise foreground and background location. Stop before switching vehicles. Detection cannot identify the vehicle automatically. OS restrictions, force quit and reboot can stop delivery. Reopen the app and verify the status.

The browser recorder at **/phone-gps** works only while visible. Use one recorder at a time. Hide map stops recording and pauses unsent uploads in this tab until you show the map again. Discard removes the unsent queue. Turning off the hub feature blocks new requests and clears local tracking when clients learn of the change. It preserves previously shared history until retention expiry.

## What gets saved

- The phone route and the vehicle's latest stored GPS fix have separate markers. The vehicle marker never follows the phone. This feature has no Bluelink client, vehicle polling, or wake operation. Existing unrelated hub schedules are unchanged.
- Auto detection uses phone speed and displacement. It waits for at least two qualifying intervals over 10 seconds, at least 45 metres of movement and an estimated or reported driving speed of at least 12 km/h. Fixes with accuracy worse than 50 metres are ignored. Rapid walking, trains or other vehicles may affect detection. **Start a trip now** bypasses the initial motion threshold.
- Sampling is limited to one accepted point per five seconds. Viewers refresh about every eight seconds while active. A fix more than 45 seconds old loses the live label. Three minutes without recorded movement ends the trip. Auto mode stays armed for the next drive. **End this trip** returns to detection. **Stop tracking** disables the recorder. Offline fixes may still sync. Use **Discard unsent fixes** after stopping to clear that queue.
- Phone fixes are visible to signed-in hub users for 30 days. Retention cleanup runs on upload, local service startup and scheduled cloud sync. Backups are independent. Stop every recorder before deleting shared phone history from the browser. Backups can contain older records. History is paged in groups of 20. Selecting a historical route hides the present vehicle pin. Only explicit end samples finalize a trip. Missing updates show lost signal. These do not add mileage or fuel usage to vehicle journeys. If online maps are enabled, tile requests share the viewed area with OpenStreetMap.
- Tracking is off by default. While enabled it can consume phone battery. Native credentials are scoped to uploading fixes, expire within 30 days or at session expiry, and are tied to mobile session revocation. Re-enable tracking to renew access. Sign-out, changing accounts or hubs, and enabling mobile privacy mode stop sharing and clear pending local trips. If offline, another viewer can see the old pin until it expires.
- The native retry queue uses device secure storage. The browser queue uses this tab's session storage. Both keep up to 720 unsent points. Reconnect before closing the tab. Native uploads filter out points older than 24 hours on processing. Interrupted or expired sessions with queued data require renewed access to sync, without restarting recording. Replay uses trip ID and GPS time to prevent duplicates.

## Verification

Use a disposable hub for tests. Leave the car controls untouched. In the mobile repo run `node test-tracking.cjs`, `node test-queue.cjs` and `npx tsc --noEmit`. In the web repo run `python -m pytest -q tests/test_release_gates.py -k "hybrid or phone_permit"` and `node tests/test_trip_detector.cjs`.

For a device check, start a manual phone trip before departure and lock the phone. On a second signed-in device, check that the phone marker advances while the vehicle marker stays independent. After stopping safely, check the saved route and Stop control. For a second trip use auto detection. Verify manual permission denial, offline replay and background operation on each platform. No wake command is needed.


## Rollout and historical data

Use one Bluelink vehicle per database. The first single-vehicle sync binds provider identity by digest. Ambiguous first use or a missing bound vehicle stops syncing. Verify the account before rollout. Never repoint a populated database at a new car.

Legacy phone upload is blocked unless VENUE_LEGACY_PHONE_UPLOAD=1 and writes to legacy_phone_points only. No old mixed rows are erased or automatically reclassified. Back up before reviewing them. Inspect point_source counts and journey endpoints on a copy, compare with the original timestamped vehicle snapshots and rebuild from vehicle points only after review. Existing derived endpoints may remain until reconstruction. Deleting phone history clears the separate phone tables, not mixed legacy rows or backups.
