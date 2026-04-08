-- V5.1.4: Archive single-TF non-1m winners and clear corrupted optimizer state
--
-- Context: Single-TF strategies with base_timeframe != "1m" had misaligned
-- signal/data arrays in the backtester (Known Bug #34). All scores for these
-- configurations are invalid. This migration:
--   1. Archives affected winners (status -> 'archived')
--   2. Deletes optimizer state for affected strategy types (forces re-exploration)
--
-- Safe to run: archived winners are excluded from leaderboards and refinement.
-- Optimizer state will rebuild naturally as workers explore.

BEGIN;

-- 1. Count affected winners (for verification)
SELECT 'BEFORE: affected winners' as label,
       COUNT(*) as count,
       strategy_type_id,
       base_timeframe
FROM winners
WHERE base_timeframe != '1m'
  AND strategy_type_id NOT IN ('trend_mtf')  -- MTF strategies are NOT affected
  AND status != 'archived'
GROUP BY strategy_type_id, base_timeframe
ORDER BY count DESC;

-- 2. Archive affected winners
UPDATE winners
SET status = 'archived'
WHERE base_timeframe != '1m'
  AND strategy_type_id NOT IN ('trend_mtf')
  AND status != 'archived';

-- 3. Delete optimizer state for ALL affected strategy types
-- The Bayesian models were trained on a mix of correct (1m) and incorrect
-- (non-1m) observations. Clearing forces clean re-exploration.
-- NOTE: Only delete for strategy types that CAN explore non-1m timeframes.
-- trend_mtf is excluded (it's not affected by this bug).
DELETE FROM optimizer_state
WHERE strategy_type_id IN (
    'trend', 'micro_scalp', 'session_momentum', 'keltner', 'donchian',
    'bb_fade', 'bb_squeeze', 'vwap_bands', 'orb', 'mean_reversion',
    'value_area', 'stoch_pop', 'grid_scalp', 'rsi_bounce'
);

-- 4. Verify
SELECT 'AFTER: remaining non-1m non-archived winners' as label,
       COUNT(*) as count
FROM winners
WHERE base_timeframe != '1m'
  AND strategy_type_id NOT IN ('trend_mtf')
  AND status != 'archived';

SELECT 'AFTER: optimizer_state rows for affected strategies' as label,
       COUNT(*) as count
FROM optimizer_state
WHERE strategy_type_id IN (
    'trend', 'micro_scalp', 'session_momentum', 'keltner', 'donchian',
    'bb_fade', 'bb_squeeze', 'vwap_bands', 'orb', 'mean_reversion',
    'value_area', 'stoch_pop', 'grid_scalp', 'rsi_bounce'
);

COMMIT;
