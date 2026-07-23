-- Issue #405 (epic #1224 child A): persist the PA sim's consistency violation
-- rate so funded-seat rankings are auditable (score_version 6+).
-- Additive only; existing rows keep NULL until re-scored under version 6.
ALTER TABLE winner_firm_scores
    ADD COLUMN IF NOT EXISTS pa_consistency_violation_rate FLOAT;

COMMENT ON COLUMN winner_firm_scores.pa_consistency_violation_rate IS
    'Rate of payout-cycle attempts that violated the firm pa_consistency_threshold in the PA sim (issue #405). NULL = scored before version 6.';
