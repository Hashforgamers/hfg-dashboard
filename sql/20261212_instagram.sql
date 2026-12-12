-- Instagram for cafes: one connected professional account per cafe. Safe to rerun.
BEGIN;
CREATE TABLE IF NOT EXISTS instagram_accounts (
 vendor_id INTEGER PRIMARY KEY REFERENCES vendors(id),
 ig_user_id VARCHAR(64) NOT NULL,
 username VARCHAR(64),
 token_encrypted TEXT NOT NULL,
 token_expires_at TIMESTAMPTZ NOT NULL,
 token_refreshed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 scopes TEXT NOT NULL DEFAULT '',
 connected_by VARCHAR(80) NOT NULL,
 connected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 last_error VARCHAR(255)
);
-- One Instagram account belongs to one cafe at a time.
CREATE UNIQUE INDEX IF NOT EXISTS ux_instagram_accounts_ig_user ON instagram_accounts(ig_user_id);

CREATE TABLE IF NOT EXISTS instagram_posts (
 id VARCHAR(36) PRIMARY KEY,
 vendor_id INTEGER NOT NULL REFERENCES vendors(id),
 kind VARCHAR(16) NOT NULL,
 caption TEXT NOT NULL DEFAULT '',
 container_id VARCHAR(64) NOT NULL,
 status VARCHAR(16) NOT NULL DEFAULT 'processing',
 media_id VARCHAR(64),
 permalink VARCHAR(255),
 error VARCHAR(255),
 created_by VARCHAR(80) NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_instagram_posts_vendor ON instagram_posts(vendor_id, created_at DESC);
COMMIT;
