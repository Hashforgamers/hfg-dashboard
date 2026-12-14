-- Instagram posts publish in steps polled by the dashboard (no long request). Safe to rerun.
BEGIN;
ALTER TABLE instagram_posts ALTER COLUMN container_id DROP NOT NULL;
ALTER TABLE instagram_posts ADD COLUMN IF NOT EXISTS media_urls JSONB;
COMMIT;
