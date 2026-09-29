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
-- The table has no reliable per-row broker selector. Only the CrossTrade
-- executor starts orphan recovery; on Tradovate this bit does not stop a
-- recovery task, while the existing quarantine already blocks new entries.
UPDATE live_strategies
SET orphan_recovery_suppressed = TRUE
WHERE orphan_quarantined_at IS NOT NULL;

COMMIT;
