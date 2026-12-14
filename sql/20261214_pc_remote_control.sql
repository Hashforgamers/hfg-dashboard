-- Admin PC control of cafe gaming PCs from hash-dashboard: what each PC is playing right
-- now, full remote desktop sessions (live screen + mouse/keyboard over WebRTC, the server
-- only relays the handshake and keeps the audit trail) and file transfers admin -> PC.
-- Purely additive and repeatable. Needs 20261212_pc_remote_management.sql.
-- Until it runs, the new cafe routes answer 503 and kiosk activity reports are accepted
-- without storing (same pattern as the earlier PC migrations).
BEGIN;

-- Live activity per PC link: idle / launching / playing, the game and the foreground app.
-- One row per link, overwritten on every report (low fill factor keeps updates HOT).
CREATE TABLE IF NOT EXISTS kiosk_pc_activity (
  link_id integer PRIMARY KEY,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  state varchar(16) NOT NULL DEFAULT 'idle',
  game jsonb,
  foreground jsonb,
  game_started_at timestamp without time zone,
  updated_at timestamp without time zone NOT NULL
) WITH (fillfactor = 50);
CREATE INDEX IF NOT EXISTS ix_kiosk_pc_activity_vendor ON kiosk_pc_activity (vendor_id);

-- One row per remote desktop session. This table is the audit log for remote control:
-- who opened it, in which mode, whether they took over a PC with a gamer on it, and how it ended.
CREATE TABLE IF NOT EXISTS pc_remote_sessions (
  id uuid PRIMARY KEY,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  link_id integer NOT NULL,
  mode varchar(10) NOT NULL CHECK (mode IN ('control','view','files')),
  status varchar(12) NOT NULL DEFAULT 'requested'
    CHECK (status IN ('requested','active','ended','refused','expired')),
  requested_by_id varchar(64),
  requested_by varchar(120),
  requested_role varchar(32),
  forced boolean NOT NULL DEFAULT false,
  -- Full access: the kiosk steps aside (no lock screen, session QR or owner PIN; whole Windows desktop).
  unlock_pc boolean NOT NULL DEFAULT false,
  -- Leave the PC unlocked after the session ends (relock with the "Lock PC" action).
  keep_unlocked boolean NOT NULL DEFAULT false,
  created_at timestamp without time zone NOT NULL,
  accepted_at timestamp without time zone,
  last_seen_at timestamp without time zone NOT NULL,
  ended_at timestamp without time zone,
  ended_by varchar(120),
  end_reason varchar(200),
  expires_at timestamp without time zone NOT NULL
);
ALTER TABLE pc_remote_sessions ADD COLUMN IF NOT EXISTS unlock_pc boolean NOT NULL DEFAULT false;
ALTER TABLE pc_remote_sessions ADD COLUMN IF NOT EXISTS keep_unlocked boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS ix_pc_remote_sessions_vendor ON pc_remote_sessions (vendor_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_pc_remote_sessions_open ON pc_remote_sessions (link_id, status)
  WHERE status IN ('requested','active');

-- Files sent from the admin PC to a gaming PC over a remote session's data channel.
-- The bytes never touch the server; this is the record of what was sent where.
CREATE TABLE IF NOT EXISTS pc_file_transfers (
  id uuid PRIMARY KEY,
  session_id uuid NOT NULL,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  link_id integer NOT NULL,
  name varchar(200) NOT NULL,
  size_bytes bigint NOT NULL,
  sha256 varchar(64),
  dest varchar(16) NOT NULL,
  subfolder varchar(120),
  status varchar(12) NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending','receiving','saved','failed','cancelled')),
  bytes_done bigint NOT NULL DEFAULT 0,
  saved_path varchar(300),
  message varchar(300),
  requested_by_id varchar(64),
  requested_by varchar(120),
  created_at timestamp without time zone NOT NULL,
  finished_at timestamp without time zone
);
CREATE INDEX IF NOT EXISTS ix_pc_file_transfers_vendor ON pc_file_transfers (vendor_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_pc_file_transfers_session ON pc_file_transfers (session_id);

COMMIT;
