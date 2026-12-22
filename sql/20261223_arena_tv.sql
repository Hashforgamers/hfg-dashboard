-- HASH Arena TV: health alerts, call-staff requests, food orders from the TV QR,
-- and change tracking for the TV's rates / schedule / promotions screens.
-- Additive and repeatable. Needs sql/20261123_console_tv_devices.sql and
-- sql/20261215_ps_tv.sql first. Until this runs, alerts, help requests, orders and
-- the *.updated sockets stay off (503 arena_tv_migration_required); every existing
-- PC kiosk and TV endpoint behaves as before.
BEGIN;

CREATE TABLE IF NOT EXISTS console_tv_alerts (
  id uuid PRIMARY KEY,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  link_id integer NOT NULL,
  runtime_id varchar(36),
  alert_type varchar(32) NOT NULL CHECK (alert_type IN
    ('OFFLINE_DURING_SESSION','INPUT_SWITCH_FAILED','PERMISSION_MISSING','NOT_LOCKED_AFTER_SESSION')),
  detail varchar(200),
  status varchar(12) NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','RESOLVED')),
  -- One alert per incident: a resolved incident is not raised again by the next heartbeat.
  dedupe_key varchar(200) NOT NULL UNIQUE,
  created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
  resolved_at timestamptz,
  -- Staff id, or NULL when the TV recovered by itself.
  resolved_by varchar(64)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_console_tv_alerts_open ON console_tv_alerts (link_id, alert_type) WHERE status = 'OPEN';
CREATE INDEX IF NOT EXISTS ix_console_tv_alerts_vendor ON console_tv_alerts (vendor_id, created_at DESC);

CREATE TABLE IF NOT EXISTS console_tv_help_requests (
  id uuid PRIMARY KEY,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  link_id integer NOT NULL,
  runtime_id varchar(36),
  request_type varchar(16) NOT NULL CHECK (request_type IN ('HELP','CONTROLLER','FOOD','OTHER')),
  note varchar(200),
  status varchar(16) NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','ACKNOWLEDGED','RESOLVED')),
  created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
  acknowledged_at timestamptz,
  acknowledged_by varchar(64),
  resolved_at timestamptz,
  resolved_by varchar(64)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_console_tv_help_open
  ON console_tv_help_requests (link_id, request_type) WHERE status <> 'RESOLVED';
CREATE INDEX IF NOT EXISTS ix_console_tv_help_vendor ON console_tv_help_requests (vendor_id, created_at DESC);

CREATE TABLE IF NOT EXISTS console_tv_orders (
  id uuid PRIMARY KEY,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  link_id integer NOT NULL,
  runtime_id varchar(36),
  booking_id integer,
  -- Name and price of each item as the server read them when the order was placed.
  items jsonb NOT NULL,
  total numeric(12,2) NOT NULL CHECK (total >= 0),
  note varchar(200),
  request_id varchar(80) NOT NULL,
  status varchar(12) NOT NULL DEFAULT 'NEW'
    CHECK (status IN ('NEW','ACCEPTED','PREPARING','READY','DELIVERED','CANCELLED')),
  -- COLLECT_AT_DESK: staff take the money. BILLED: added to the booking's bill by hfg-booking.
  -- BILLING: that call is running. CHECK_BILL: no clear answer, staff look at the bill.
  billing varchar(16) NOT NULL DEFAULT 'NOT_BILLED'
    CHECK (billing IN ('NOT_BILLED','BILLING','BILLED','CHECK_BILL','COLLECT_AT_DESK')),
  created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_by varchar(64),
  UNIQUE (link_id, request_id)
);
CREATE INDEX IF NOT EXISTS ix_console_tv_orders_vendor ON console_tv_orders (vendor_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_console_tv_orders_open ON console_tv_orders (link_id) WHERE status NOT IN ('DELIVERED','CANCELLED');

-- Last content each TV was told about, so any change (whichever service made it,
-- or just time passing) is announced once across all workers.
CREATE TABLE IF NOT EXISTS console_tv_feeds (
  link_id integer NOT NULL,
  feed varchar(16) NOT NULL CHECK (feed IN ('rates','schedule','promotions')),
  version varchar(16) NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (link_id, feed)
);

COMMIT;
