-- Cafe-managed gamer accounts (kids without phone/email) and kiosk sign-in attempts.
-- Apply before deploying the managed-accounts code. Safe to re-run.
BEGIN;

CREATE TABLE IF NOT EXISTS cafe_managed_accounts (
    user_id INTEGER PRIMARY KEY,
    vendor_id INTEGER NOT NULL,
    username VARCHAR(24) NOT NULL,
    username_key VARCHAR(24) NOT NULL,
    display_name VARCHAR(80) NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    must_change_password BOOLEAN NOT NULL DEFAULT false,
    password_changed_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    is_minor BOOLEAN NOT NULL DEFAULT true,
    guardian_name VARCHAR(120),
    guardian_phone VARCHAR(20),
    notes VARCHAR(500),
    status VARCHAR(16) NOT NULL DEFAULT 'active',
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TIMESTAMP WITHOUT TIME ZONE,
    last_login_at TIMESTAMP WITHOUT TIME ZONE,
    created_by_id VARCHAR(80) NOT NULL,
    created_by_name VARCHAR(120) NOT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    CONSTRAINT uq_cafe_managed_username UNIQUE (vendor_id, username_key),
    CONSTRAINT ck_cafe_managed_status CHECK (status IN ('active','disabled'))
);
CREATE INDEX IF NOT EXISTS ix_cafe_managed_accounts_vendor_id ON cafe_managed_accounts (vendor_id);

CREATE TABLE IF NOT EXISTS cafe_managed_login_attempts (
    id SERIAL PRIMARY KEY,
    vendor_id INTEGER NOT NULL,
    link_id INTEGER NOT NULL,
    username_key VARCHAR(64) NOT NULL,
    user_id INTEGER,
    success BOOLEAN NOT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_cafe_managed_attempt_user ON cafe_managed_login_attempts (vendor_id, username_key, created_at);
CREATE INDEX IF NOT EXISTS ix_cafe_managed_attempt_link ON cafe_managed_login_attempts (link_id, created_at);

COMMIT;
