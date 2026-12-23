-- Sales discounts: a % off or a fixed plan price for one cafe, for a number of payments. Safe to rerun.
BEGIN;
CREATE TABLE IF NOT EXISTS subscription_discounts (
 id VARCHAR(36) PRIMARY KEY,
 vendor_id INTEGER NOT NULL REFERENCES vendors(id) ON DELETE CASCADE,
 kind VARCHAR(8) NOT NULL CHECK (kind IN ('percent','fixed')),
 percent NUMERIC(5,2),
 price_paise BIGINT,
 package_code VARCHAR(80),
 billing_cycle VARCHAR(16),
 payments INTEGER CHECK (payments IS NULL OR payments > 0),
 used_payments INTEGER NOT NULL DEFAULT 0,
 active BOOLEAN NOT NULL DEFAULT TRUE,
 reason VARCHAR(300) NOT NULL,
 created_by VARCHAR(120) NOT NULL,
 created_at TIMESTAMPTZ NOT NULL,
 ended_by VARCHAR(120),
 ended_at TIMESTAMPTZ,
 CHECK ((kind='percent' AND percent > 0 AND percent < 100) OR (kind='fixed' AND price_paise >= 100 AND package_code IS NOT NULL AND billing_cycle IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS ix_subscription_discounts_vendor_id ON subscription_discounts(vendor_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_subscription_discounts_active ON subscription_discounts(vendor_id) WHERE active;
COMMIT;
