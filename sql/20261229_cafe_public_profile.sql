-- What a cafe tells gamers about itself: a short text and its social accounts.
-- Written by hfg-dashboard, read by hfg-onboard for the website and the Hash app.
-- Additive and safe to run twice. Both services work without it: the texts and links are just missing.
CREATE TABLE IF NOT EXISTS cafe_public_profiles (
  vendor_id integer PRIMARY KEY REFERENCES vendors(id) ON DELETE CASCADE,
  about varchar(400) NOT NULL DEFAULT '',
  social_links jsonb NOT NULL DEFAULT '{}'::jsonb,  -- {"instagram": "https://www.instagram.com/<name>", ...}
  updated_at timestamptz NOT NULL DEFAULT now()
);
