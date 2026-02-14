-- ===============================================================================
-- Ralph Trades V3.16 Migration: Fix Category Leaderboard Performance
--
-- PROBLEM: category_leaderboard view hangs (~12.5s) due to:
--   1. JSONB deep extraction for avg_days (r.raw_results->'apex'->'phase1'->>'avg_days')
--      causes massive TOAST page reads across 1,284 rows
--   2. parameter_ranges JSONB aggregation (8 hardcoded param names, mostly nulls)
--
-- FIX:
--   1. Replace JSONB avg_days extraction with existing regular columns:
--      r.apex_phase1_avg_days, r.apex_phase2_avg_days, r.apex_phase3_avg_days
--   2. Remove parameter_ranges from the view (loaded lazily via API when expanded)
--
-- Run with: PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -f migrate_v3-16_fix_category_perf.sql
-- ===============================================================================

BEGIN;

-- Drop existing views (category_leaderboard depends on category_summary)
DROP VIEW IF EXISTS category_leaderboard CASCADE;
DROP VIEW IF EXISTS category_summary CASCADE;

-- Helper function (keep existing, unchanged)
CREATE OR REPLACE FUNCTION extract_timeframe(params JSONB)
RETURNS TEXT AS $$
BEGIN
  RETURN COALESCE(
    params->>'bar_size',
    params->>'timeframe',
    params->>'period_minutes',
    '1'
  )::TEXT;
END;
$$ LANGUAGE plpgsql IMMUTABLE;

-- ===============================================================================
-- Category Summary View: Aggregates all winners by category
-- V3.16: Uses regular columns instead of JSONB extraction for avg_days
--        Removes parameter_ranges (loaded lazily via API)
-- ===============================================================================

CREATE VIEW category_summary AS
SELECT 
  w.strategy_type_id,
  w.instrument_id,
  COALESCE(w.base_timeframe, extract_timeframe(w.parameters), '1m') AS timeframe,
  
  -- Aggregates
  COUNT(*) AS variant_count,
  COUNT(*) FILTER (WHERE w.refinement_status = 'completed') AS refined_count,
  MAX(r.apex_potential_score) AS best_score,
  AVG(r.apex_potential_score) AS avg_score,
  
  -- Phase 1 aggregates (Sprint - 30 day focus)
  MAX(r.apex_potential_score) AS phase1_score,
  AVG(r.apex_phase1_pr90) * 100 AS phase1_pass_rate,
  AVG(r.apex_phase1_avg_days) AS phase1_avg_days,
  
  -- Phase 2 aggregates (PA Builder - 90 day focus)
  MAX(r.apex_potential_score) * 0.9 AS phase2_score,
  AVG(r.apex_phase2_pr90) * 100 AS phase2_pass_rate,
  AVG(r.apex_phase2_avg_days) AS phase2_avg_days,
  
  -- Phase 3 aggregates (Income - 365 day focus)
  MAX(r.apex_potential_score) * 0.8 AS phase3_score,
  AVG(r.apex_phase3_pr365) * 100 AS phase3_pass_rate,
  AVG(r.apex_phase3_avg_days) AS phase3_avg_days,
  
  -- Best winner ID (for joining)
  (ARRAY_AGG(w.id ORDER BY r.apex_potential_score DESC NULLS LAST))[1] AS best_winner_id,
  
  -- Timestamps
  MIN(w.created_at) AS first_discovered,
  MAX(w.created_at) AS last_discovered

FROM winners w
JOIN runs r ON r.id = w.run_id
WHERE w.status != 'disqualified'
  AND r.apex_potential_score IS NOT NULL
  AND r.apex_potential_score > 0
GROUP BY 
  w.strategy_type_id,
  w.instrument_id,
  COALESCE(w.base_timeframe, extract_timeframe(w.parameters), '1m');

-- ===============================================================================
-- Category Leaderboard View: Full leaderboard with best winner details
-- V3.16: No parameter_ranges (saves expensive JSONB aggregation)
-- ===============================================================================

CREATE VIEW category_leaderboard AS
SELECT 
  -- Category identity
  cs.strategy_type_id,
  cs.instrument_id,
  cs.timeframe,
  
  -- Category key for frontend (unique identifier)
  cs.strategy_type_id || '|' || cs.instrument_id || '|' || cs.timeframe AS category_key,
  
  -- Aggregates
  cs.variant_count,
  cs.refined_count,
  ROUND(cs.best_score::numeric, 2) AS best_score,
  ROUND(cs.avg_score::numeric, 2) AS avg_score,
  
  -- Phase-specific metrics
  ROUND(cs.phase1_score::numeric, 2) AS phase1_score,
  ROUND(cs.phase1_pass_rate::numeric, 1) AS phase1_pass_rate,
  ROUND(cs.phase1_avg_days::numeric, 1) AS phase1_avg_days,
  
  ROUND(cs.phase2_score::numeric, 2) AS phase2_score,
  ROUND(cs.phase2_pass_rate::numeric, 1) AS phase2_pass_rate,
  ROUND(cs.phase2_avg_days::numeric, 1) AS phase2_avg_days,
  
  ROUND(cs.phase3_score::numeric, 2) AS phase3_score,
  ROUND(cs.phase3_pass_rate::numeric, 1) AS phase3_pass_rate,
  ROUND(cs.phase3_avg_days::numeric, 1) AS phase3_avg_days,
  
  cs.first_discovered,
  cs.last_discovered,
  
  -- Best winner details
  w.id AS best_winner_id,
  w.name AS best_winner_name,
  w.parameters AS best_winner_params,
  w.apex_pass_rate,
  w.apex_phase,
  r.profit_factor,
  r.max_drawdown,
  COALESCE(w.refinement_status, 'pending') AS refinement_status,
  
  -- Confidence tier based on variant count
  CASE 
    WHEN cs.variant_count >= 50 THEN 'converged'
    WHEN cs.variant_count >= 20 THEN 'confident'
    WHEN cs.variant_count >= 5 THEN 'validated'
    ELSE 'emerging'
  END AS confidence_tier

FROM category_summary cs
JOIN winners w ON w.id = cs.best_winner_id
JOIN runs r ON r.id = w.run_id
WHERE cs.best_score > 0
ORDER BY cs.best_score DESC;

COMMIT;

-- ===============================================================================
-- Verification
-- ===============================================================================

-- Should return in <500ms now (no JSONB extraction, no parameter_ranges)
\timing on
SELECT COUNT(*) FROM category_leaderboard;
SELECT * FROM category_leaderboard LIMIT 3;
\timing off
