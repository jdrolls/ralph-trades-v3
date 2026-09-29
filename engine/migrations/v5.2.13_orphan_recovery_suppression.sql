-- Durable fail-closed gate for ambiguous CrossTrade closeposition outcomes.
-- A false/timeout/insufficiently verified close must not restart into automatic
-- cancelallorders/counter-market recovery or another account-wide close.
-- Apply after market close and before deploying the selecting/writing code.
-- Schema and backfill must commit together: a new FALSE default without the
-- backfill would let an old quarantined seat restart into automatic recovery.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';

ALTER TABLE live_strategies
    ADD COLUMN IF NOT EXISTS orphan_recovery_suppressed BOOLEAN NOT NULL DEFAULT FALSE;

-- Existing quarantines may have originated from an ambiguous one-shot close
-- before the suppression bit existed. Fail closed for those seats until an
-- operator verifies and clears them with clear_orphan.py.
-- The table has no explicit per-row broker selector. Suppression also blocks
-- automatic quarantine clearing, so backfilling a legacy Tradovate orphan
-- would strand it after an otherwise successful Tradovate sweep. Require the
-- documented CrossTrade sim-account naming convention for every existing
-- quarantine; an unknown account aborts the transaction for attended review.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM live_strategies ls
        LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
        WHERE ls.orphan_quarantined_at IS NOT NULL
          AND (
              sa.broker_account_name IS NULL
              OR sa.broker_account_name !~* '^Sim(Ralph|CT)'
          )
    ) THEN
        RAISE EXCEPTION 'Unclassified quarantined account: broker-specific suppression backfill requires attended review';
    END IF;
END $$;

UPDATE live_strategies
SET orphan_recovery_suppressed = TRUE
WHERE orphan_quarantined_at IS NOT NULL;

COMMIT;
