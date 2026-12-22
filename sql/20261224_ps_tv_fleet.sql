-- PS TV: actions that wait for an offline TV, progress and cancel, settings for one
-- station, TV reports on request, and front desk alerts for controllers and consoles.
-- Additive and repeatable. Needs sql/20261215_ps_tv.sql and sql/20261223_arena_tv.sql
-- first. Until this runs console_tv.fleet_ready() is False and TVs keep today's behaviour.
BEGIN;

ALTER TABLE device_commands DROP CONSTRAINT IF EXISTS device_commands_command_type_check;
ALTER TABLE device_commands ADD CONSTRAINT device_commands_command_type_check CHECK (command_type IN (
  'LOCK','UNLOCK','HDMI_TEST',
  'SHOW_MESSAGE','SET_VOLUME','CONSOLE_STANDBY','CONSOLE_WAKE','SCREEN_OFF','SCREEN_ON',
  'RESTART_APP','REBOOT_TV','UPDATE_APP','SEND_REPORT'));
ALTER TABLE device_commands DROP CONSTRAINT IF EXISTS device_commands_command_status_check;
ALTER TABLE device_commands ADD CONSTRAINT device_commands_command_status_check CHECK (command_status IN (
  'PENDING','SUCCEEDED','FAILED','UNSUPPORTED','UNVERIFIED','SUPERSEDED','EXPIRED','CANCELLED'));
ALTER TABLE device_commands
  -- Issued while the TV was offline: kept until it is back (and, for restarts and updates, idle).
  ADD COLUMN IF NOT EXISTS queued boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS delivered_at timestamptz,
  ADD COLUMN IF NOT EXISTS progress smallint CHECK (progress BETWEEN 0 AND 100),
  ADD COLUMN IF NOT EXISTS progress_detail varchar(200);

-- What one station's TV does differently from the cafe settings. Kept with the station,
-- so a replacement TV gets the same settings. The row stays when overrides are cleared:
-- its version only goes up, so the TV always sees a newer settingsVersion.
CREATE TABLE IF NOT EXISTS console_tv_station_settings (
  console_id integer PRIMARY KEY,
  vendor_id integer NOT NULL,
  overrides jsonb NOT NULL DEFAULT '{}'::jsonb,
  version integer NOT NULL DEFAULT 1,
  updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_by varchar(64)
);
CREATE INDEX IF NOT EXISTS ix_console_tv_station_settings_vendor ON console_tv_station_settings (vendor_id);

-- Last few reports of each TV (app log, network, storage, permissions).
CREATE TABLE IF NOT EXISTS console_tv_reports (
  id uuid PRIMARY KEY,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  link_id integer NOT NULL,
  command_id uuid,
  report jsonb NOT NULL,
  log text,
  created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_console_tv_reports_link ON console_tv_reports (link_id, created_at DESC);

ALTER TABLE console_tv_alerts DROP CONSTRAINT IF EXISTS console_tv_alerts_alert_type_check;
ALTER TABLE console_tv_alerts ADD CONSTRAINT console_tv_alerts_alert_type_check CHECK (alert_type IN
  ('OFFLINE_DURING_SESSION','INPUT_SWITCH_FAILED','PERMISSION_MISSING','NOT_LOCKED_AFTER_SESSION',
   'CONTROLLER_DISCONNECTED','CONSOLE_NO_PICTURE','CONSOLE_ON_UNPAID'));

COMMIT;
