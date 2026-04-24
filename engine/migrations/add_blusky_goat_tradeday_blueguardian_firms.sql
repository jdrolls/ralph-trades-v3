-- Migration: extend prop_farm_accounts.firm CHECK to include 4 new firms
-- Date: 2026-04-23
-- Context: firm expansion research added BluSky (✅ SCALE-TO), Goat Funded Futures,
--          Trade Day, Blue Guardian (all ⚠️ CONDITIONAL) to the scoring system.
-- Scoring is additive — no other schema changes needed.

BEGIN;

ALTER TABLE prop_farm_accounts DROP CONSTRAINT IF EXISTS prop_farm_accounts_firm_check;

ALTER TABLE prop_farm_accounts ADD CONSTRAINT prop_farm_accounts_firm_check
    CHECK (firm IN (
        'apex',
        'tradeify',
        'mffu',
        'bulenox',
        'lucid',
        'blusky',
        'goat',
        'tradeday',
        'blueguardian'
    ));

COMMIT;

-- Verification query:
-- SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
--   WHERE conrelid = 'prop_farm_accounts'::regclass
--     AND conname = 'prop_farm_accounts_firm_check';
