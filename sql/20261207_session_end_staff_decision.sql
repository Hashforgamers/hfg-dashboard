-- Staff decide when a PC booking session ends, plus delay strikes.
-- Apply before deploying hfg-dashboard-service code that reads these columns.
-- Purely additive and repeatable; the hold stays off for every cafe until the
-- owner turns it on in Settings.
BEGIN;

ALTER TABLE session_extension_policies
  ADD COLUMN IF NOT EXISTS end_hold_enabled boolean NOT NULL DEFAULT false;
ALTER TABLE session_extension_policies
  ADD COLUMN IF NOT EXISTS end_hold_minutes integer NOT NULL DEFAULT 10;
DO $$ BEGIN
  ALTER TABLE session_extension_policies ADD CONSTRAINT session_extension_end_hold_minutes_check
    CHECK (end_hold_minutes BETWEEN 2 AND 30);
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- {status, boundary, alerted_at, hold_until, ends_at, extended_minutes, next_booking_at, can_hold, message, ...}
ALTER TABLE kiosk_runtime_sessions
  ADD COLUMN IF NOT EXISTS end_decision json;

-- Hash super admin rules. vendor_id 0 = global row; a cafe row overrides only
-- the fields it sets (NULL = use the global value).
CREATE TABLE IF NOT EXISTS cafe_delay_strike_policies (
  vendor_id integer PRIMARY KEY,
  max_strikes integer CHECK (max_strikes IS NULL OR max_strikes BETWEEN 1 AND 100),
  window_days integer CHECK (window_days IS NULL OR window_days BETWEEN 1 AND 365),
  max_delay_minutes integer CHECK (max_delay_minutes IS NULL OR max_delay_minutes BETWEEN 1 AND 60),
  max_delays_per_booking integer CHECK (max_delays_per_booking IS NULL OR max_delays_per_booking BETWEEN 0 AND 5),
  action_at_limit varchar(32) CHECK (action_at_limit IS NULL OR action_at_limit IN ('block_delays','block_delays_and_flag')),
  warn_at integer CHECK (warn_at IS NULL OR warn_at BETWEEN 1 AND 100),
  note varchar(500),
  updated_by varchar(120),
  updated_at timestamp without time zone NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);

INSERT INTO cafe_delay_strike_policies (vendor_id, max_strikes, window_days, max_delay_minutes,
    max_delays_per_booking, action_at_limit, warn_at, updated_by, updated_at)
VALUES (0, 5, 30, 15, 1, 'block_delays', NULL, 'migration', now() AT TIME ZONE 'UTC')
ON CONFLICT (vendor_id) DO NOTHING;

-- One row per push of the next booked gamer. Forgiven strikes stay for audit.
CREATE TABLE IF NOT EXISTS cafe_delay_strikes (
  id varchar(36) PRIMARY KEY,
  vendor_id integer NOT NULL,
  runtime_id varchar(36),
  delayed_booking_id integer NOT NULL,
  console_id integer,
  minutes integer NOT NULL CHECK (minutes > 0),
  old_start_at timestamp without time zone,
  new_start_at timestamp without time zone,
  actor varchar(160) NOT NULL,
  reason varchar(500),
  created_at timestamp without time zone NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
  forgiven_at timestamp without time zone,
  forgiven_by varchar(160),
  forgive_reason varchar(500)
);
CREATE INDEX IF NOT EXISTS ix_cafe_delay_strikes_vendor_id ON cafe_delay_strikes (vendor_id);
CREATE INDEX IF NOT EXISTS ix_cafe_delay_strikes_delayed_booking_id ON cafe_delay_strikes (delayed_booking_id);
CREATE INDEX IF NOT EXISTS ix_cafe_delay_strikes_active
  ON cafe_delay_strikes (vendor_id, created_at) WHERE forgiven_at IS NULL;

COMMIT;

-- Rollback (turns the feature off; strike history is lost):
-- BEGIN;
-- DROP TABLE IF EXISTS cafe_delay_strikes;
-- DROP TABLE IF EXISTS cafe_delay_strike_policies;
-- ALTER TABLE kiosk_runtime_sessions DROP COLUMN IF EXISTS end_decision;
-- ALTER TABLE session_extension_policies DROP CONSTRAINT IF EXISTS session_extension_end_hold_minutes_check,
--   DROP COLUMN IF EXISTS end_hold_minutes, DROP COLUMN IF EXISTS end_hold_enabled;
-- COMMIT;
