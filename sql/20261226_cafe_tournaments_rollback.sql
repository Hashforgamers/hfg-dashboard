-- Undo 20261226_cafe_tournaments.sql. Redeploy the previous backends FIRST.
-- teams.created_by_user stays nullable while walk-in teams exist, and the old global unique team
-- name is not put back: both would fail on rows created since.
BEGIN;
DROP INDEX IF EXISTS ix_events_public_start;
DROP INDEX IF EXISTS uq_registrations_payment_reference;
DROP INDEX IF EXISTS ix_registrations_event_status;
ALTER TABLE registrations
  DROP COLUMN IF EXISTS source,
  DROP COLUMN IF EXISTS points,
  DROP COLUMN IF EXISTS payment_reference,
  DROP COLUMN IF EXISTS canceled_at;
ALTER TABLE teams DROP COLUMN IF EXISTS guest_players;
ALTER TABLE events
  DROP COLUMN IF EXISTS prize_source,
  DROP COLUMN IF EXISTS sponsor_name,
  DROP COLUMN IF EXISTS sponsors,
  DROP COLUMN IF EXISTS prize_breakdown,
  DROP COLUMN IF EXISTS payment_mode,
  DROP COLUMN IF EXISTS fee_prize_ack_at,
  DROP COLUMN IF EXISTS cancel_reason,
  DROP COLUMN IF EXISTS canceled_at;
COMMIT;
