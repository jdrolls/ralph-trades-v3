-- CrossTrade Migration
-- Adds broker_account_name to sim_accounts for NinjaTrader sim account routing.
-- Existing tradovate_account_id columns are preserved for backward compatibility.

-- Add broker_account_name to sim_accounts (NinjaTrader account name)
ALTER TABLE sim_accounts ADD COLUMN IF NOT EXISTS broker_account_name VARCHAR(100);

-- Backfill: set broker_account_name to the account name if not set
UPDATE sim_accounts SET broker_account_name = name WHERE broker_account_name IS NULL;

-- Insert CrossTrade sim accounts if they don't exist
INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, broker_account_name)
SELECT name, '0', 'sim', TRUE, name
FROM (VALUES
    ('SimRalph-1'),
    ('SimRalph-2'),
    ('SimRalph-3'),
    ('SimRalph-4'),
    ('SimRalph-5')
) AS v(name)
WHERE NOT EXISTS (
    SELECT 1 FROM sim_accounts WHERE sim_accounts.name = v.name
);
