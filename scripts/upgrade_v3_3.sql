-- Ralph Trades V3.3 Upgrade Script
-- 1. Updates Schema (GlobalStat)
-- 2. Clears all learning data (Runs, Winners, Bandit, Optimizer) to start fresh with new robust engine.

BEGIN;

-- 1. Create Global Stats Table if it doesn't exist
CREATE TABLE IF NOT EXISTS global_stats (
    key VARCHAR PRIMARY KEY,
    value_int INTEGER,
    value_float FLOAT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 2. Clear Data
TRUNCATE TABLE runs CASCADE;
TRUNCATE TABLE winners CASCADE;
TRUNCATE TABLE bandit_weights CASCADE;
TRUNCATE TABLE optimizer_state CASCADE;
TRUNCATE TABLE space_exhaustion CASCADE;
TRUNCATE TABLE regime_history CASCADE;
TRUNCATE TABLE global_stats CASCADE;

-- 3. Initialize Global Counter
INSERT INTO global_stats (key, value_int) VALUES ('total_trials', 0)
ON CONFLICT (key) DO UPDATE SET value_int = 0;

COMMIT;
