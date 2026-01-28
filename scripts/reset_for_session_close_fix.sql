-- Ralph V3.6 Fresh Start Migration
-- 
-- REASON: Session close bug fix (4:59 PM ET rule was not implemented)
-- DATE: 2026-01-28
-- 
-- This script TRUNCATES all learning data to start fresh after
-- fixing the backtester to enforce Apex Trader Funding's 4:59 PM ET
-- session close requirement.
--
-- WHAT'S BEING RESET:
-- - runs: All backtest results (invalid without session close)
-- - winners: All discovered strategies (relied on overnight holds)
-- - bandit_weights: Thompson Sampling priors (learned from wrong rewards)
-- - optimizer_states: Bayesian optimizer history (same issue)
-- - regime_history: Regime detections (not affected but clearing for clean slate)
--
-- WHAT'S PRESERVED:
-- - instruments: Instrument definitions
-- - strategy_types: Strategy type definitions
-- - regimes: Regime definitions
-- - global_stats: Will be reset to 0 separately

-- Start transaction
BEGIN;

-- 1. Clear all runs (this cascades to related data)
TRUNCATE TABLE runs CASCADE;
SELECT 'Truncated runs table' as status;

-- 2. Clear all winners
TRUNCATE TABLE winners CASCADE;
SELECT 'Truncated winners table' as status;

-- 3. Clear bandit weights (Thompson Sampling priors)
TRUNCATE TABLE bandit_weights CASCADE;
SELECT 'Truncated bandit_weights table' as status;

-- 4. Clear optimizer states (Bayesian optimizer history)
TRUNCATE TABLE optimizer_states CASCADE;
SELECT 'Truncated optimizer_states table' as status;

-- 5. Clear regime history
TRUNCATE TABLE regime_history CASCADE;
SELECT 'Truncated regime_history table' as status;

-- 6. Reset global stats
UPDATE global_stats SET value_int = 0 WHERE key = 'total_trials';
UPDATE global_stats SET value_float = 0.0 WHERE value_float IS NOT NULL;
SELECT 'Reset global_stats' as status;

-- 7. Log the reset
INSERT INTO global_stats (key, value_text) 
VALUES ('last_reset', 'V3.6 Session Close Fix - 2026-01-28')
ON CONFLICT (key) DO UPDATE SET value_text = 'V3.6 Session Close Fix - 2026-01-28';

COMMIT;

SELECT 'Fresh start complete. Ready for V3.6 discovery with 4:59 PM session close.' as result;
