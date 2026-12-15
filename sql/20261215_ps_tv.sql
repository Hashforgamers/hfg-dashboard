-- PS TV (Android TV console lock) v2: cafe-wide TV settings, more TV commands
-- with parameters, and staff maintenance unlock. Additive and repeatable.
-- Needs sql/20261123_console_tv_devices.sql first. Until this runs the v2
-- code paths stay off (console_tv.v2_ready() is False) and TVs keep the v1
-- behaviour: LOCK / UNLOCK / HDMI_TEST only.
BEGIN;

-- Wider command set. The v1 check constraint is replaced, never loosened to "anything".
ALTER TABLE device_commands DROP CONSTRAINT IF EXISTS device_commands_command_type_check;
ALTER TABLE device_commands ADD CONSTRAINT device_commands_command_type_check CHECK (command_type IN (
  'LOCK','UNLOCK','HDMI_TEST',
  'SHOW_MESSAGE','SET_VOLUME','CONSOLE_STANDBY','CONSOLE_WAKE','SCREEN_OFF','SCREEN_ON',
  'RESTART_APP','REBOOT_TV','UPDATE_APP'));
ALTER TABLE device_commands ADD COLUMN IF NOT EXISTS params jsonb;

-- Staff maintenance unlock: the TV shows the console with no paid session
-- until this time, then the backend sends LOCK (reason maintenance_ended).
ALTER TABLE console_link_sessions
  ADD COLUMN IF NOT EXISTS maintenance_until timestamptz,
  ADD COLUMN IF NOT EXISTS maintenance_by varchar(64);
CREATE INDEX IF NOT EXISTS ix_cls_maintenance_due
  ON console_link_sessions (maintenance_until) WHERE maintenance_until IS NOT NULL;

-- One settings document per cafe, read by every paired TV of that cafe.
CREATE TABLE IF NOT EXISTS console_tv_settings (
  vendor_id integer PRIMARY KEY,
  settings jsonb NOT NULL DEFAULT '{}'::jsonb,
  version integer NOT NULL DEFAULT 1,
  updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_by varchar(64)
);

CREATE INDEX IF NOT EXISTS ix_device_events_vendor ON device_events (vendor_id, id DESC);

COMMIT;
