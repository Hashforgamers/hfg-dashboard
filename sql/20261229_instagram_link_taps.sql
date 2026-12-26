-- Taps on the cafe's own Instagram booking link (dashboard.hashforgamers.com/ig/<cafe>).
-- One row per visitor, per day, per place the link was shared. Safe to rerun.
-- Without this table the Instagram page still works and only hides the tap count.
BEGIN;
CREATE TABLE IF NOT EXISTS instagram_link_taps (
 vendor_id INTEGER NOT NULL REFERENCES vendors(id) ON DELETE CASCADE,
 tapped_on DATE NOT NULL,                 -- India date
 source VARCHAR(16) NOT NULL,             -- bio | story | post | dm
 visitor CHAR(32) NOT NULL,               -- one-way daily hash, never an IP address
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 PRIMARY KEY (vendor_id, tapped_on, source, visitor)
);
COMMIT;
