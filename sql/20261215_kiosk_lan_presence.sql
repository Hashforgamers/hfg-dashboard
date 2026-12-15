-- LAN heartbeat: kiosks on the same cafe LAN hear each other's beacons and report
-- which PCs they heard (POST /api/kiosk/lan-peers). A PC that is Offline to the
-- server but heard on the LAN is on, just without a working link to the server.
-- Additive and repeatable.
CREATE TABLE IF NOT EXISTS kiosk_pc_lan_presence (
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  seen_at timestamp without time zone NOT NULL,
  seen_by_console_id integer NOT NULL,
  PRIMARY KEY (vendor_id, console_id)
);
