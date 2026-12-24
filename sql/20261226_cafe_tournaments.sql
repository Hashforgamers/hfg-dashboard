-- Cafe-hosted tournaments: walk-in entries, prizes kept apart from entry fees, points format.
-- Run BEFORE deploying hfg-dashboard and hfg-user-onboard (both read the new columns).
-- Additive and safe to run twice. Undo with 20261226_cafe_tournaments_rollback.sql.
BEGIN;

ALTER TABLE events
  ADD COLUMN IF NOT EXISTS prize_source varchar(24) NOT NULL DEFAULT 'cafe',
  ADD COLUMN IF NOT EXISTS sponsor_name varchar(120),
  ADD COLUMN IF NOT EXISTS sponsors jsonb NOT NULL DEFAULT '[]'::jsonb,
  ADD COLUMN IF NOT EXISTS prize_breakdown jsonb NOT NULL DEFAULT '[]'::jsonb,
  ADD COLUMN IF NOT EXISTS payment_mode varchar(24) NOT NULL DEFAULT 'online',
  ADD COLUMN IF NOT EXISTS fee_prize_ack_at timestamptz,
  ADD COLUMN IF NOT EXISTS cancel_reason text,
  ADD COLUMN IF NOT EXISTS canceled_at timestamptz;

-- Walk-in teams are added by staff, so they have no Hash account behind them.
ALTER TABLE teams ALTER COLUMN created_by_user DROP NOT NULL;
ALTER TABLE teams ADD COLUMN IF NOT EXISTS guest_players jsonb NOT NULL DEFAULT '[]'::jsonb;

-- A team name only has to be unique inside its tournament. The old rule made it unique across
-- every tournament ever hosted, so "Team Alpha" could play once. The new index cannot fail on
-- existing rows because the old rule was stricter.
CREATE UNIQUE INDEX IF NOT EXISTS uq_team_event_team_name ON teams (event_id, team_name);
ALTER TABLE teams DROP CONSTRAINT IF EXISTS teams_team_name_key;

ALTER TABLE registrations
  ADD COLUMN IF NOT EXISTS source varchar(16) NOT NULL DEFAULT 'online',
  ADD COLUMN IF NOT EXISTS points numeric(10,2),
  ADD COLUMN IF NOT EXISTS payment_reference varchar(80),
  ADD COLUMN IF NOT EXISTS canceled_at timestamptz;

-- The two backends describe this table differently (submitted_at / published_at). Keep both.
CREATE TABLE IF NOT EXISTS provisional_results (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  event_id uuid NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  team_id uuid NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  proposed_rank integer NOT NULL,
  submitted_by_vendor bigint NOT NULL
);
ALTER TABLE provisional_results
  ADD COLUMN IF NOT EXISTS submitted_at timestamptz NOT NULL DEFAULT now(),
  ADD COLUMN IF NOT EXISTS published_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE provisional_results
  ALTER COLUMN submitted_at SET DEFAULT now(),
  ALTER COLUMN published_at SET DEFAULT now();
CREATE INDEX IF NOT EXISTS ix_provisional_results_event ON provisional_results (event_id);

CREATE INDEX IF NOT EXISTS ix_registrations_event_status ON registrations (event_id, status);
-- One gateway payment can only ever confirm one entry.
CREATE UNIQUE INDEX IF NOT EXISTS uq_registrations_payment_reference
  ON registrations (payment_reference) WHERE payment_reference IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_events_public_start ON events (start_at) WHERE visibility;

COMMIT;
