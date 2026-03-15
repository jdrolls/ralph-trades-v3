-- V5.1 Migration: Dual-mode engine (eval + PA)
-- Run this BEFORE deploying V5.1 engine

-- 1. Add mode column to bandit_weights
ALTER TABLE bandit_weights ADD COLUMN IF NOT EXISTS mode VARCHAR(10) DEFAULT 'eval';

-- 2. Add mode column to optimizer_state
ALTER TABLE optimizer_state ADD COLUMN IF NOT EXISTS mode VARCHAR(10) DEFAULT 'eval';

-- 3. Add optimization_mode column to runs
ALTER TABLE runs ADD COLUMN IF NOT EXISTS optimization_mode VARCHAR(10);

-- 4. Add winner_mode column to winners
ALTER TABLE winners ADD COLUMN IF NOT EXISTS winner_mode VARCHAR(10);

-- 5. Fresh start: clear learning state (required for account size change + mode split)
TRUNCATE bandit_weights;
TRUNCATE optimizer_state;

-- 6. Update unique constraints to include mode
-- (eval and PA can have separate bandits for same strategy+instrument)
DROP INDEX IF EXISTS idx_bandit_weights_unique;
DROP INDEX IF EXISTS bandit_weights_strategy_type_id_instrument_id_regime_id_key;
CREATE UNIQUE INDEX idx_bandit_weights_unique
  ON bandit_weights(strategy_type_id, instrument_id, regime_id, mode);

DROP INDEX IF EXISTS idx_optimizer_state_unique;
DROP INDEX IF EXISTS optimizer_state_strategy_type_id_instrument_id_regime_id_key;
CREATE UNIQUE INDEX idx_optimizer_state_unique
  ON optimizer_state(strategy_type_id, instrument_id, regime_id, mode);

-- 7. Index for fast mode filtering on runs
CREATE INDEX IF NOT EXISTS idx_runs_optimization_mode ON runs(optimization_mode);

-- 8. Index for fast mode filtering on winners
CREATE INDEX IF NOT EXISTS idx_winners_winner_mode ON winners(winner_mode);

-- Done!
-- Next: deploy V5.1 engine code, restart all services
