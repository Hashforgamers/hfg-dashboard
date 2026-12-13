-- Kid (cafe-managed) PC session dues on the Gamer credit book.
-- One row per kiosk session that left money owed; links it to the kid's
-- monthly_credit_accounts row (created automatically by the dashboard service).
-- Apply before deploying fix/kid-pay-later-credit (hfg-dashboard + hfg-booking). Safe to re-run.
BEGIN;

CREATE TABLE IF NOT EXISTS kid_session_credit_links (
    id SERIAL PRIMARY KEY,
    vendor_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    session_id VARCHAR(36) NOT NULL,
    runtime_id VARCHAR(36),
    account_id INTEGER NOT NULL REFERENCES monthly_credit_accounts(id) ON DELETE CASCADE,
    charge_entry_id INTEGER,
    console_id INTEGER,
    station VARCHAR(80),
    started_at TIMESTAMP WITHOUT TIME ZONE,
    ended_at TIMESTAMP WITHOUT TIME ZONE,
    charged_paise BIGINT NOT NULL DEFAULT 0,
    settled_paise BIGINT NOT NULL DEFAULT 0,
    reversed_paise BIGINT NOT NULL DEFAULT 0,
    status VARCHAR(16) NOT NULL DEFAULT 'open',
    over_limit BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    CONSTRAINT uq_kid_credit_session UNIQUE (vendor_id, session_id),
    CONSTRAINT ck_kid_credit_status CHECK (status IN ('open','settled','reversed'))
);
CREATE INDEX IF NOT EXISTS ix_kid_session_credit_links_vendor_id ON kid_session_credit_links (vendor_id);
CREATE INDEX IF NOT EXISTS ix_kid_session_credit_links_user_id ON kid_session_credit_links (user_id);
CREATE INDEX IF NOT EXISTS ix_kid_session_credit_links_account_id ON kid_session_credit_links (account_id);

-- Backfill: kid sessions already ended with money owed and not settled get a link,
-- a charge on the kid's credit account (created if missing, limit 0) and the
-- outstanding balance raised. Idempotent through uq_kid_credit_session.
INSERT INTO monthly_credit_accounts (vendor_id, user_id, credit_limit, outstanding_amount, billing_cycle_day, grace_days,
                                     is_active, notes, customer_name, phone_number, whatsapp_number, created_at, updated_at)
SELECT DISTINCT ON (p.vendor_id, p.user_id) p.vendor_id, p.user_id, 0, 0, 1, 5, true,
       LEFT('Kid account' || COALESCE(' · guardian ' || m.guardian_name, '') || '. Opened automatically for unpaid PC time.', 255),
       m.display_name, m.guardian_phone, m.guardian_phone, now() AT TIME ZONE 'utc', now() AT TIME ZONE 'utc'
FROM cafe_play_sessions p
JOIN cafe_managed_accounts m ON m.user_id = p.user_id AND m.vendor_id = p.vendor_id
WHERE p.state = 'completed' AND p.settled_at IS NULL AND p.due_amount > 0
ON CONFLICT (vendor_id, user_id) DO NOTHING;

WITH due AS (
    SELECT p.id, p.vendor_id, p.user_id, p.console_id, p.started_at, p.ended_at, p.due_amount, a.id AS account_id
    FROM cafe_play_sessions p
    JOIN cafe_managed_accounts m ON m.user_id = p.user_id AND m.vendor_id = p.vendor_id
    JOIN monthly_credit_accounts a ON a.vendor_id = p.vendor_id AND a.user_id = p.user_id
    WHERE p.state = 'completed' AND p.settled_at IS NULL AND p.due_amount > 0
), linked AS (
    INSERT INTO kid_session_credit_links (vendor_id, user_id, session_id, account_id, console_id, station,
                                          started_at, ended_at, charged_paise, status)
    SELECT vendor_id, user_id, id, account_id, console_id, 'PC ' || console_id, started_at, ended_at, due_amount, 'open'
    FROM due
    ON CONFLICT (vendor_id, session_id) DO NOTHING
    RETURNING id, account_id, session_id, station, started_at, ended_at, charged_paise
), charged AS (
    INSERT INTO monthly_credit_ledgers (account_id, entry_type, amount, description, booked_date, due_date,
                                        source_channel, staff_id, staff_name, created_at)
    SELECT account_id, 'charge', charged_paise / 100.0,
           LEFT('Kid PC session · ' || station || ' · ' ||
                to_char(started_at + interval '5 hours 30 minutes', 'DD Mon FMHH12:MI AM') || '–' ||
                COALESCE(to_char(ended_at + interval '5 hours 30 minutes', 'FMHH12:MI AM'), '—') ||
                ' · ref ' || LEFT(session_id, 8), 255),
           (now() AT TIME ZONE 'utc')::date, (now() AT TIME ZONE 'utc')::date, 'kiosk', 'system', 'Hash (auto)', now() AT TIME ZONE 'utc'
    FROM linked
    RETURNING account_id, amount
)
UPDATE monthly_credit_accounts a
SET outstanding_amount = ROUND((a.outstanding_amount + s.total)::numeric, 2), updated_at = now() AT TIME ZONE 'utc'
FROM (SELECT account_id, SUM(amount) AS total FROM charged GROUP BY account_id) s
WHERE a.id = s.account_id;

UPDATE kid_session_credit_links l
SET over_limit = a.outstanding_amount > a.credit_limit
FROM monthly_credit_accounts a WHERE a.id = l.account_id;

COMMIT;
