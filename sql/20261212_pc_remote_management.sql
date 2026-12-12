-- PC remote management from hash-dashboard: allow-listed remote actions on cafe PCs
-- (commands + audit trail), the game/hardware inventory each PC reports, PC presence
-- and the latest screen thumbnail per PC for the screen wall.
-- Purely additive and repeatable. Until it runs, the cafe API answers 503 and the
-- kiosk API accepts reports without storing them (same pattern as 20261210_kiosk_pc_settings).
BEGIN;

-- One row per PC per requested action. This table IS the audit log: who asked,
-- what, with which parameters, and what the PC answered. Rows are never deleted
-- by the app.
CREATE TABLE IF NOT EXISTS pc_remote_commands (
  id uuid PRIMARY KEY,
  batch_id uuid NOT NULL,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  link_id integer,
  action varchar(40) NOT NULL,
  params jsonb NOT NULL DEFAULT '{}'::jsonb,
  status varchar(16) NOT NULL DEFAULT 'queued'
    CHECK (status IN ('queued','sent','accepted','running','succeeded','failed','rejected','expired','cancelled')),
  progress integer CHECK (progress IS NULL OR (progress >= 0 AND progress <= 100)),
  message varchar(300),
  result jsonb,
  requested_by_id varchar(64),
  requested_by varchar(120),
  requested_role varchar(32),
  forced boolean NOT NULL DEFAULT false,
  created_at timestamp without time zone NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
  sent_at timestamp without time zone,
  started_at timestamp without time zone,
  finished_at timestamp without time zone,
  expires_at timestamp without time zone NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_pc_remote_commands_vendor ON pc_remote_commands (vendor_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_pc_remote_commands_open ON pc_remote_commands (link_id, status)
  WHERE status IN ('queued','sent','accepted','running');
CREATE INDEX IF NOT EXISTS ix_pc_remote_commands_batch ON pc_remote_commands (batch_id);

-- Latest inventory (games, launchers, disks, hardware, network) per PC link.
CREATE TABLE IF NOT EXISTS kiosk_pc_inventory (
  link_id integer PRIMARY KEY,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  inventory jsonb NOT NULL DEFAULT '{}'::jsonb,
  reported_at timestamp without time zone NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);
CREATE INDEX IF NOT EXISTS ix_kiosk_pc_inventory_vendor ON kiosk_pc_inventory (vendor_id, console_id);

-- When each PC last called the server (heartbeat), for "online" on the dashboard.
CREATE TABLE IF NOT EXISTS kiosk_pc_presence (
  link_id integer PRIMARY KEY,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  last_seen_at timestamp without time zone NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_kiosk_pc_presence_vendor ON kiosk_pc_presence (vendor_id);

-- Latest screen thumbnail per PC (overwritten; low fill factor keeps updates HOT).
CREATE TABLE IF NOT EXISTS kiosk_pc_screens (
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  link_id integer NOT NULL,
  image bytea NOT NULL,
  width integer,
  height integer,
  captured_at timestamp without time zone NOT NULL,
  PRIMARY KEY (vendor_id, console_id)
) WITH (fillfactor = 50);

COMMIT;
