-- Transactions page: the report reads one cafe's rows by date, and its desk
-- money from the cafe wallet ledger by time. Safe to run more than once; run
-- outside a transaction block because of CONCURRENTLY.
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_transactions_vendor_booking_date_time
    ON transactions (vendor_id, booking_date DESC, booking_time DESC, id DESC);

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_cafe_wallet_ledger_vendor_created
    ON cafe_wallet_ledger (vendor_id, created_at DESC);
