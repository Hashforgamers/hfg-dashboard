-- Monthly/quarterly/yearly auto-debit through Razorpay Subscriptions. Safe to rerun.
BEGIN;
CREATE TABLE IF NOT EXISTS subscription_gateway_plans (
 key VARCHAR(160) PRIMARY KEY,
 plan_id VARCHAR(64) NOT NULL UNIQUE,
 billing_cycle VARCHAR(16) NOT NULL,
 amount_paise BIGINT NOT NULL,
 created_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS subscription_mandates (
 id VARCHAR(36) PRIMARY KEY,
 vendor_id INTEGER NOT NULL REFERENCES vendors(id),
 checkout_id VARCHAR(36) NOT NULL UNIQUE REFERENCES subscription_checkouts(id),
 subscription_id INTEGER REFERENCES subscriptions(id),
 gateway_subscription_id VARCHAR(64) NOT NULL UNIQUE,
 gateway_plan_id VARCHAR(64) NOT NULL,
 kind VARCHAR(16) NOT NULL,
 status VARCHAR(24) NOT NULL DEFAULT 'created',
 billing_cycle VARCHAR(16) NOT NULL,
 amount_paise BIGINT NOT NULL,
 upfront_paise BIGINT NOT NULL DEFAULT 0,
 upfront_applied BOOLEAN NOT NULL DEFAULT FALSE,
 terms JSON NOT NULL,
 start_at TIMESTAMPTZ,
 current_start TIMESTAMPTZ,
 current_end TIMESTAMPTZ,
 charge_at TIMESTAMPTZ,
 paid_count INTEGER NOT NULL DEFAULT 0,
 payment_method VARCHAR(24),
 short_url VARCHAR(255),
 last_error VARCHAR(255),
 authorized_at TIMESTAMPTZ,
 cancelled_at TIMESTAMPTZ,
 created_at TIMESTAMPTZ NOT NULL,
 updated_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_subscription_mandates_vendor_id ON subscription_mandates(vendor_id);
CREATE INDEX IF NOT EXISTS ix_subscription_mandates_status ON subscription_mandates(status);
COMMIT;
