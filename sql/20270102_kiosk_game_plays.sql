-- Which games each PC played and when, so a bill can name them. kiosk_pc_activity only keeps
-- what is on right now. One row per stretch of one game; times are UTC.
-- Additive and safe to rerun. Without it bills still show the station, only not the game.
BEGIN;
CREATE TABLE IF NOT EXISTS kiosk_game_plays (
  id bigserial PRIMARY KEY,
  vendor_id integer NOT NULL,
  console_id integer NOT NULL,
  link_id integer NOT NULL,
  game_name varchar(120) NOT NULL,
  started_at timestamp without time zone NOT NULL,
  last_seen_at timestamp without time zone NOT NULL,
  ended_at timestamp without time zone
);
CREATE INDEX IF NOT EXISTS ix_kiosk_game_plays_link ON kiosk_game_plays (link_id, id DESC);
CREATE INDEX IF NOT EXISTS ix_kiosk_game_plays_station ON kiosk_game_plays (vendor_id, console_id, started_at);
COMMIT;
