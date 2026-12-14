-- Meta ads for cafes: an optional Facebook login per cafe for boosting Instagram posts and
-- following campaigns, plus a record of every boost made from the dashboard. Safe to rerun.
BEGIN;
CREATE TABLE IF NOT EXISTS meta_ad_connections (
 vendor_id INTEGER PRIMARY KEY REFERENCES vendors(id),
 fb_user_id VARCHAR(64) NOT NULL,
 fb_user_name VARCHAR(120),
 token_encrypted TEXT NOT NULL,
 token_expires_at TIMESTAMPTZ,            -- NULL: never expires (Login for Business system-user token)
 scopes TEXT NOT NULL DEFAULT '',
 ad_account_id VARCHAR(40),               -- act_<id>
 ad_account_name VARCHAR(120),
 currency VARCHAR(8),
 page_id VARCHAR(40),
 page_name VARCHAR(120),
 ig_user_id VARCHAR(64),
 connected_by VARCHAR(80) NOT NULL,
 connected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 last_error VARCHAR(255)
);

CREATE TABLE IF NOT EXISTS meta_boosts (
 id VARCHAR(36) PRIMARY KEY,              -- the dashboard's client id, so a retry never boosts twice
 vendor_id INTEGER NOT NULL REFERENCES vendors(id),
 media_id VARCHAR(64) NOT NULL,
 goal VARCHAR(16) NOT NULL,
 daily_budget BIGINT NOT NULL,            -- in the ad account's minor units, as Meta takes it
 days INTEGER NOT NULL,
 currency VARCHAR(8),
 audience JSONB,
 caption VARCHAR(200),
 thumbnail VARCHAR(1000),
 permalink VARCHAR(255),
 campaign_id VARCHAR(40),
 adset_id VARCHAR(40),
 creative_id VARCHAR(40),
 ad_id VARCHAR(40),
 status VARCHAR(16) NOT NULL DEFAULT 'creating',
 error VARCHAR(255),
 created_by VARCHAR(80) NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_meta_boosts_vendor ON meta_boosts(vendor_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_meta_boosts_campaign ON meta_boosts(campaign_id);
COMMIT;
