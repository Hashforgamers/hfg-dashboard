# Hash PS TV app: changes for the TV app team

22 December 2026. This one file lists everything the TV app has to change. It builds on the app from the PS TV build spec: pairing, device token, state, heartbeat, commands and sockets stay as they are.

## Summary

| Part | What | Server status |
|---|---|---|
| A | Rates, schedule, tournaments, session summary, call staff, food orders, Hindi | Merged |
| B | Controller alerts, console alerts, offline reason, action progress and cancel, TV report, settings for one TV | Written and tested. Not live until the branch `feature/tv-gaps` is merged and its SQL has run |
| C | Checks on a real cafe TV | No server work |

Suggested order: A1 and B1 first (both are only extra heartbeat fields), then B2 to B6, then the A screens, then C.

You can send all new heartbeat fields today. A server that does not know a field ignores it. Before you use a new endpoint from part B, look at `features` in the state and heartbeat response:

```json
"features": {"commandProgress": true, "commandCancel": true, "reports": true, "controllers": true}
```

If `features` is missing or a value is `false`, do not use that part.

## Rules for every call

- Header: `Authorization: Bearer <deviceToken>`.
- Times are UTC, ISO 8601, ending in `Z`. Money is in rupees.
- Errors look like `{"status":"error","code":"...","message":"..."}`. Use `code` in the app.
- Ignore fields you do not know. More may be added.
- The server never sends a phone number, email or full name. Do not ask for them on the TV.
- Never put the device token in a log, a QR or a report.

---

## Part A: APIs that are already merged

### A1. New heartbeat fields

```json
{"canReturnToApp": true, "notificationsAllowed": true,
 "lastTvAction": {"action": "SWITCH_HDMI", "result": "FAILED", "detail": "HDMI 2 not found", "at": "2026-12-22T10:00:00Z"}}
```

- `result` is `SUCCEEDED`, `FAILED`, `UNSUPPORTED` or `UNVERIFIED`. `FAILED` on an action whose name contains `HDMI` or `INPUT` alerts the front desk.
- Repeat the last action unchanged on each heartbeat. It is counted once.

### A2. Lock screen and session screens

| Screen | Call | Notes |
|---|---|---|
| Prices | `GET /api/kiosk/device/rates` | `rates[]`: `name, durationMinutes, price, players`, and `regularPrice, validTo` during an offer. `offers[]`: `title, text, endsAt`. Hide all prices when `showRates` is false |
| Free until, next booking | `GET /api/kiosk/device/schedule` | `availableNow, freeUntil, nextBooking {startsAt, endsAt, displayName}`. `displayName` is a first name or `null` |
| Tournaments and leaderboard | `GET /api/kiosk/device/promotions` | `tournaments[] {title, game, startsAt, imageUrl, joinUrl}`, `leaderboardTitle`, `leaderboard[] {rank, displayName, score}` |
| Session summary | `GET /api/kiosk/device/sessions/{sessionId}/summary` | `minutesPlayed, minutesExtended, reviewUrl, bookAgainUrl`. Show the two links as QR codes. Hide the review QR when it is `null` |

### A3. Call staff and order food

- `POST /api/kiosk/device/help-qr` returns `{url, expiresAt}`, valid for 10 minutes.
- `POST /api/kiosk/device/order-qr` returns the same, valid for 30 minutes. `403 food_ordering_off` means hide the button.
- Show `url` as a QR. Ask for a new one before `expiresAt` and each time a session starts.

### A4. New sockets

| Event | What to do |
|---|---|
| `device.rates.updated`, `device.schedule.updated`, `device.promotions.updated` | Load that screen again |
| `help_request.updated` | Show `message` over the game. Status `ACKNOWLEDGED` means "Staff are coming" |
| `order.updated` | Show `message` over the game |

The state response has `feedVersions {rates, schedule, promotions}`. After a reconnect, load every screen whose version changed.

### A5. Language

`settings.display.language` is `en` or `hi`. Translate the app's own words. Show the cafe's message as it was typed.

---

## Part B: new server features

### B1. Front desk alerts for controllers and consoles

Add this heartbeat field:

```json
"controllers": [
  {"id": "b7c1e0...", "name": "DualSense", "connection": "USB", "batteryPercent": 80},
  {"id": "09aa42...", "name": "Xbox Wireless Controller", "connection": "BLUETOOTH"}
]
```

- Send **every controller connected to the TV right now**, on every heartbeat. Send `[]` when there are none. Leave the field out only if the app cannot read controllers.
- `id` must stay the same when the same controller is plugged in again. Use `InputDevice.getDescriptor()`. Up to 64 characters, up to 8 controllers.
- `connection` is `USB` or `BLUETOOTH`. If you cannot tell, send `BLUETOOTH`.
- `name` and `batteryPercent` are optional.
- When a controller is added or removed (`InputManager.InputDeviceListener`), wait 3 seconds, check again, then send a heartbeat at once. Do not wait for the next 15-second beat.

What the front desk sees:

| What happens | Front desk |
|---|---|
| Controller plugged in | Short notice: "PS5 Bay: DualSense connected" |
| Controller gone during a paid session | Alert until it is back or staff close it |
| USB controller unplugged while nobody plays | Alert: "nobody is playing here" |
| Bluetooth controller gone while nobody plays | Activity log only, because controllers switch themselves off |

**Important limit:** a TV sees only controllers connected to the TV itself. A controller paired to the PlayStation talks to the PlayStation, and neither the TV nor our server can see it. For those, the player uses "Controller problem" on the Call staff page (A3).

Two more alerts use fields from the build spec. Send them on **every** heartbeat, as correctly as the TV allows:

| Field | Alert it drives |
|---|---|
| `hdmiSignal: false` during a paid session, for 1 minute | "No picture from the console during a paid session" |
| `consolePower: "ON"` (or, if power is unknown, `hdmiSignal: true`) with no paid session, for 15 minutes. The cafe can change the time | "Console is on with no paid session" |

`hdmiSignal` is about the console's HDMI input, also while the lock screen is showing. If the TV cannot tell, leave the field out. Never guess `false`.

### B2. Say why the TV is going offline

`POST /api/kiosk/device/goodbye` with `{"reason": "POWER_OFF"}`, just before the app stops.

| `reason` | When |
|---|---|
| `POWER_OFF` | The TV is shutting down |
| `SLEEP` | The TV goes to standby and the app will stop sending heartbeats |
| `RESTART` | Before `REBOOT_TV` or `RESTART_APP` |
| `APP_UPDATE` | Just before a new version is installed |
| `APP_CLOSED` | Staff closed the app |

- Wait at most 1 second for the answer, then go on.
- The next heartbeat cancels the goodbye. Do not send one when only the screen turns off and heartbeats continue.
- A power cut cannot send a goodbye. The server handles that case.

### B3. Actions sent while the TV was offline

App update, app restart, TV restart, volume and report now wait up to 24 hours for an offline TV. They arrive in `pendingCommands` after it reconnects. Update and restarts wait until no paid session is running.

- Handle `pendingCommands` after every reconnect, not only socket events.
- `issuedAt` can be hours old. Check only `expiresAt`.
- Save the `commandId` of finished commands on disk, and never run the same one twice, also after a restart.
- For restarts, report `SUCCEEDED` first, then restart.

### B4. Progress and cancel

While a command runs, report on the same result address:

`POST /api/kiosk/device/commands/{commandId}/result`

```json
{"status": "RUNNING", "progress": 45, "detail": "Downloading"}
```

- `progress` is 0 to 100. Report when it changes, at most once every 5 seconds. Each report gives a slow download more time, up to 2 hours in total.
- End with `SUCCEEDED` or `FAILED`, as today.
- Socket `device.command.cancelled` `{commandId, commandType}`: stop and delete the partial download. Do not report a result.
- Any report can answer `409 command_cancelled`. Stop in the same way.
- If the install has already started, let it finish.

### B5. TV report

1. Add `"sendReport": true` to `controlCapabilities`.
2. On the command `SEND_REPORT` (socket `device.report.requested`), send the report, then report the command as `SUCCEEDED`.

`POST /api/kiosk/device/report`

```json
{"commandId": "0d6c...",
 "app": {"version": "1.4.0", "uptimeSeconds": 5400, "deviceOwner": true, "tvModel": "BRAVIA 3", "osVersion": "12"},
 "network": {"type": "wifi", "signalDbm": -71, "socketConnected": true},
 "storage": {"freeMb": 2048, "totalMb": 8192},
 "permissions": {"canReturnToApp": true, "notificationsAllowed": true},
 "hdmi": {"input": "HDMI_1", "signal": true, "consolePower": "ON"},
 "errors": [{"at": "2026-12-22T10:00:00Z", "message": "HDMI 2 not found"}],
 "log": "last lines of the app log"}
```

- Every part is optional. You may add your own fields inside each part.
- Limits: 64 KB without the log (`413 report_too_large`), the last 200 KB of the log, 6 reports a minute.
- No tokens and no player details. The server also removes tokens it finds.
- After a crash, send one report on the next start, without `commandId`.

### B6. Settings for one TV

A cafe can now set the message, pictures, volume and idle times for one TV. **The settings response has the same shape**: `GET /api/kiosk/device/settings` already returns the right values for this TV.

- Load settings again on `device.settings.updated`, on `device.reassigned`, and when `settingsVersion` in the state is higher than yours.
- `lock_screen.image_urls` are now pictures the cafe uploads: JPEG, up to 2560 pixels wide, up to 10. Save them on the TV so the slideshow works offline. Delete the ones no longer in the list.
- Ignore `settings.alerts` and `settings.session_end.staff_card`. The server uses them.

### B7. Session time changed by staff

Staff can now extend or end a TV session from a card at the front desk. There is no new event:

- Extended: `session.extended` with a later `expiresAt`. Hide the "time is ending" warning and count down to the new time.
- Ended by staff: `session.updated` or `session.expiring` with an **earlier** `expiresAt`, about 1 minute away. Follow it, and show the countdown.
- If staff do nothing, the TV locks at `expiresAt`, as today.

---

## Part C: checks on a real cafe TV

- [ ] After a power cut the TV starts on the lock screen.
- [ ] Home, Back and Input keys cannot reach the console while locked. If they can, send `lockEnforcement: false`.
- [ ] With the network cable out, the TV still locks at the paid end.
- [ ] Unplug a USB controller during a session: the front desk alert appears within 10 seconds. Plug it in again: the alert closes.
- [ ] Turn the console off during a session: the "No picture" alert appears after about 1 minute.
- [ ] Turn the TV off with the remote: the dashboard says "The TV was turned off".
- [ ] Send "Restart TV app" to a TV that is off. Turn it on: the app restarts **once**.
- [ ] Start an app update: the percentage moves on the dashboard. Cancel stops it.
- [ ] Ask for a TV report: it opens on the dashboard and has no token in it.
- [ ] Set a message for one TV only: the other TVs do not change.
- [ ] Extend a session from the front desk card: the countdown changes within 3 seconds.
- [ ] Switch to Hindi: every app text changes.

## Send back to Hash

1. The app version that has each part.
2. A list of tested TV models, and for each: HDMI switching, Input key blocking, console power, HDMI signal, controllers over USB and Bluetooth.
3. Anything in this file that a TV cannot do.
