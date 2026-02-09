-- ============================================
-- V3.15 Learning System Migration
-- Run AFTER deploying code changes
-- Run WHILE engine is stopped
-- ============================================
-- 
-- Context:
-- V3.15 changes the slippage model for 5 scalping strategies,
-- rewrites the va strategy signal generator (SMA->VWAP),
-- and adds atr_ratio_threshold to 4 breakout strategies.
-- The old Thompson Sampling weights and GP optimizer states
-- for these strategies are trained on the old execution model
-- and must be reset to avoid poisoning the learning system.
--
-- The 4 breakout strategies (orb, donchian, keltner, bb_squeeze) get
-- a new Bayesian hyperparameter (atr_ratio_threshold), which changes
-- the GP dimension count. Pickled optimizer states with the old
-- dimension count will crash on load — they MUST be deleted.
--
-- What this does:
-- 1. Resets bandit arms for 10 strategies to uniform priors
-- 2. Deletes GP optimizer states for those 10 strategies
-- 3. Does NOT touch the runs table (audit trail preserved)
-- 4. Does NOT touch any other strategy's learning data
--
-- After running this:
-- - Set RALPH_MIN_TRIALS_PER_PAIR=100 (temp, drop to 25 after 24-48h)
-- - The exploration floor will force fresh trials for all affected pairs
-- ============================================

BEGIN;

-- 1. Reset bandit weights to uniform priors (alpha=1, beta=1)
UPDATE bandit_weights
SET alpha = 1.0,
    beta = 1.0,
    total_trials = 0,
    total_wins = 0,
    last_updated = NOW()
WHERE strategy_type_id IN (
    'grid_scalp',   -- slippage fix (was 4 ticks, now 1)
    'rsi_bounce',   -- slippage fix
    'micro_scalp',  -- slippage fix
    'bb_fade',      -- slippage fix
    'vwap_bands',   -- slippage fix
    'va',           -- signal generator rewrite (SMA->VWAP)
    'orb',          -- new atr_ratio_threshold dimension
    'donchian',     -- new atr_ratio_threshold dimension
    'keltner',      -- new atr_ratio_threshold dimension
    'bb_squeeze'    -- new atr_ratio_threshold dimension
);

-- 2. Delete GP optimizer states (forces fresh Gaussian Process models)
DELETE FROM optimizer_states
WHERE strategy_type_id IN (
    'grid_scalp',
    'rsi_bounce',
    'micro_scalp',
    'bb_fade',
    'vwap_bands',
    'va',
    'orb',
    'donchian',
    'keltner',
    'bb_squeeze'
);

-- 3. Verify the reset
SELECT 'bandit_weights' as table_name,
       strategy_type_id,
       alpha, beta, total_trials, total_wins
FROM bandit_weights
WHERE strategy_type_id IN ('grid_scalp','rsi_bounce','micro_scalp','bb_fade','vwap_bands','va','orb','donchian','keltner','bb_squeeze')
ORDER BY strategy_type_id;

SELECT 'optimizer_states' as table_name,
       COUNT(*) as remaining
FROM optimizer_states
WHERE strategy_type_id IN ('grid_scalp','rsi_bounce','micro_scalp','bb_fade','vwap_bands','va','orb','donchian','keltner','bb_squeeze');

COMMIT;
