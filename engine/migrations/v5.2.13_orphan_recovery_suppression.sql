-- Durable fail-closed gate for ambiguous CrossTrade closeposition outcomes.
-- A false/timeout/insufficiently verified close must not restart into automatic
-- cancelallorders/counter-market recovery or another account-wide close.
-- Apply after market close and before deploying the selecting/writing code.
SET lock_timeout = '3s';
SET statement_timeout = '30s';

ALTER TABLE live_strategies
    ADD COLUMN IF NOT EXISTS orphan_recovery_suppressed BOOLEAN NOT NULL DEFAULT FALSE;

-- Existing quarantines may have originated from an ambiguous one-shot close
-- before the suppression bit existed. Fail closed for those seats until an
-- operator verifies and clears them with clear_orphan.py.
UPDATE live_strategies
SET orphan_recovery_suppressed = TRUE
WHERE orphan_quarantined_at IS NOT NULL;
