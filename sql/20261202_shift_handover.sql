-- Cash-drawer shifts with handover. Additive only: safe to run before deploying.
-- Run BEFORE deploying the hfg-dashboard-service build that includes this file.
ALTER TABLE cafe_staff_shifts ADD COLUMN IF NOT EXISTS opening_note VARCHAR(500);
ALTER TABLE cafe_staff_shifts ADD COLUMN IF NOT EXISTS closing_note VARCHAR(500);
ALTER TABLE cafe_staff_shifts ADD COLUMN IF NOT EXISTS closed_by_id VARCHAR(80);
ALTER TABLE cafe_staff_shifts ADD COLUMN IF NOT EXISTS closed_by_name VARCHAR(120);
ALTER TABLE cafe_staff_shifts ADD COLUMN IF NOT EXISTS handover_from_shift_id VARCHAR(36);
ALTER TABLE cafe_staff_shifts ADD COLUMN IF NOT EXISTS handover_from_name VARCHAR(120);
ALTER TABLE cafe_staff_shifts ADD COLUMN IF NOT EXISTS handover_to_id VARCHAR(80);
ALTER TABLE cafe_staff_shifts ADD COLUMN IF NOT EXISTS handover_to_name VARCHAR(120);
ALTER TABLE cafe_staff_shifts ADD COLUMN IF NOT EXISTS opening_difference BIGINT;
ALTER TABLE cafe_staff_shifts ADD COLUMN IF NOT EXISTS totals JSON;
CREATE INDEX IF NOT EXISTS ix_cafe_staff_shifts_vendor_open ON cafe_staff_shifts (vendor_id, opened_at DESC);
CREATE INDEX IF NOT EXISTS ix_cafe_wallet_ledger_shift ON cafe_wallet_ledger (shift_id);
