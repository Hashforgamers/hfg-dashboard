-- Team Access: employees get a phone and/or email so two employees with the same name
-- can be told apart. Apply once to the shared database BEFORE deploying
-- hfg-dashboard-service and hash-dashboard with this change.
-- Existing employees keep working with no contact; the dashboard asks for one only
-- when a new employee is added or a contact is edited.
BEGIN;
ALTER TABLE vendor_staff ADD COLUMN IF NOT EXISTS phone VARCHAR(20);
ALTER TABLE vendor_staff ADD COLUMN IF NOT EXISTS email VARCHAR(255);
-- Names no longer have to be unique within a cafe; phone and email do.
ALTER TABLE vendor_staff DROP CONSTRAINT IF EXISTS uq_vendor_staff_name;
CREATE UNIQUE INDEX IF NOT EXISTS uq_vendor_staff_phone
    ON vendor_staff (vendor_id, phone) WHERE phone IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_vendor_staff_email
    ON vendor_staff (vendor_id, lower(email)) WHERE email IS NOT NULL;
COMMIT;
