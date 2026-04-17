-- Add 'lucid' to prop_farm_accounts.firm CHECK constraint
-- Lucid Trading (LucidFlex) joins as the 5th supported prop firm.
-- Unique: EOD drawdown, NO daily loss limit, 90/10 from dollar one, $0 activation.

BEGIN;

ALTER TABLE prop_farm_accounts
    DROP CONSTRAINT IF EXISTS prop_farm_accounts_firm_check;

ALTER TABLE prop_farm_accounts
    ADD CONSTRAINT prop_farm_accounts_firm_check
    CHECK (firm IN ('apex', 'tradeify', 'mffu', 'bulenox', 'lucid'));

COMMIT;
