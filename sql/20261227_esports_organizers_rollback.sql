-- Undo 20261227_esports_organizers.sql. Deploy the previous backends first.
-- This DELETES every organizer account and organizer tournament. Cafe tournaments are not touched.
BEGIN;
DROP TABLE IF EXISTS tournament_announcements, tournament_lobby_results, tournament_lobbies, tournament_stage_entries,
  tournament_stages, organizer_activity;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
             AND table_name = 'events' AND column_name = 'organizer_id') THEN
    DELETE FROM events WHERE organizer_id IS NOT NULL;
  END IF;
END $$;
ALTER TABLE winners DROP COLUMN IF EXISTS prize_paid_at, DROP COLUMN IF EXISTS prize_reference,
  DROP COLUMN IF EXISTS prize_confirmed_at;
ALTER TABLE tournament_matches DROP COLUMN IF EXISTS room_id, DROP COLUMN IF EXISTS room_password,
  DROP COLUMN IF EXISTS room_released_at;
ALTER TABLE events DROP CONSTRAINT IF EXISTS ck_events_one_host;
ALTER TABLE events DROP COLUMN IF EXISTS organizer_id, DROP COLUMN IF EXISTS venue_type, DROP COLUMN IF EXISTS venue,
  DROP COLUMN IF EXISTS stream_url, DROP COLUMN IF EXISTS discord_url, DROP COLUMN IF EXISTS entry_approval,
  DROP COLUMN IF EXISTS points_system;
ALTER TABLE events ALTER COLUMN vendor_id SET NOT NULL;
ALTER TABLE provisional_results ALTER COLUMN submitted_by_vendor SET NOT NULL;
DROP TABLE IF EXISTS organizer_login_codes, organizer_members, organizers;
COMMIT;
