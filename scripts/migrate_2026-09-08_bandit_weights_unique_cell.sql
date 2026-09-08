-- migrate_2026-09-08_bandit_weights_unique_cell.sql
-- Issue #1688 — make concurrent bandit-cell increments safe.
--
-- This migration first folds duplicate cells created by the old read/insert path,
-- then installs the unique key required by the dialect-native upsert in main.py.
-- It is transactional and safe to re-run after a successful application.

\set ON_ERROR_STOP on

BEGIN;

-- Close the dedupe-to-constraint window against concurrent plain INSERT writers.
LOCK TABLE bandit_weights IN ACCESS EXCLUSIVE MODE;

-- ORM writers always set mode; 'eval' is the column default, so NULL rows fold into eval.
UPDATE bandit_weights SET mode = 'eval' WHERE mode IS NULL;

DO $$
DECLARE
    duplicate_cell RECORD;
    keep_id INTEGER;
BEGIN
    -- Each duplicate row carries the seeded 1.0/1.0 prior.  Subtract n-1
    -- priors while folding so the merged cell retains one prior, not n priors.
    FOR duplicate_cell IN
        SELECT strategy_type_id, instrument_id, regime_id, mode,
               MIN(id) AS keep_id, COUNT(*) AS row_count
          FROM bandit_weights
         GROUP BY strategy_type_id, instrument_id, regime_id, mode
        HAVING COUNT(*) > 1
    LOOP
        keep_id := duplicate_cell.keep_id;

        -- NULL-safe equality keeps legacy NULL cells in the same duplicate group.
        UPDATE bandit_weights AS keep
           SET total_trials = totals.total_trials,
               total_wins = totals.total_wins,
               alpha = totals.alpha - (duplicate_cell.row_count - 1),
               beta = totals.beta - (duplicate_cell.row_count - 1),
               last_updated = totals.last_updated
          FROM (
              SELECT SUM(total_trials) AS total_trials,
                     SUM(total_wins) AS total_wins,
                     SUM(alpha) AS alpha,
                     SUM(beta) AS beta,
                     MAX(last_updated) AS last_updated
                FROM bandit_weights
               WHERE strategy_type_id IS NOT DISTINCT FROM duplicate_cell.strategy_type_id
                 AND instrument_id IS NOT DISTINCT FROM duplicate_cell.instrument_id
                 AND regime_id IS NOT DISTINCT FROM duplicate_cell.regime_id
                 AND mode IS NOT DISTINCT FROM duplicate_cell.mode
          ) AS totals
         WHERE keep.id = keep_id;

        DELETE FROM bandit_weights
         WHERE strategy_type_id IS NOT DISTINCT FROM duplicate_cell.strategy_type_id
           AND instrument_id IS NOT DISTINCT FROM duplicate_cell.instrument_id
           AND regime_id IS NOT DISTINCT FROM duplicate_cell.regime_id
           AND mode IS NOT DISTINCT FROM duplicate_cell.mode
           AND id <> keep_id;
    END LOOP;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conname = 'uq_bandit_weights_cell'
           AND conrelid = 'bandit_weights'::regclass
    ) THEN
        ALTER TABLE bandit_weights
            ADD CONSTRAINT uq_bandit_weights_cell
            UNIQUE (strategy_type_id, instrument_id, regime_id, mode);
    END IF;

    ALTER TABLE bandit_weights ALTER COLUMN mode SET NOT NULL;
END $$;

COMMIT;
