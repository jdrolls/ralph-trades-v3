-- ═══════════════════════════════════════════════════════════════════════════
-- RALPH TRADES V3 - Apex Integration Migration
-- ═══════════════════════════════════════════════════════════════════════════
-- Version: 1.1.0
-- Created: 2026-01-22
-- Purpose: Add Apex Trader Funding evaluation metrics to runs and winners
-- ═══════════════════════════════════════════════════════════════════════════

-- Add Apex columns to runs table
ALTER TABLE runs 
ADD COLUMN IF NOT EXISTS apex_phase1_pr90 REAL,
ADD COLUMN IF NOT EXISTS apex_phase1_contracts REAL,
ADD COLUMN IF NOT EXISTS apex_phase1_avg_days REAL,
ADD COLUMN IF NOT EXISTS apex_phase2_pr90 REAL,
ADD COLUMN IF NOT EXISTS apex_phase2_contracts REAL,
ADD COLUMN IF NOT EXISTS apex_phase2_avg_days REAL,
ADD COLUMN IF NOT EXISTS apex_phase3_pr365 REAL,
ADD COLUMN IF NOT EXISTS apex_phase3_contracts REAL,
ADD COLUMN IF NOT EXISTS apex_phase3_avg_days REAL,
ADD COLUMN IF NOT EXISTS apex_best_phase INTEGER,
ADD COLUMN IF NOT EXISTS apex_best_pr REAL;

-- Add Apex columns to winners table
ALTER TABLE winners
ADD COLUMN IF NOT EXISTS apex_phase INTEGER,
ADD COLUMN IF NOT EXISTS apex_pass_rate REAL,
ADD COLUMN IF NOT EXISTS apex_contracts REAL,
ADD COLUMN IF NOT EXISTS apex_avg_days REAL;

-- Create indexes for Apex queries
CREATE INDEX IF NOT EXISTS idx_runs_apex_best_pr ON runs(apex_best_pr DESC) WHERE apex_best_pr IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_runs_apex_phase1 ON runs(apex_phase1_pr90 DESC) WHERE apex_phase1_pr90 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_runs_apex_phase2 ON runs(apex_phase2_pr90 DESC) WHERE apex_phase2_pr90 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_runs_apex_phase3 ON runs(apex_phase3_pr365 DESC) WHERE apex_phase3_pr365 IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_winners_apex_phase ON winners(apex_phase, apex_pass_rate DESC) WHERE apex_phase IS NOT NULL;

-- Create view for Apex leaderboard
CREATE OR REPLACE VIEW apex_leaderboard AS
SELECT 
    w.id,
    w.strategy_type_id,
    w.instrument_id,
    w.apex_phase,
    w.apex_pass_rate,
    w.apex_contracts,
    w.apex_avg_days,
    w.sharpe_ratio,
    w.deflated_sharpe,
    w.net_profit,
    w.created_at,
    r.parameters
FROM winners w
JOIN runs r ON w.run_id = r.id
WHERE w.apex_pass_rate > 0.50
ORDER BY w.apex_phase, w.apex_pass_rate DESC;

-- Create view for Apex heatmap (Phase 1)
CREATE OR REPLACE VIEW apex_heatmap_phase1 AS
SELECT 
    r.strategy_type_id,
    r.instrument_id,
    COUNT(*) as total_runs,
    COUNT(*) FILTER (WHERE r.apex_phase1_pr90 > 0.50) as apex_winners,
    ROUND(AVG(r.apex_phase1_pr90) * 100, 1) as avg_pr90_pct,
    MAX(r.apex_phase1_pr90) as best_pr90
FROM runs r
WHERE r.apex_phase1_pr90 IS NOT NULL
GROUP BY r.strategy_type_id, r.instrument_id;

-- Create view for Apex heatmap (Phase 2)
CREATE OR REPLACE VIEW apex_heatmap_phase2 AS
SELECT 
    r.strategy_type_id,
    r.instrument_id,
    COUNT(*) as total_runs,
    COUNT(*) FILTER (WHERE r.apex_phase2_pr90 > 0.50) as apex_winners,
    ROUND(AVG(r.apex_phase2_pr90) * 100, 1) as avg_pr90_pct,
    MAX(r.apex_phase2_pr90) as best_pr90
FROM runs r
WHERE r.apex_phase2_pr90 IS NOT NULL
GROUP BY r.strategy_type_id, r.instrument_id;

-- Create view for Apex heatmap (Phase 3)
CREATE OR REPLACE VIEW apex_heatmap_phase3 AS
SELECT 
    r.strategy_type_id,
    r.instrument_id,
    COUNT(*) as total_runs,
    COUNT(*) FILTER (WHERE r.apex_phase3_pr365 > 0.50) as apex_winners,
    ROUND(AVG(r.apex_phase3_pr365) * 100, 1) as avg_pr365_pct,
    MAX(r.apex_phase3_pr365) as best_pr365
FROM runs r
WHERE r.apex_phase3_pr365 IS NOT NULL
GROUP BY r.strategy_type_id, r.instrument_id;

-- Update the existing heatmap_data view to include Apex metrics
DROP VIEW IF EXISTS heatmap_data;
CREATE VIEW heatmap_data AS
SELECT 
    r.strategy_type_id,
    r.instrument_id,
    COUNT(*) as total_runs,
    COUNT(*) FILTER (WHERE r.passed_filter = TRUE) as wins,
    ROUND(100.0 * COUNT(*) FILTER (WHERE r.passed_filter = TRUE) / NULLIF(COUNT(*), 0), 1) as win_rate,
    AVG(r.sharpe_ratio) as avg_sharpe,
    MAX(r.sharpe_ratio) as best_sharpe,
    -- Apex metrics
    ROUND(AVG(r.apex_phase1_pr90) * 100, 1) as avg_apex_phase1_pr,
    ROUND(AVG(r.apex_phase2_pr90) * 100, 1) as avg_apex_phase2_pr,
    ROUND(AVG(r.apex_phase3_pr365) * 100, 1) as avg_apex_phase3_pr,
    COUNT(*) FILTER (WHERE r.apex_best_pr > 0.50) as apex_passable_count
FROM runs r
GROUP BY r.strategy_type_id, r.instrument_id;

-- ═══════════════════════════════════════════════════════════════════════════
-- VERIFICATION QUERIES
-- ═══════════════════════════════════════════════════════════════════════════

-- Verify columns were added
SELECT column_name, data_type 
FROM information_schema.columns 
WHERE table_name = 'runs' AND column_name LIKE 'apex%'
ORDER BY column_name;

SELECT column_name, data_type 
FROM information_schema.columns 
WHERE table_name = 'winners' AND column_name LIKE 'apex%'
ORDER BY column_name;

-- Show current stats
SELECT 
    COUNT(*) as total_runs,
    COUNT(*) FILTER (WHERE apex_best_pr IS NOT NULL) as runs_with_apex,
    COUNT(*) FILTER (WHERE apex_best_pr > 0.50) as apex_passable
FROM runs;
