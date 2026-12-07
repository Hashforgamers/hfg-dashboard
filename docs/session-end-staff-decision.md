# Staff decide when a PC session ends

Before: when a PC booking's paid time ran out and the gamer did not press
Continue, the kiosk locked. Now, with the owner's opt-in, the server alerts staff
and holds the PC open while they choose **Extend** or **End**. If the next slot is
booked, staff can push the next gamer back a few minutes; each push is a strike
against the cafe, and Hash super admin sets the strike rules.

Code: `app/services/session_end_decision.py`, hooks in `session_extensions.py`
(`tick`, `grant`, `stop`, `snapshot`, `dispatch`), routes in
`session_extensions_controller.py` and `delay_strikes_controller.py`.
SQL: `sql/20261207_session_end_staff_decision.sql` (apply first; additive).

## Kiosk contract (unchanged)

The kiosk plays until `min(reserved_until, stop_at)` from the runtime snapshot.
Holding the PC open is just moving `reserved_until` forward on the server. Event
names and payloads the kiosk uses are unchanged; the snapshot gains an additive
`end_decision` object and a new `state` value `staff_hold`
(`extension.reason_code = staff_decision_pending`).

## Cafe setting

`GET/PUT /api/cafe/<vendor_id>/extension-policy` gains `end_hold_enabled`
(default false) and `end_hold_minutes` (default 10, 2–30). Owner only for PUT;
clients that omit them keep the stored values.

## Timeline (booking runtimes on PC kiosks, not rolling, no stop set)

| When (T = reserved_until) | What happens |
|---|---|
| T − 5 min | `end_decision.status = awaiting_staff`, notice `end_decision_required`, socket `session.end_decision` to `vendor_<id>` |
| T − 90 s, no decision | hold: `reserved_until = min(T + end_hold_minutes, next booking start)`; pay-at-desk segment metered per second; holds dated slots |
| next booking starts at T | no hold (`can_hold: false`); PC locks at T unless staff push the next gamer back |
| hold ends, no decision | session finishes at `hold_until` (`end_decision_hold_expired`) |
| gamer Continue / Stop | decision cleared (`status: none`) |

No hold when the kiosk has not reported for 60 s, or for Self QR / Console Lock TV.

`end_decision`: `{status: none|awaiting_staff|hold|extended|ending, alerted_at,
hold_until, ends_at, extended_minutes, next_booking_at, can_hold, message}`.

`session.end_decision` payload: `vendor_id, console_id, runtime_id, gamer_name,
console_name, ends_at, next_booking_at, can_hold, status, hold_until, message`.

## Staff endpoints (`booking.manage`, idempotency_key required)

* `POST /api/cafe/<vid>/extensions/<runtime_id>/staff-extend {minutes: 5–240}` –
  pay-at-desk time from the paid end (a running hold becomes the extension);
  409 with the room left when the next booking is in the way.
* `POST .../staff-end` – PC locks in 60 s (`stop_at`), status `ending`. Past the
  paid end it finishes immediately.
* `POST .../delay-next {minutes, reason?}` – moves the next booking on that PC
  (start **and** end, so its gamer keeps full time): the dashboard row, and
  `bookings.start_at/end_at/timing_mode='flex'` when the flex columns exist.
  Newly overlapped dated slots are held under `flex:<booking_id>`. Records a
  strike, emails the next gamer (`gamer.booking_delayed`) and emits
  `booking.delayed` to their `/cafe-gamer` room. A clipped hold then runs its
  full length. 403 when the cafe is at its strike limit; 409 for too many
  minutes, a booking already pushed, an overlap with the booking after it.
* `GET /api/cafe/<vid>/strikes` – count, limit, window, blocked, recent strikes.

## Strike rules (super admin)

`cafe_delay_strike_policies`: row `vendor_id = 0` is global; a cafe row
overrides single fields (NULL = inherit). Defaults: `max_strikes 5`,
`window_days 30` (rolling), `max_delay_minutes 15`, `max_delays_per_booking 1`
(0 turns pushing off), `action_at_limit block_delays | block_delays_and_flag`,
`warn_at` (default `max_strikes − 1`; the owner gets an email,
`cafe.delay_strike_warning`). Forgiven strikes and strikes older than the window
do not count.

Server to server with `x-admin-key: SUPER_ADMIN_API_KEY` (hfg-onboard proxies the
console, checks roles and writes its audit log):

* `GET|PUT /api/admin/delay-strikes/policy`
* `PUT|DELETE /api/admin/delay-strikes/cafes/<vid>/policy`
* `GET /api/admin/delay-strikes/cafes[?q=]`, `GET /api/admin/delay-strikes/cafes/<vid>`
* `POST /api/admin/delay-strikes/strikes/<id>/forgive {reason, actor}`

Both emails use `hash_mail.send_template` with a built-in body until a super
admin saves a template under the same key.
