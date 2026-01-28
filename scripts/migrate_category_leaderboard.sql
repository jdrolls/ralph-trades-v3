-- ═══════════════════════════════════════════════════════════════════════════
-- Category Leaderboard Migration (V3.6)
-- Groups winners by (strategy_type_id, instrument_id, timeframe)
-- Shows best performer per category with variant count and parameter ranges
-- ═══════════════════════════════════════════════════════════════════════════

-- Helper function to extract timeframe from parameters JSONB
CREATE OR REPLACE FUNCTION extract_timeframe(params JSONB)
RETURNS TEXT AS $$
BEGIN
  -- Check common timeframe field names, default to '15' if not found
  RETURN COALESCE(
    params->>'bar_size',
    params->>'timeframe',
    params->>'period_minutes',
    '15'
  )::TEXT;
END;
$$ LANGUAGE plpgsql IMMUTABLE;

-- Drop existing views if they exist (for re-running migration)
DROP VIEW IF EXISTS category_leaderboard CASCADE;
DROP VIEW IF EXISTS category_summary CASCADE;

-- Category aggregation view
CREATE VIEW category_summary AS
SELECT 
  w.strategy_type_id,
  w.instrument_id,
  extract_timeframe(w.parameters) AS timeframe,
  
  -- Aggregates
  COUNT(*) AS variant_count,
  COUNT(*) FILTER (WHERE w.refinement_status = 'completed') AS refined_count,
  MAX(r.apex_potential_score) AS best_score,
  AVG(r.apex_potential_score) AS avg_score,
  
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
  
  -- Category key for frontend (unique identifier)
  cs.strategy_type_id || '|' || cs.instrument_id || '|' || cs.timeframe AS category_key,
  
  -- Aggregates
  cs.variant_count,
  cs.refined_count,
  ROUND(cs.best_score::numeric, 2) AS best_score,
  ROUND(cs.avg_score::numeric, 2) AS avg_score,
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
    WHEN cs.variant_count >= 10 THEN 'converged'
    WHEN cs.variant_count >= 5 THEN 'confident'
    WHEN cs.variant_count >= 3 THEN 'validated'
    ELSE 'emerging'
  END AS confidence_tier

FROM category_summary cs
JOIN winners w ON w.id = cs.best_winner_id
JOIN runs r ON r.id = w.run_id
ORDER BY cs.best_score DESC;

-- Index for performance on the grouping columns
CREATE INDEX IF NOT EXISTS idx_winners_category_group 
ON winners (strategy_type_id, instrument_id, ((parameters->>'bar_size')));

-- Verify the view works
SELECT 
  strategy_type_id,
  instrument_id,
  timeframe,
  variant_count,
  confidence_tier,
  best_score,
  best_winner_name
FROM category_leaderboard
LIMIT 10;
