-- Undoes 20261228_host_platform.sql. It deletes documents, passes, disputes, sponsors and the payment records of
-- hosts, so export tournament_payments first.
BEGIN;
DROP TABLE IF EXISTS tournament_disputes, tournament_passes, tournament_payments, tournament_sponsors,
  organizer_documents, tournament_settings;
DROP INDEX IF EXISTS uq_registrations_entry_token;
ALTER TABLE registrations DROP COLUMN IF EXISTS entry_token, DROP COLUMN IF EXISTS payment_sent_at,
  DROP COLUMN IF EXISTS prize_details;
UPDATE organizer_members SET role = 'referee' WHERE role IN ('gate', 'finance');
ALTER TABLE organizer_members DROP CONSTRAINT IF EXISTS organizer_members_role_check;
ALTER TABLE organizer_members ADD CONSTRAINT organizer_members_role_check CHECK (role IN ('owner', 'manager', 'referee'));
ALTER TABLE organizers
  DROP COLUMN IF EXISTS committee_name, DROP COLUMN IF EXISTS committee_role, DROP COLUMN IF EXISTS committee_email,
  DROP COLUMN IF EXISTS committee_token, DROP COLUMN IF EXISTS committee_asked_at,
  DROP COLUMN IF EXISTS committee_confirmed_at, DROP COLUMN IF EXISTS committee_terms,
  DROP COLUMN IF EXISTS terms, DROP COLUMN IF EXISTS terms_by, DROP COLUMN IF EXISTS terms_at,
  DROP COLUMN IF EXISTS payment_details, DROP COLUMN IF EXISTS payment_set_at, DROP COLUMN IF EXISTS payment_set_by,
  DROP COLUMN IF EXISTS fee_free;
COMMIT;
