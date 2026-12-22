-- Takes the 2027 plans off sale and puts the earlier plans back on the price list.
-- Cafes that already bought a 2027 plan keep what they paid for.
BEGIN;
UPDATE packages SET features = (features::jsonb - 'legacy')::json, updated_at = now() WHERE features->>'legacy' = 'true';
UPDATE packages SET active = false, updated_at = now() WHERE code IN ('hash_starter','hash_growth','hash_pro');
COMMIT;
