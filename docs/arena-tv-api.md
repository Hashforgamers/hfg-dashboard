# HASH Arena TV APIs

Contract for the TV app, the dashboard and the phone pages. It extends
`docs/console-lock-tv.md`; pairing, state, commands and the session engine are unchanged.

## Before it goes live

1. Run `sql/20261223_arena_tv.sql` after `sql/20261123_console_tv_devices.sql` and `sql/20261215_ps_tv.sql`. It only adds tables and can be run twice.
2. Deploy hfg-dashboard-service, then hash-dashboard.
3. `CAFE_CHECKOUT_URL` must be set (it already serves the kiosk QR, for example `https://<dashboard site>/play`). The TV QRs open `<CAFE_CHECKOUT_URL>/help` and `/order`.
4. Optional: `HASH_WEBSITE_URL` (default `https://www.hashforgamers.com`) for "book again" and tournament links.

Until the SQL has run, rates, schedule, promotions, summary and health work; alerts, help, orders and the `*.updated` sockets answer or stay off with `503 arena_tv_migration_required`. Everything that existed before behaves as before.

## Rules

- TV routes: `Authorization: Bearer <deviceToken>`, same as `/api/kiosk/device/state`.
- Dashboard routes: staff login. The cafe comes from the login, never from the request.
- Times are UTC ISO 8601 ending in `Z`. Every TV response has `serverTime`. Money is in rupees.
- Errors: `{status:"error", code, message}`. Use `code` in the app.
- A TV never receives a phone number, email or full name. `displayName` is a first name or `null`.
- Unknown extra fields may be added later; ignore them.

## Phase 1: TV

### GET /api/kiosk/device/rates

```json
{"serverTime":"2026-12-22T10:00:00Z","currency":"INR","showRates":true,
 "rates":[{"name":"PS5","durationMinutes":60,"price":120,"players":1,"regularPrice":150,"validFrom":"2026-12-22T08:30:00Z","validTo":"2026-12-22T12:30:00Z"}],
 "offers":[{"title":"Happy hour","text":"₹120 instead of ₹150 for 60 min","endsAt":"2026-12-22T12:30:00Z"}]}
```

`regularPrice`, `validFrom` and `validTo` are present only while an offer is running. `players` is the group size the price is for. When `lock_screen.show_rates` is off, `showRates` is false and both lists are empty.

### POST /api/kiosk/device/heartbeat: new optional fields

```json
{"canReturnToApp":true,"notificationsAllowed":true,
 "lastTvAction":{"action":"SWITCH_HDMI","result":"FAILED","detail":"HDMI 2 not found","at":"2026-12-22T10:00:00Z"}}
```

- The server that is live today already ignores unknown heartbeat fields, so the TV app can start sending these at any time.
- `result` is `SUCCEEDED`, `FAILED`, `UNSUPPORTED` or `UNVERIFIED`, as for command results. Only `FAILED` raises an alert. `at` is the time of the action, in UTC. Keep repeating the last action unchanged; it counts once.
- `action` is free text up to 40 characters. An action counts as an input switch when its name contains `HDMI` or `INPUT`, or is `UNLOCK`.
- Wrong types answer `400 invalid_<field>`. `detail` is cut at 200 characters.

### GET /api/kiosk/device/sessions/{sessionId}/summary

```json
{"serverTime":"…","sessionId":"…","status":"ENDED","startedAt":"…","endedAt":"…","minutesPlayed":90,"minutesExtended":30,
 "reviewUrl":"https://g.page/r/abc","bookAgainUrl":"https://www.hashforgamers.com/book/my-cafe-1?utm_source=arena_tv&utm_medium=qr"}
```

`reviewUrl` is `null` until the cafe adds one in PS TV > TV settings. Only this TV's own sessions; others answer `404 session_not_found`.

### Alerts

| Type | Opens when | Closes by itself when |
|---|---|---|
| `OFFLINE_DURING_SESSION` | no heartbeat within the offline limit while a paid session runs | the TV is back, or the session is over |
| `INPUT_SWITCH_FAILED` | `lastTvAction` or an UNLOCK / HDMI_TEST result says `FAILED` | the next switch succeeds |
| `PERMISSION_MISSING` | `canReturnToApp` or `notificationsAllowed` turns false | all reported permissions are true |
| `NOT_LOCKED_AFTER_SESSION` | the end-of-session LOCK failed or ran out of time | the TV confirms a lock, reports `lockScreenVisible: true`, or a new session starts |

One alert per incident. If staff close an alert while the problem continues, it does not come back, but the TV still shows the issue in `health`.

## Phase 2: TV

- `GET /api/kiosk/device/schedule` → `{serverTime, availableNow, freeUntil, nextBooking}`. `nextBooking` is `{startsAt, endsAt, displayName}` or `null`. `freeUntil: null` with `availableNow: true` means free for at least 12 hours. App bookings get a station only at check-in, so until then they shorten `freeUntil` but do not appear as `nextBooking`.
- `GET /api/kiosk/device/promotions` → `{serverTime, tournaments:[{title, game, startsAt, imageUrl, joinUrl}], leaderboardTitle, leaderboard:[{rank, displayName, score}]}`. The leaderboard is the cafe's latest tournament with results; `score` is matches won. `imageUrl` is https or `null`.
- `POST /api/kiosk/device/help-qr` → `201 {url, expiresAt, serverTime}`, valid 10 minutes.
- `POST /api/kiosk/device/order-qr` → same, valid 30 minutes. `403 food_ordering_off` when the cafe has food ordering off: hide the button.
- Ask for a new QR before `expiresAt` and whenever a session starts. A QR shown to one player stops working once another player's session starts.
- `GET /api/kiosk/device/settings` now has `settings.display.language` (`en` or `hi`) and `settings.session_end.review_url`.
- `GET /api/kiosk/device/state` now has `feedVersions: {rates, schedule, promotions}`. If a value differs from the last one seen, fetch that screen again. This covers sockets missed while offline.

### Sockets to the TV

Same envelope as today's events (`v, eventId, type, deviceId, stationId, vendorId, serverTime`), plus:

| Event | Extra fields |
|---|---|
| `device.rates.updated`, `device.schedule.updated`, `device.promotions.updated` | `version`: fetch the screen again. Sent within about 30 seconds of a change |
| `help_request.updated` | `requestId, requestType, status, message`. `ACKNOWLEDGED` is "Staff are coming" |
| `order.updated` | `orderId, status, message, itemCount, total` |

## Phone pages (no login, signed token from the QR)

- `POST /api/public/help-requests` `{token, type, note?}`; type `HELP|CONTROLLER|FOOD|OTHER`, note up to 200 characters. Asking again while one is waiting returns the same request with `duplicate: true`.
- `GET /api/public/menu?token=` → `{stationName, currency, payment, categories:[{name, items:[{itemId, name, description, price, imageUrl, available, maxQty}]}]}`; `payment` is `ADDED_TO_BILL` or `PAY_AT_DESK`.
- `POST /api/public/orders` `{token, items:[{itemId, qty}], note?, requestId?}`. The server prices the order and ignores any price sent. Send the same `requestId` when retrying.
- Limits: 8 requests a minute per TV; 5 orders waiting per TV. Errors: `410 qr_expired`, `400 invalid_qr`, `409 item_unavailable`, `429 rate_limited`, `429 too_many_open_orders`.

## Dashboard

| Route | Permission |
|---|---|
| `GET /api/dashboard/tv-devices/health` | dashboard.view |
| `GET /api/dashboard/tv-alerts?status=open\|resolved\|all` | dashboard.view |
| `POST /api/dashboard/tv-alerts/{id}/resolve` | gaming.manage |
| `GET /api/dashboard/help-requests?status=open\|resolved\|all` | dashboard.view |
| `POST /api/dashboard/help-requests/{id}/acknowledge` and `/resolve` | gaming.manage |
| `GET /api/dashboard/orders?status=open\|closed\|all` | booking.manage |
| `PATCH /api/dashboard/orders/{id}` `{status, addToBill?}` | booking.manage |

`acknowledge` and `GET orders` are additions to the original list: the first sends "Staff are coming", the second lets the desk see orders after a page reload.

Health issue codes: the four alert types, `OFFLINE` (nobody playing) and `UPDATE_REQUIRED`.

Sockets to the cafe's dashboards: `tv.alert.created`, `tv.alert.resolved` `{alert}`; `help_request.created`, `help_request.updated` `{request}`; `order.created`, `order.updated` `{order}`.

### Orders and money

Status: `NEW → ACCEPTED → PREPARING → READY → DELIVERED`, or `CANCELLED`. Steps after `ACCEPTED` may be skipped.

Accepting an order for a running booking adds the food to that booking's bill through hfg-booking `add-meals`, so GST, discount and stock work as they do for food added at the desk. `billing` says what happened:

- `BILLED`: on the bill. It can no longer be cancelled here; use Return items on the bill.
- `COLLECT_AT_DESK`: no running booking, the cafe sells food separately, or staff sent `addToBill: false`. Staff take the money, and stock is not reduced automatically.
- `CHECK_BILL`: hfg-booking gave no clear answer. It is never retried, so a player cannot be charged twice; staff check the bill.

`409 billing_refused` (with `reason`) and `409 price_changed` leave the order waiting.
