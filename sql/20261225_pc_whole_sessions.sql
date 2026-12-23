-- "Whole PC" sessions: staff choose at session start (or during it) whether the gamer gets the
-- normal Windows desktop or the Hash kiosk. One row per choice. The server unlocks the PC when
-- its session is really running and keeps asking the PC to lock until it confirms.
-- Purely additive and repeatable. Needs 20261212_pc_remote_management.sql.
-- Until it runs, sessions simply start in the kiosk like before.
BEGIN;

CREATE TABLE IF NOT EXISTS pc_whole_sessions (
  id uuid PRIMARY KEY,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  booking_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
  runtime_id varchar(36),
  -- waiting: session not running on the PC yet; open: PC handed over; locking: until the PC confirms it is locked.
  state varchar(10) NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting','open','locking','done')),
  unlock_command_id uuid,
  lock_command_id uuid,
  attempts integer NOT NULL DEFAULT 0,
  -- Last "minutes left" message shown on the PC (10, 5 or 1).
  warned_minutes integer,
  note varchar(200),
  requested_by_id varchar(64),
  requested_by varchar(120),
  requested_role varchar(32),
  created_at timestamp without time zone NOT NULL,
  attached_at timestamp without time zone,
  opened_at timestamp without time zone,
  ended_at timestamp without time zone,
  finished_at timestamp without time zone
);
CREATE INDEX IF NOT EXISTS ix_pc_whole_sessions_live ON pc_whole_sessions (vendor_id, console_id) WHERE state <> 'done';
-- One hand-over per PC at a time; an earlier one may still be locking.
CREATE UNIQUE INDEX IF NOT EXISTS ux_pc_whole_sessions_current ON pc_whole_sessions (console_id) WHERE state IN ('waiting','open');

COMMIT;
