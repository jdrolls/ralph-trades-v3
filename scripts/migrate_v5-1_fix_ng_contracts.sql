-- ===============================================================================
-- Ralph Trades V5.1: Fix NG Fractional Contract Sizes
--
-- PROBLEM:
--   NG strategies explore 0.1/0.2/0.5 contracts (= MNG micro), but MNG is not
--   available on Tradovate for Apex accounts. 2,140 of 2,212 NG winners are
--   untradeable. Minimum tradeable NG is 1.0 full contract.
--
-- FIX:
--   1. Archive sub-1.0 NG winners (untradeable)
--   2. Reset NG optimizer state (force fresh Bayesian exploration at 1.0+)
--   3. Keep bandit_weights (strategy-level learning still valid)
--
-- Run: PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -f migrate_v5-1_fix_ng_contracts.sql
-- ===============================================================================

BEGIN;

-- 1. Archive sub-1.0 NG winners (untradeable on Apex/Tradovate)
UPDATE winners SET status = 'archived'
WHERE instrument_id = 'NG.v.0'
  AND (parameters->>'contract_size')::float < 1.0
  AND status != 'archived';

-- 2. Reset NG optimizer state to force fresh exploration at 1.0+ contracts
DELETE FROM optimizer_state WHERE instrument_id = 'NG.v.0';

-- 3. Bandit weights preserved — strategy-level learning is still valid
-- (trend_mtf, micro_scalp, etc. are still the best strategy types for NG)

COMMIT;

-- ===============================================================================
-- Verification
-- ===============================================================================

-- Should be 0 (all fractional NG winners archived)
SELECT 'Remaining fractional NG' AS check,
  COUNT(*) AS count
FROM winners
WHERE instrument_id = 'NG.v.0'
  AND status NOT IN ('archived', 'disqualified')
  AND (parameters->>'contract_size')::float < 1.0;

-- Should be 0 (optimizer state cleared)
SELECT 'NG optimizer states' AS check,
  COUNT(*) AS count
FROM optimizer_state
WHERE instrument_id = 'NG.v.0';

-- Should show remaining active NG winners at 1.0+
SELECT 'Active NG winners at 1.0+' AS check,
  COUNT(*) AS count
FROM winners
WHERE instrument_id = 'NG.v.0'
  AND status NOT IN ('archived', 'disqualified');

-- Bandit weights should still exist
SELECT 'NG bandit arms' AS check,
  COUNT(*) AS count
FROM bandit_weights
WHERE instrument_id = 'NG.v.0';
