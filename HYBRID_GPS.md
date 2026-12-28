# Hybrid GPS

## Start here

Use **Home → Hybrid GPS** or **More → Hybrid GPS** in the updated standalone mobile app. Sign in to your HTTPS hub, select **Enable auto detection** and allow precise location in the foreground and background. On Android, select **Allow all the time** in the permission settings. On iPhone, select **Always** when offered. The Android foreground service and the iOS location indicator make background use visible. Reopen the app after a force quit or reboot and check the recording state. The operating system can delay or terminate location delivery. Background recording requires a new native build.

The web viewer at **/phone-gps** follows the latest trip by default. Select a past trip to inspect it. **Fit both pins** zooms out to include the saved vehicle location. For direct browser recording, grant location and leave the tab visible. Hidden or locked pages can miss updates. For screen-locked recording, enable it on the native phone and use the web page as a viewer. Use one recorder per drive.

## What gets saved

- The phone route and the vehicle's latest stored GPS fix have separate markers. The vehicle marker never follows the phone. This feature has no Bluelink client, vehicle polling, or wake operation. Existing unrelated hub schedules are unchanged.
- Auto detection uses phone speed and displacement. It waits for at least two qualifying intervals over 10 seconds, at least 45 metres of movement and an estimated or reported driving speed of at least 12 km/h. Fixes with accuracy worse than 50 metres are ignored. Rapid walking, trains or other vehicles may affect detection. **Start a trip now** bypasses the initial motion threshold.
- Sampling is limited to one accepted point per five seconds. Viewers refresh about every eight seconds while active. A fix more than 45 seconds old loses the live label. Three minutes without recorded movement ends the trip. Auto mode stays armed for the next drive. **End this trip** returns to detection. **Stop tracking** disables the recorder. Offline fixes may still sync. Use **Discard unsent fixes** after stopping to clear that queue.
- Phone fixes are visible to signed-in hub users for 30 days. Older records are pruned on the next upload. Backups can contain older records. The viewer offers the 20 most recent phone trips. These do not add mileage or fuel usage to vehicle journeys. Map tiles are requested from OpenStreetMap for the viewed area.
- Tracking is off by default. While enabled it can consume phone battery. Native credentials are scoped to uploading fixes, expire within 30 days or at session expiry, and are tied to mobile session revocation. Re-enable tracking to renew access. Sign-out, changing accounts or hubs, and enabling mobile privacy mode stop sharing and clear pending local trips. If offline, another viewer can see the old pin until it expires.
- The native retry queue uses device secure storage. The browser queue uses this tab's session storage. Both keep up to 720 unsent points. Reconnect before closing the tab. Native pending points expire after 24 hours. Replay uses trip ID and GPS time to prevent duplicates.

## Verification

Use a disposable hub for tests. Leave the car controls untouched. In the mobile repo run `node test-tracking.cjs`, `node test-queue.cjs` and `npx tsc --noEmit`. In the web repo run `python -m pytest -q tests/test_release_gates.py -k "hybrid or phone_permit"` and `node tests/test_trip_detector.cjs`.

For a device check, start a manual phone trip before departure and lock the phone. On a second signed-in device, check that the phone marker advances while the vehicle marker stays independent. After stopping safely, check the saved route and Stop control. For a second trip use auto detection. Verify manual permission denial, offline replay and background operation on each platform. No wake command is needed.
