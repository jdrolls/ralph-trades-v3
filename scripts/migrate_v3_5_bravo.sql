-- ═══════════════════════════════════════════════════════════════════════════
-- RALPH TRADES V3.5 - Bravo Migration: Trading Calendar & Frequency
-- ═══════════════════════════════════════════════════════════════════════════
-- Version: 3.5.0
-- Created: 2026-01-25
-- Branch: feature/3.5-bravo-scoring
-- Purpose: Add tradeable days tracking for accurate phase scoring
-- 
-- This migration adds columns to track:
-- 1. tradeable_days_in_backtest - Calendar days market was open during backtest
-- 2. trades_per_tradeable_day - Trade frequency normalized to open market days
-- 3. Phase-specific tradeable day metrics for accurate time-to-pass estimates
--
-- KEY INSIGHT:
-- A strategy that only trades once per week looks fast when measured by
-- "days with trades" but actually takes 5x longer in calendar time.
-- Tradeable days = days market was open (even if strategy didn't trade)
-- ═══════════════════════════════════════════════════════════════════════════

BEGIN;

-- ═══════════════════════════════════════════════════════════════════════════
-- RUNS TABLE: Add trading frequency metrics
-- ═══════════════════════════════════════════════════════════════════════════

-- Total tradeable days during the backtest period
ALTER TABLE runs ADD COLUMN IF NOT EXISTS tradeable_days_in_backtest INTEGER;

-- Trades per tradeable day (normalized frequency metric)
-- Formula: total_trades / tradeable_days_in_backtest
-- A value of 1.0 means roughly one trade per open market day
-- A value of 0.2 means roughly one trade per week
ALTER TABLE runs ADD COLUMN IF NOT EXISTS trades_per_tradeable_day DOUBLE PRECISION;

-- Phase-specific tradeable day averages
-- These replace the misleading "days with trades" metrics
ALTER TABLE runs ADD COLUMN IF NOT EXISTS apex_phase1_tradeable_days DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS apex_phase2_tradeable_days DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS apex_phase3_tradeable_days DOUBLE PRECISION;

-- Phase scores (0-100) that incorporate frequency penalties
-- Phase 1 (Sprint): Pass rate + speed bonus (fewer tradeable days = higher score)
-- Phase 2 (PA Builder): Pass rate + consistency + efficiency  
-- Phase 3 (Income): Long-term survival + mini-cycles + consistency
ALTER TABLE runs ADD COLUMN IF NOT EXISTS phase1_score DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS phase2_score DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS phase3_score DOUBLE PRECISION;

-- Combined apex potential score (sum of all phase scores, 0-300 range)
-- Replaces apex_potential_score which was just phase PRs summed
ALTER TABLE runs ADD COLUMN IF NOT EXISTS apex_potential_score DOUBLE PRECISION;

-- ═══════════════════════════════════════════════════════════════════════════
-- WINNERS TABLE: Add phase scores
-- ═══════════════════════════════════════════════════════════════════════════

ALTER TABLE winners ADD COLUMN IF NOT EXISTS phase1_score DOUBLE PRECISION;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS phase2_score DOUBLE PRECISION;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS phase3_score DOUBLE PRECISION;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS apex_potential_score DOUBLE PRECISION;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS trades_per_tradeable_day DOUBLE PRECISION;

-- ═══════════════════════════════════════════════════════════════════════════
-- INDEXES: For frequency-based filtering and sorting
-- ═══════════════════════════════════════════════════════════════════════════

-- Index for frequency filtering (exclude low-frequency strategies)
CREATE INDEX IF NOT EXISTS idx_runs_trades_per_tradeable_day 
ON runs(trades_per_tradeable_day DESC NULLS LAST);

-- Index for phase score sorting
CREATE INDEX IF NOT EXISTS idx_runs_phase1_score
ON runs(phase1_score DESC NULLS LAST) WHERE phase1_score IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_runs_phase2_score
ON runs(phase2_score DESC NULLS LAST) WHERE phase2_score IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_runs_phase3_score
ON runs(phase3_score DESC NULLS LAST) WHERE phase3_score IS NOT NULL;

-- Composite index for apex potential (the combined score)
CREATE INDEX IF NOT EXISTS idx_runs_apex_potential
ON runs(apex_potential_score DESC NULLS LAST) WHERE apex_potential_score IS NOT NULL;

-- Winners indexes
CREATE INDEX IF NOT EXISTS idx_winners_apex_potential
ON winners(apex_potential_score DESC NULLS LAST) WHERE apex_potential_score IS NOT NULL;

-- ═══════════════════════════════════════════════════════════════════════════
-- VIEWS: Enhanced leaderboard with frequency awareness
-- ═══════════════════════════════════════════════════════════════════════════

-- Drop existing view if it exists (to recreate with new columns)
DROP VIEW IF EXISTS apex_leaderboard;

-- Enhanced Apex leaderboard with phase scores and frequency
CREATE VIEW apex_leaderboard AS
SELECT 
    w.id,
    w.strategy_type_id,
    w.instrument_id,
    w.apex_phase,
    w.apex_pass_rate,
    w.apex_contracts,
    w.apex_avg_days,
    w.phase1_score,
    w.phase2_score,
    w.phase3_score,
    w.apex_potential_score,
    w.trades_per_tradeable_day,
    w.sharpe_ratio,
    w.deflated_sharpe,
    w.net_profit,
    w.created_at,
    r.parameters
FROM winners w
JOIN runs r ON w.run_id = r.id
WHERE w.apex_potential_score > 150  -- Require decent combined score
  AND w.trades_per_tradeable_day >= 0.3  -- Exclude very low frequency (< 1.5x per week)
ORDER BY w.apex_potential_score DESC;

-- View for strategies by trade frequency category
CREATE OR REPLACE VIEW frequency_distribution AS
SELECT 
    CASE 
        WHEN trades_per_tradeable_day >= 2.0 THEN 'high_frequency'
        WHEN trades_per_tradeable_day >= 1.0 THEN 'daily'
        WHEN trades_per_tradeable_day >= 0.5 THEN 'every_other_day'
        WHEN trades_per_tradeable_day >= 0.2 THEN 'weekly'
        ELSE 'very_low_frequency'
    END as frequency_category,
    COUNT(*) as run_count,
    AVG(phase1_score) as avg_phase1_score,
    AVG(phase2_score) as avg_phase2_score,
    AVG(phase3_score) as avg_phase3_score,
    AVG(apex_potential_score) as avg_apex_score
FROM runs
WHERE trades_per_tradeable_day IS NOT NULL
GROUP BY frequency_category
ORDER BY avg_apex_score DESC;

-- ═══════════════════════════════════════════════════════════════════════════
-- COMMENTS: Documentation for the new columns
-- ═══════════════════════════════════════════════════════════════════════════

COMMENT ON COLUMN runs.tradeable_days_in_backtest IS 
    'Number of days market was open during backtest period (excludes weekends, CME holidays)';

COMMENT ON COLUMN runs.trades_per_tradeable_day IS 
    'Average trades per open market day. 1.0 = daily, 0.2 = weekly, 5.0 = multiple per day';

COMMENT ON COLUMN runs.phase1_score IS 
    'Phase 1 (Sprint) score 0-100. Pass rate (80%) + speed bonus (20%). Higher = faster to pass.';

COMMENT ON COLUMN runs.phase2_score IS 
    'Phase 2 (PA Builder) score 0-100. Pass rate (70%) + consistency (20%) + efficiency (10%).';

COMMENT ON COLUMN runs.phase3_score IS 
    'Phase 3 (Income) score 0-100. Survival rate (60%) + mini-cycles (30%) + consistency (10%).';

COMMENT ON COLUMN runs.apex_potential_score IS 
    'Combined potential 0-300. Sum of phase1_score + phase2_score + phase3_score. Higher = better overall.';

COMMIT;

-- ═══════════════════════════════════════════════════════════════════════════
-- VERIFICATION
-- ═══════════════════════════════════════════════════════════════════════════

-- Verify columns were added to runs
SELECT column_name, data_type 
FROM information_schema.columns 
WHERE table_name = 'runs' 
  AND (column_name LIKE 'tradeable%' 
       OR column_name LIKE 'trades_per%' 
       OR column_name LIKE 'phase%_score'
       OR column_name = 'apex_potential_score')
ORDER BY column_name;

-- Verify columns were added to winners
SELECT column_name, data_type 
FROM information_schema.columns 
WHERE table_name = 'winners' 
  AND (column_name LIKE 'phase%_score' 
       OR column_name LIKE 'trades_per%'
       OR column_name = 'apex_potential_score')
ORDER BY column_name;

-- Check indexes
SELECT indexname, indexdef
FROM pg_indexes
WHERE tablename = 'runs' 
  AND (indexname LIKE '%phase%' OR indexname LIKE '%tradeable%' OR indexname LIKE '%frequency%')
ORDER BY indexname;
