-- How a cafe charges extra controllers per console type. Additive and nullable:
-- NULL / 'per_session' = one charge per session (today's behaviour); 'per_hour' =
-- the tiered price per hour of the session, billed in 30-minute blocks.
ALTER TABLE controller_pricing_rules ADD COLUMN IF NOT EXISTS charge_mode varchar(16) DEFAULT 'per_session';
ALTER TABLE controller_pricing_rules DROP CONSTRAINT IF EXISTS controller_pricing_rules_charge_mode;
ALTER TABLE controller_pricing_rules ADD CONSTRAINT controller_pricing_rules_charge_mode
  CHECK (charge_mode IS NULL OR charge_mode IN ('per_session','per_hour'));
