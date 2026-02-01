-- ===============================================================================
-- Ralph Trades V3.8.1 Migration: Fix Category Leaderboard View
-- 
-- ISSUE: V3.8 migration replaced the category_leaderboard view with a simplified
--        version missing critical phase-specific columns:
--        - phase1_pass_rate, phase2_pass_rate, phase3_pass_rate
--        - phase1_avg_days, phase2_avg_days, phase3_avg_days
--        - phase1_score, phase2_score, phase3_score
--
-- FIX: Restores full V3.6.1 column set while keeping V3.8 timeframe support
--      via the base_timeframe column.
--
-- Run with: PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -f migrate_v3-8-1_fix_category_view.sql
-- ===============================================================================

BEGIN;

-- Drop existing views
DROP VIEW IF EXISTS category_leaderboard CASCADE;
DROP VIEW IF EXISTS category_summary CASCADE;

-- Helper function to extract timeframe from parameters JSONB (fallback for old data)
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
-- V3.8.1: Uses base_timeframe column (added in V3.8) with fallback to extract_timeframe()
-- ===============================================================================

CREATE VIEW category_summary AS
SELECT 
  w.strategy_type_id,
  w.instrument_id,
  -- V3.8: Use base_timeframe column if available, fallback to parameters extraction
  COALESCE(w.base_timeframe, extract_timeframe(w.parameters), '1m') AS timeframe,
  
  -- Aggregates
  COUNT(*) AS variant_count,
  COUNT(*) FILTER (WHERE w.refinement_status = 'completed') AS refined_count,
  MAX(r.apex_potential_score) AS best_score,
  AVG(r.apex_potential_score) AS avg_score,
  
  -- Phase 1 aggregates (Sprint - 30 day focus)
  MAX(r.apex_potential_score) AS phase1_score,
  AVG(r.apex_phase1_pr90) * 100 AS phase1_pass_rate,
  AVG((r.raw_results->'apex'->'phase1'->>'avg_days')::float) AS phase1_avg_days,
  
  -- Phase 2 aggregates (PA Builder - 90 day focus)
  MAX(r.apex_potential_score) * 0.9 AS phase2_score,
  AVG(r.apex_phase2_pr90) * 100 AS phase2_pass_rate,
  AVG((r.raw_results->'apex'->'phase2'->>'avg_days')::float) AS phase2_avg_days,
  
  -- Phase 3 aggregates (Income - 365 day focus)
  MAX(r.apex_potential_score) * 0.8 AS phase3_score,
  AVG(r.apex_phase3_pr365) * 100 AS phase3_pass_rate,
  AVG((r.raw_results->'apex'->'phase3'->>'avg_days')::float) AS phase3_avg_days,
  
  -- Best winner ID (for joining)
  (ARRAY_AGG(w.id ORDER BY r.apex_potential_score DESC NULLS LAST))[1] AS best_winner_id,
  
  -- Parameter ranges (JSONB aggregation)
  jsonb_build_object(
    'period', jsonb_build_object(
      'min', MIN((w.parameters->>'period')::numeric),
      'max', MAX((w.parameters->>'period')::numeric),
      'avg', ROUND(AVG((w.parameters->>'period')::numeric)::numeric, 2)
    ),
    'atr_mult', jsonb_build_object(
      'min', MIN((w.parameters->>'atr_mult')::numeric),
      'max', MAX((w.parameters->>'atr_mult')::numeric),
      'avg', ROUND(AVG((w.parameters->>'atr_mult')::numeric)::numeric, 2)
    ),
    'stop_ticks', jsonb_build_object(
      'min', MIN((w.parameters->>'stop_ticks')::numeric),
      'max', MAX((w.parameters->>'stop_ticks')::numeric),
      'avg', ROUND(AVG((w.parameters->>'stop_ticks')::numeric)::numeric, 2)
    ),
    'ema_fast', jsonb_build_object(
      'min', MIN((w.parameters->>'ema_fast')::numeric),
      'max', MAX((w.parameters->>'ema_fast')::numeric),
      'avg', ROUND(AVG((w.parameters->>'ema_fast')::numeric)::numeric, 2)
    ),
    'ema_slow', jsonb_build_object(
      'min', MIN((w.parameters->>'ema_slow')::numeric),
      'max', MAX((w.parameters->>'ema_slow')::numeric),
      'avg', ROUND(AVG((w.parameters->>'ema_slow')::numeric)::numeric, 2)
    ),
    'rsi_period', jsonb_build_object(
      'min', MIN((w.parameters->>'rsi_period')::numeric),
      'max', MAX((w.parameters->>'rsi_period')::numeric),
      'avg', ROUND(AVG((w.parameters->>'rsi_period')::numeric)::numeric, 2)
    ),
    'rsi_oversold', jsonb_build_object(
      'min', MIN((w.parameters->>'rsi_oversold')::numeric),
      'max', MAX((w.parameters->>'rsi_oversold')::numeric),
      'avg', ROUND(AVG((w.parameters->>'rsi_oversold')::numeric)::numeric, 2)
    ),
    'rsi_overbought', jsonb_build_object(
      'min', MIN((w.parameters->>'rsi_overbought')::numeric),
      'max', MAX((w.parameters->>'rsi_overbought')::numeric),
      'avg', ROUND(AVG((w.parameters->>'rsi_overbought')::numeric)::numeric, 2)
    )
  ) AS parameter_ranges,
  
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
-- V3.8.1: Restores all phase-specific columns for P1/P2/P3 tabs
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
  
  -- Phase-specific metrics (V3.6.1 - RESTORED in V3.8.1)
  ROUND(cs.phase1_score::numeric, 2) AS phase1_score,
  ROUND(cs.phase1_pass_rate::numeric, 1) AS phase1_pass_rate,
  ROUND(cs.phase1_avg_days::numeric, 1) AS phase1_avg_days,
  
  ROUND(cs.phase2_score::numeric, 2) AS phase2_score,
  ROUND(cs.phase2_pass_rate::numeric, 1) AS phase2_pass_rate,
  ROUND(cs.phase2_avg_days::numeric, 1) AS phase2_avg_days,
  
  ROUND(cs.phase3_score::numeric, 2) AS phase3_score,
  ROUND(cs.phase3_pass_rate::numeric, 1) AS phase3_pass_rate,
  ROUND(cs.phase3_avg_days::numeric, 1) AS phase3_avg_days,
  
  cs.parameter_ranges,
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
-- Verification (run manually after migration)
-- ===============================================================================

-- Check phase columns exist
SELECT 
  column_name 
FROM information_schema.columns 
WHERE table_name = 'category_leaderboard' 
  AND column_name LIKE 'phase%'
ORDER BY column_name;

-- Sample data
SELECT 
  strategy_type_id,
  instrument_id,
  timeframe,
  variant_count,
  best_score,
  phase1_pass_rate,
  phase2_pass_rate,
  phase3_pass_rate,
  phase1_avg_days,
  phase2_avg_days,
  phase3_avg_days
FROM category_leaderboard
LIMIT 5;
