-- PC kiosk settings per cafe (screensaver, launchers, game cache, switching,
-- troubleshoot) and the latest health/troubleshoot report from each PC.
-- Apply before (or after) deploying hfg-dashboard-service code that uses them:
-- until this runs, GET /api/kiosk/settings answers with defaults and the cafe
-- settings API answers 503. Purely additive and repeatable.
-- "Auto end vs ask staff" is NOT stored here: it stays in
-- session_extension_policies.end_hold_enabled / end_hold_minutes
-- (sql/20261207_session_end_staff_decision.sql).
BEGIN;

CREATE TABLE IF NOT EXISTS cafe_kiosk_settings (
  vendor_id integer PRIMARY KEY,
  settings jsonb NOT NULL DEFAULT '{}'::jsonb,
  version integer NOT NULL DEFAULT 0 CHECK (version >= 0),
  updated_by varchar(120),
  updated_at timestamp without time zone NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);

-- One row per PC link (latest report wins). Reports are diagnostic only.
CREATE TABLE IF NOT EXISTS kiosk_pc_reports (
  link_id integer PRIMARY KEY,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  app_version varchar(40),
  report jsonb NOT NULL DEFAULT '{}'::jsonb,
  request_id varchar(64),
  reported_at timestamp without time zone NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);
CREATE INDEX IF NOT EXISTS ix_kiosk_pc_reports_vendor ON kiosk_pc_reports (vendor_id, console_id, reported_at DESC);

COMMIT;
