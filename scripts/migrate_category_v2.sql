-- ═══════════════════════════════════════════════════════════════════════════
-- Category Leaderboard V2 Migration (V3.6.1)
-- Adds phase-specific scores, pass rates, and avg days
-- ═══════════════════════════════════════════════════════════════════════════

-- Drop existing views to recreate
DROP VIEW IF EXISTS category_leaderboard CASCADE;
DROP VIEW IF EXISTS category_summary CASCADE;

-- Enhanced category aggregation view with phase-specific metrics
CREATE VIEW category_summary AS
SELECT 
  w.strategy_type_id,
  w.instrument_id,
  extract_timeframe(w.parameters) AS timeframe,
  
  -- Aggregates
  COUNT(*) AS variant_count,
  COUNT(*) FILTER (WHERE w.refinement_status = 'completed') AS refined_count,
  
  -- Combined scores
  MAX(r.apex_potential_score) AS best_score,
  AVG(r.apex_potential_score) AS avg_score,
  
  -- Phase 1 metrics (best in category)
  MAX(r.phase1_score) AS best_phase1_score,
  MAX(r.apex_phase1_pr90) AS best_phase1_pass_rate,
  MIN(r.apex_phase1_avg_days) FILTER (WHERE r.apex_phase1_avg_days > 0) AS best_phase1_avg_days,
  
  -- Phase 2 metrics (best in category)
  MAX(r.phase2_score) AS best_phase2_score,
  MAX(r.apex_phase2_pr90) AS best_phase2_pass_rate,
  MIN(r.apex_phase2_avg_days) FILTER (WHERE r.apex_phase2_avg_days > 0) AS best_phase2_avg_days,
  
  -- Phase 3 metrics (best in category)
  MAX(r.phase3_score) AS best_phase3_score,
  MAX(r.apex_phase3_pr365) AS best_phase3_pass_rate,
  MIN(r.apex_phase3_avg_days) FILTER (WHERE r.apex_phase3_avg_days > 0) AS best_phase3_avg_days,
  
  -- Best winner ID (for joining) - by combined score
  (ARRAY_AGG(w.id ORDER BY r.apex_potential_score DESC NULLS LAST))[1] AS best_winner_id,
  
  -- Best winner IDs by phase
  (ARRAY_AGG(w.id ORDER BY r.phase1_score DESC NULLS LAST))[1] AS best_phase1_winner_id,
  (ARRAY_AGG(w.id ORDER BY r.phase2_score DESC NULLS LAST))[1] AS best_phase2_winner_id,
  (ARRAY_AGG(w.id ORDER BY r.phase3_score DESC NULLS LAST))[1] AS best_phase3_winner_id,
  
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
    )
  ) AS parameter_ranges,
  
  -- Timestamps
  MIN(w.created_at) AS first_discovered,
  MAX(w.created_at) AS last_discovered

FROM winners w
JOIN runs r ON r.id = w.run_id
WHERE w.status != 'disqualified'
  AND r.apex_potential_score IS NOT NULL
GROUP BY 
  w.strategy_type_id,
  w.instrument_id,
  extract_timeframe(w.parameters);

-- Full category leaderboard with best winner details
CREATE VIEW category_leaderboard AS
SELECT 
  -- Category identity
  cs.strategy_type_id,
  cs.instrument_id,
  cs.timeframe,
  cs.strategy_type_id || '|' || cs.instrument_id || '|' || cs.timeframe AS category_key,
  
  -- Aggregates
  cs.variant_count,
  cs.refined_count,
  
  -- Combined metrics
  ROUND(cs.best_score::numeric, 2) AS best_score,
  ROUND(cs.avg_score::numeric, 2) AS avg_score,
  
  -- Phase 1 metrics
  ROUND(cs.best_phase1_score::numeric, 2) AS phase1_score,
  ROUND((cs.best_phase1_pass_rate * 100)::numeric, 1) AS phase1_pass_rate,
  ROUND(cs.best_phase1_avg_days::numeric, 1) AS phase1_avg_days,
  
  -- Phase 2 metrics
  ROUND(cs.best_phase2_score::numeric, 2) AS phase2_score,
  ROUND((cs.best_phase2_pass_rate * 100)::numeric, 1) AS phase2_pass_rate,
  ROUND(cs.best_phase2_avg_days::numeric, 1) AS phase2_avg_days,
  
  -- Phase 3 metrics
  ROUND(cs.best_phase3_score::numeric, 2) AS phase3_score,
  ROUND((cs.best_phase3_pass_rate * 100)::numeric, 1) AS phase3_pass_rate,
  ROUND(cs.best_phase3_avg_days::numeric, 1) AS phase3_avg_days,
  
  -- Parameter ranges
  cs.parameter_ranges,
  cs.first_discovered,
  cs.last_discovered,
  
  -- Best winner details (combined)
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
    WHEN cs.variant_count >= 10 THEN 'converged'
    WHEN cs.variant_count >= 5 THEN 'confident'
    WHEN cs.variant_count >= 3 THEN 'validated'
    ELSE 'emerging'
  END AS confidence_tier

FROM category_summary cs
JOIN winners w ON w.id = cs.best_winner_id
JOIN runs r ON r.id = w.run_id
ORDER BY cs.best_score DESC;

-- Verify the view works
SELECT 
  strategy_type_id,
  instrument_id,
  variant_count,
  best_score,
  phase1_score,
  phase1_pass_rate,
  phase1_avg_days,
  phase2_score,
  phase2_pass_rate
FROM category_leaderboard
LIMIT 5;
