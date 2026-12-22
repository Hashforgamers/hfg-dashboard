-- New cafe plans: Starter, Growth and Pro. Prices in INR.
-- Run AFTER hfg-dashboard-service is deployed; this is the step that makes the new prices live.
-- Safe to rerun: once the new plans exist nothing is changed, so later edits in super admin are kept.
--
-- Existing cafes: the plans on sale today are marked "legacy". They leave the public price list, but a
-- cafe already on one keeps its price and features and can keep renewing it. No subscription is touched.
BEGIN;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM packages WHERE code IN ('hash_starter','hash_growth','hash_pro')) THEN
    RAISE NOTICE 'The 2027 plans already exist; nothing changed.';
    RETURN;
  END IF;

  UPDATE packages
     SET features = (COALESCE(features::jsonb,'{}'::jsonb) || '{"legacy": true}'::jsonb)::json, updated_at = now()
   WHERE active AND COALESCE((features->>'price_inr')::numeric,0) > 0;

  INSERT INTO packages (code,name,pc_limit,is_custom,active,features) VALUES
  ('hash_starter','Starter',5,false,true,'{
    "plan_version":2,"shared_stations":true,"sort_order":10,"popular":false,
    "tagline":"For small cafes and PS lounges",
    "price_inr":1499,"quarterly_price_inr":3999,"yearly_price_inr":11999,"extra_pc_monthly":149,
    "entitlements":["analytics","food","kiosk","pricing"],
    "plan_features":["Bookings, walk-ins and live station map","PC kiosk lock and PS TV lock","Your own rates, offers and rate cards","Food and drinks billing","Transaction reports","Your cafe listed in the Hash app"]}'),
  ('hash_growth','Growth',15,false,true,'{
    "plan_version":2,"shared_stations":true,"sort_order":20,"popular":true,
    "tagline":"For busy cafes that want regulars",
    "price_inr":2999,"quarterly_price_inr":7499,"yearly_price_inr":23999,"extra_pc_monthly":119,
    "entitlements":["analytics","cafe_wallet","food","kiosk","passes","pricing","staff"],
    "plan_features":["Everything in Starter","Passes and memberships","Cafe wallet top-ups","Staff logins with roles and shifts"]}'),
  ('hash_pro','Pro',40,false,true,'{
    "plan_version":2,"shared_stations":true,"sort_order":30,"popular":false,
    "tagline":"For esports arenas and large cafes",
    "price_inr":5999,"quarterly_price_inr":13999,"yearly_price_inr":41999,"extra_pc_monthly":99,
    "entitlements":["analytics","cafe_wallet","food","insights","kiosk","marketing","passes","pricing","staff","tournaments"],
    "plan_features":["Everything in Growth","Tournaments","Owner analytics and growth coach","Instagram posts, inbox and Meta ads"]}');
END $$;
COMMIT;
