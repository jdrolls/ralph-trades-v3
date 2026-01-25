-- Ralph Trades V3.4 - Continuous Scoring Migration
-- Adds per-phase scores, DSR confidence, and optimization score columns
-- Run this on the VPS: psql -U ralph -d ralph -f upgrade_v3_4.sql

BEGIN;

-- Add phase score columns to runs table
ALTER TABLE runs ADD COLUMN IF NOT EXISTS phase1_score DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS phase2_score DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS phase3_score DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS optimization_score DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS dsr_confidence DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS phase_weights JSONB;

-- Add consistency margin tracking (needed for accurate Phase 2/3 scoring)
ALTER TABLE runs ADD COLUMN IF NOT EXISTS apex_phase2_consistency_margin DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS apex_phase3_consistency_margin DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS apex_phase3_mini_cycles DOUBLE PRECISION;

-- Create indexes for leaderboard queries
CREATE INDEX IF NOT EXISTS idx_runs_phase1_score ON runs(phase1_score DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS idx_runs_phase2_score ON runs(phase2_score DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS idx_runs_phase3_score ON runs(phase3_score DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS idx_runs_optimization_score ON runs(optimization_score DESC NULLS LAST);

-- Create Phase 1 Leaderboard View
CREATE OR REPLACE VIEW phase1_leaderboard AS
SELECT 
    r.id,
    r.strategy_type_id,
    r.instrument_id,
    r.parameters,
    r.phase1_score,
    r.sharpe_ratio,
    r.net_profit,
    r.apex_phase1_pr90,
    r.apex_phase1_avg_days,
    r.run_timestamp,
    RANK() OVER (PARTITION BY r.instrument_id ORDER BY r.phase1_score DESC) as instrument_rank,
    RANK() OVER (ORDER BY r.phase1_score DESC) as global_rank
FROM runs r
WHERE r.phase1_score IS NOT NULL
  AND r.phase1_score > 0;

-- Create Phase 2 Leaderboard View
CREATE OR REPLACE VIEW phase2_leaderboard AS
SELECT 
    r.id,
    r.strategy_type_id,
    r.instrument_id,
    r.parameters,
    r.phase2_score,
    r.sharpe_ratio,
    r.net_profit,
    r.apex_phase2_pr90,
    r.apex_phase2_avg_days,
    r.apex_phase2_consistency_margin,
    r.run_timestamp,
    RANK() OVER (PARTITION BY r.instrument_id ORDER BY r.phase2_score DESC) as instrument_rank,
    RANK() OVER (ORDER BY r.phase2_score DESC) as global_rank
FROM runs r
WHERE r.phase2_score IS NOT NULL
  AND r.phase2_score > 0;

-- Create Phase 3 Leaderboard View
CREATE OR REPLACE VIEW phase3_leaderboard AS
SELECT 
    r.id,
    r.strategy_type_id,
    r.instrument_id,
    r.parameters,
    r.phase3_score,
    r.sharpe_ratio,
    r.net_profit,
    r.apex_phase3_pr365,
    r.apex_phase3_avg_days,
    r.apex_phase3_mini_cycles,
    r.apex_phase3_consistency_margin,
    r.run_timestamp,
    RANK() OVER (PARTITION BY r.instrument_id ORDER BY r.phase3_score DESC) as instrument_rank,
    RANK() OVER (ORDER BY r.phase3_score DESC) as global_rank
FROM runs r
WHERE r.phase3_score IS NOT NULL
  AND r.phase3_score > 0;

-- Create Overall Leaderboard View (weighted by optimization_score)
CREATE OR REPLACE VIEW overall_leaderboard AS
SELECT 
    r.id,
    r.strategy_type_id,
    r.instrument_id,
    r.parameters,
    r.phase1_score,
    r.phase2_score,
    r.phase3_score,
    r.optimization_score,
    r.dsr_confidence,
    r.sharpe_ratio,
    r.net_profit,
    r.run_timestamp,
    RANK() OVER (ORDER BY r.optimization_score DESC) as overall_rank
FROM runs r
WHERE r.optimization_score IS NOT NULL
  AND r.optimization_score > 0;

-- Update existing runs with phase scores (backfill)
-- This calculates approximate scores from existing data
-- Phase 1 Score: pr90 * 80 + speed bonus (simplified: using 20 as default avg_days)
UPDATE runs SET phase1_score = 
    COALESCE(apex_phase1_pr90, 0) * 80 + 
    GREATEST(0, LEAST(20, 30 - COALESCE(apex_phase1_avg_days, 20)))
WHERE phase1_score IS NULL AND apex_phase1_pr90 IS NOT NULL;

-- Phase 2 Score: pr90 * 70 + efficiency bonus
UPDATE runs SET phase2_score = 
    COALESCE(apex_phase2_pr90, 0) * 70 + 
    GREATEST(0, LEAST(10, (30 - COALESCE(apex_phase2_avg_days, 20)) / 3))
WHERE phase2_score IS NULL AND apex_phase2_pr90 IS NOT NULL;

-- Phase 3 Score: pr365 * 60 (no cycle data for existing runs)
UPDATE runs SET phase3_score = 
    COALESCE(apex_phase3_pr365, 0) * 60
WHERE phase3_score IS NULL AND apex_phase3_pr365 IS NOT NULL;

-- Optimization Score: Equal weighted average of phase scores
UPDATE runs SET optimization_score = 
    (COALESCE(phase1_score, 0) * 0.33 + 
     COALESCE(phase2_score, 0) * 0.33 + 
     COALESCE(phase3_score, 0) * 0.34)
WHERE optimization_score IS NULL 
  AND (phase1_score IS NOT NULL OR phase2_score IS NOT NULL OR phase3_score IS NOT NULL);

-- Set default DSR confidence to 1.0 for existing runs (no penalty)
UPDATE runs SET dsr_confidence = 1.0
WHERE dsr_confidence IS NULL;

-- Record migration in global_stats
INSERT INTO global_stats (key, value_int) 
VALUES ('v3.4_migration_complete', 1)
ON CONFLICT (key) DO UPDATE SET value_int = 1;

COMMIT;

-- Verify migration
SELECT 
    COUNT(*) as total_runs,
    COUNT(phase1_score) as with_phase1_score,
    COUNT(phase2_score) as with_phase2_score,
    COUNT(phase3_score) as with_phase3_score,
    COUNT(optimization_score) as with_opt_score,
    ROUND(AVG(optimization_score)::numeric, 2) as avg_opt_score
FROM runs;
