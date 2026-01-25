-- Rollback: V3.4.1 Winner Refinement Phase
-- Use this to undo the V3.4.1 migration if needed

-- ============================================================
-- RUNS TABLE: Remove refinement columns
-- ============================================================

ALTER TABLE runs DROP COLUMN IF EXISTS refinement_parent_id;
ALTER TABLE runs DROP COLUMN IF EXISTS is_refinement;

DROP INDEX IF EXISTS idx_runs_refinement_parent;

-- ============================================================
-- WINNERS TABLE: Remove refinement columns
-- ============================================================

ALTER TABLE winners DROP COLUMN IF EXISTS sensitivity_scores;
ALTER TABLE winners DROP COLUMN IF EXISTS refinement_status;
ALTER TABLE winners DROP COLUMN IF EXISTS refined_run_id;
ALTER TABLE winners DROP COLUMN IF EXISTS refined_improvement_pct;
ALTER TABLE winners DROP COLUMN IF EXISTS robustness_score;
ALTER TABLE winners DROP COLUMN IF EXISTS critical_params;

DROP INDEX IF EXISTS idx_winners_refinement_status;

-- ============================================================
-- DONE
-- ============================================================
