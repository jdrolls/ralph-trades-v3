-- Migration: V3.4.1 Winner Refinement Phase
-- Created: 2026-01-24
-- Description: Adds refinement tracking and sensitivity metrics

-- ============================================================
-- RUNS TABLE: Track refinement relationships
-- ============================================================

-- Link refinement runs to their parent discovery run
ALTER TABLE runs ADD COLUMN IF NOT EXISTS refinement_parent_id UUID REFERENCES runs(id);

-- Mark runs as refinement vs discovery
ALTER TABLE runs ADD COLUMN IF NOT EXISTS is_refinement BOOLEAN DEFAULT FALSE;

-- Index for finding refinement runs quickly
CREATE INDEX IF NOT EXISTS idx_runs_refinement_parent ON runs(refinement_parent_id) 
    WHERE refinement_parent_id IS NOT NULL;

-- ============================================================
-- WINNERS TABLE: Refinement status and sensitivity metrics
-- ============================================================

-- Parameter sensitivity scores (from refinement analysis)
ALTER TABLE winners ADD COLUMN IF NOT EXISTS sensitivity_scores JSONB;

-- Refinement workflow status
-- Values: pending, in_progress, completed, skipped
ALTER TABLE winners ADD COLUMN IF NOT EXISTS refinement_status VARCHAR(20) DEFAULT 'pending';

-- Link to the best refined version of this winner
ALTER TABLE winners ADD COLUMN IF NOT EXISTS refined_run_id UUID REFERENCES runs(id);

-- How much did refinement improve the score?
ALTER TABLE winners ADD COLUMN IF NOT EXISTS refined_improvement_pct DOUBLE PRECISION;

-- Overall robustness score (0-1, higher = more robust)
ALTER TABLE winners ADD COLUMN IF NOT EXISTS robustness_score DOUBLE PRECISION;

-- Critical parameters that are highly sensitive
ALTER TABLE winners ADD COLUMN IF NOT EXISTS critical_params TEXT[];

-- Index for refinement status queries
CREATE INDEX IF NOT EXISTS idx_winners_refinement_status ON winners(refinement_status);

-- ============================================================
-- VERIFICATION QUERIES
-- ============================================================

-- Verify columns were added:
-- SELECT column_name, data_type 
-- FROM information_schema.columns 
-- WHERE table_name = 'runs' AND column_name IN ('refinement_parent_id', 'is_refinement');

-- SELECT column_name, data_type 
-- FROM information_schema.columns 
-- WHERE table_name = 'winners' AND column_name IN ('sensitivity_scores', 'refinement_status', 'refined_run_id');

-- ============================================================
-- DONE
-- ============================================================
