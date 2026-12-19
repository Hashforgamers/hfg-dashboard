# Public demo (demo.hashforgamers.com)

The demo cafes (`DEMO_VENDOR_IDS`, default `41,98`) are opened by the public with a
read-only demo token from hfg-login-service (`POST /api/auth/demo-login`, then
`/api/validatePin` with the demo owner PIN `0000`). The token has `demo: true` and
`scope: "demo_read"` and lasts at most 2 hours.

## Guard (`app/services/demo_mode.py`)

Installed first in `create_app`:

- any POST/PUT/PATCH/DELETE carrying a demo token answers
  `403 {"demo": true, "message": "Demo mode: changes are not saved"}`;
- a demo token naming a cafe outside `DEMO_VENDOR_IDS` (path `/vendor(s)/<id>/`,
  `vendor_id` / `cafe_id` in the query or JSON body) gets 403;
- a demo token sent from an `Origin` outside `DEMO_ALLOWED_ORIGINS`
  (default `https://demo.hashforgamers.com`) gets 403;
- optional `DEMO_BLOCK_ANON_WRITES=true` also refuses writes without any bearer token
  that name a demo cafe (off by default: kiosk, TV and service calls may send none).

Requests without a demo token are unchanged.

## Side effects skipped for demo cafes

Instagram Graph writes (`instagram_service.call`), owner approval emails
(`cafe_owner_email`), session-end gamer push and email (`session_end_decision`),
kiosk next-slot booking over the socket (`next_slot_book`). Payments, WhatsApp, PC
and TV commands start from HTTP writes, which the guard refuses for demo tokens.

## Nightly cleanup (safety net, off by default)

`flask demo-cleanup` (dry run) / `flask demo-cleanup --apply`, or
`python scripts/demo_cleanup.py [--apply]` without starting the app. It deletes activity
rows created for the demo cafes since midnight IST today: their bookings
(`bookings.game_id -> available_games.vendor_id`) with extras, squad members,
`VENDOR_<id>_DASHBOARD` rows, booking claims and transactions, plus the activity tables
listed in `app/services/demo_cleanup.py` (`ACTIVITY_TABLES`). Setup tables (vendors,
consoles, games, pricing, slots, `VENDOR_<id>_SLOT`, `VENDOR_<id>_CONSOLE_AVAILABILITY`,
staff, passes, subscriptions) are never touched; slot counters are not restored.
`--apply` deletes only when `DEMO_CLEANUP_ENABLED=true`.

Schedule: `.github/workflows/demo-cleanup.yml`, 23:55 IST (18:25 UTC). To turn it on:

1. Repository secret `DEMO_CLEANUP_DATABASE_URI` (prod Neon URI, `postgresql+psycopg2://...`).
2. Repository variable `DEMO_CLEANUP_ENABLED=true` (the job is skipped otherwise; it then
   reports counts only).
3. Repository variable `DEMO_CLEANUP_APPLY=true` once the dry-run reports look right.

| Env | Default |
| --- | --- |
| `DEMO_VENDOR_IDS` | `41,98` |
| `DEMO_ALLOWED_ORIGINS` | `https://demo.hashforgamers.com` |
| `DEMO_BLOCK_ANON_WRITES` | `false` |
| `DEMO_CLEANUP_ENABLED` | `false` |
