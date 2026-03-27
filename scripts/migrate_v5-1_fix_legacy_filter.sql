-- ===============================================================================
-- Ralph Trades V5.1: Fix Legacy Filter (category_leaderboard vs _all)
--
-- PROBLEMS:
--   1. category_leaderboard_all is just SELECT * FROM category_leaderboard — identical
--   2. "Show Legacy" toggle does nothing because both views return same data
--   3. Eval tab includes legacy winners (winner_mode IS NULL) even with toggle OFF
--
-- FIX:
--   Create two summary views: one V5.1-only, one including legacy.
--   category_leaderboard uses V5.1-only summary (winner_mode IS NOT NULL).
--   category_leaderboard_all uses the inclusive summary (all winners).
--
-- Run with: PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -f migrate_v5-1_fix_legacy_filter.sql
-- ===============================================================================

BEGIN;

-- Drop existing views (cascade handles dependencies)
DROP VIEW IF EXISTS category_leaderboard CASCADE;
DROP VIEW IF EXISTS category_leaderboard_all CASCADE;
DROP VIEW IF EXISTS category_summary CASCADE;
DROP VIEW IF EXISTS category_summary_all CASCADE;

-- ===============================================================================
-- Category Summary (V5.1 only — excludes legacy winners with NULL winner_mode)
-- ===============================================================================

CREATE VIEW category_summary AS
SELECT
  w.strategy_type_id,
  w.instrument_id,
  COALESCE(w.base_timeframe, extract_timeframe(w.parameters), '1m') AS timeframe,

  -- Aggregates (V5.1 winners only)
  COUNT(*) AS variant_count,
  COUNT(*) FILTER (WHERE w.refinement_status = 'completed') AS refined_count,
  MAX(r.apex_potential_score) AS best_score,
  AVG(r.apex_potential_score) AS avg_score,

  -- Phase 1 aggregates (Eval mode only)
  MAX(r.apex_potential_score) FILTER (WHERE w.winner_mode = 'eval') AS phase1_score,
  AVG(r.apex_phase1_pr90) FILTER (WHERE w.winner_mode = 'eval') * 100 AS phase1_pass_rate,
  AVG(r.apex_phase1_avg_days) FILTER (WHERE w.winner_mode = 'eval') AS phase1_avg_days,

  -- Phase 2 aggregates (PA mode only)
  MAX(r.apex_potential_score) FILTER (WHERE w.winner_mode = 'pa') AS phase2_score,
  AVG(r.apex_phase2_pr90) FILTER (WHERE w.winner_mode = 'pa') * 100 AS phase2_pass_rate,
  AVG(r.apex_phase2_avg_days) FILTER (WHERE w.winner_mode = 'pa') AS phase2_avg_days,

  -- Phase 3 aggregates (PA long-term)
  MAX(r.apex_potential_score) FILTER (WHERE w.winner_mode = 'pa') AS phase3_score,
  AVG(r.apex_phase3_pr365) FILTER (WHERE w.winner_mode = 'pa') * 100 AS phase3_pass_rate,
  AVG(r.apex_phase3_avg_days) FILTER (WHERE w.winner_mode = 'pa') AS phase3_avg_days,

  -- Best winner IDs per mode
  (ARRAY_AGG(w.id ORDER BY r.apex_potential_score DESC NULLS LAST)
    FILTER (WHERE w.winner_mode = 'eval'))[1] AS best_eval_winner_id,
  (ARRAY_AGG(w.id ORDER BY r.apex_potential_score DESC NULLS LAST)
    FILTER (WHERE w.winner_mode = 'pa'))[1] AS best_pa_winner_id,
  (ARRAY_AGG(w.id ORDER BY r.apex_potential_score DESC NULLS LAST))[1] AS best_winner_id,

  -- Timestamps
  MIN(w.created_at) AS first_discovered,
  MAX(w.created_at) AS last_discovered

FROM winners w
JOIN runs r ON r.id = w.run_id
WHERE w.status != 'disqualified'
  AND r.apex_potential_score IS NOT NULL
  AND r.apex_potential_score > 0
  AND w.winner_mode IS NOT NULL  -- V5.1 only: exclude legacy winners
GROUP BY
  w.strategy_type_id,
  w.instrument_id,
  COALESCE(w.base_timeframe, extract_timeframe(w.parameters), '1m');

-- ===============================================================================
-- Category Summary ALL (includes legacy winners with NULL winner_mode)
-- ===============================================================================

CREATE VIEW category_summary_all AS
SELECT
  w.strategy_type_id,
  w.instrument_id,
  COALESCE(w.base_timeframe, extract_timeframe(w.parameters), '1m') AS timeframe,

  COUNT(*) AS variant_count,
  COUNT(*) FILTER (WHERE w.refinement_status = 'completed') AS refined_count,
  MAX(r.apex_potential_score) AS best_score,
  AVG(r.apex_potential_score) AS avg_score,

  -- Phase 1: eval + legacy (NULL mode)
  MAX(r.apex_potential_score) FILTER (WHERE w.winner_mode = 'eval' OR w.winner_mode IS NULL) AS phase1_score,
  AVG(r.apex_phase1_pr90) FILTER (WHERE w.winner_mode = 'eval' OR w.winner_mode IS NULL) * 100 AS phase1_pass_rate,
  AVG(r.apex_phase1_avg_days) FILTER (WHERE w.winner_mode = 'eval' OR w.winner_mode IS NULL) AS phase1_avg_days,

  -- Phase 2: PA only
  MAX(r.apex_potential_score) FILTER (WHERE w.winner_mode = 'pa') AS phase2_score,
  AVG(r.apex_phase2_pr90) FILTER (WHERE w.winner_mode = 'pa') * 100 AS phase2_pass_rate,
  AVG(r.apex_phase2_avg_days) FILTER (WHERE w.winner_mode = 'pa') AS phase2_avg_days,

  -- Phase 3: PA long-term
  MAX(r.apex_potential_score) FILTER (WHERE w.winner_mode = 'pa') AS phase3_score,
  AVG(r.apex_phase3_pr365) FILTER (WHERE w.winner_mode = 'pa') * 100 AS phase3_pass_rate,
  AVG(r.apex_phase3_avg_days) FILTER (WHERE w.winner_mode = 'pa') AS phase3_avg_days,

  -- Best winner IDs
  (ARRAY_AGG(w.id ORDER BY r.apex_potential_score DESC NULLS LAST)
    FILTER (WHERE w.winner_mode = 'eval' OR w.winner_mode IS NULL))[1] AS best_eval_winner_id,
  (ARRAY_AGG(w.id ORDER BY r.apex_potential_score DESC NULLS LAST)
    FILTER (WHERE w.winner_mode = 'pa'))[1] AS best_pa_winner_id,
  (ARRAY_AGG(w.id ORDER BY r.apex_potential_score DESC NULLS LAST))[1] AS best_winner_id,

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
-- Category Leaderboard (V5.1 only — no legacy)
-- ===============================================================================

CREATE VIEW category_leaderboard AS
SELECT
  cs.strategy_type_id,
  cs.instrument_id,
  cs.timeframe,
  cs.strategy_type_id || '|' || cs.instrument_id || '|' || cs.timeframe AS category_key,

  cs.variant_count,
  cs.refined_count,
  ROUND(cs.best_score::numeric, 2) AS best_score,
  ROUND(cs.avg_score::numeric, 2) AS avg_score,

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

  COALESCE(cs.best_eval_winner_id, cs.best_winner_id) AS best_winner_id,
  cs.best_eval_winner_id,
  cs.best_pa_winner_id,

  w.name AS best_winner_name,
  w.parameters AS best_winner_params,
  w.apex_pass_rate,
  w.apex_phase,
  r.profit_factor,
  r.max_drawdown,
  COALESCE(w.refinement_status, 'pending') AS refinement_status,

  pa_w.name AS best_pa_winner_name,
  pa_r.profit_factor AS pa_profit_factor,
  pa_r.max_drawdown AS pa_max_drawdown,

  CASE
    WHEN cs.variant_count >= 50 THEN 'converged'
    WHEN cs.variant_count >= 20 THEN 'confident'
    WHEN cs.variant_count >= 5 THEN 'validated'
    ELSE 'emerging'
  END AS confidence_tier

FROM category_summary cs
JOIN winners w ON w.id = COALESCE(cs.best_eval_winner_id, cs.best_winner_id)
JOIN runs r ON r.id = w.run_id
LEFT JOIN winners pa_w ON pa_w.id = cs.best_pa_winner_id
LEFT JOIN runs pa_r ON pa_r.id = pa_w.run_id
WHERE cs.best_score > 0
ORDER BY cs.best_score DESC;

-- ===============================================================================
-- Category Leaderboard ALL (includes legacy — for "Show Legacy" toggle)
-- ===============================================================================

CREATE VIEW category_leaderboard_all AS
SELECT
  cs.strategy_type_id,
  cs.instrument_id,
  cs.timeframe,
  cs.strategy_type_id || '|' || cs.instrument_id || '|' || cs.timeframe AS category_key,

  cs.variant_count,
  cs.refined_count,
  ROUND(cs.best_score::numeric, 2) AS best_score,
  ROUND(cs.avg_score::numeric, 2) AS avg_score,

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

  COALESCE(cs.best_eval_winner_id, cs.best_winner_id) AS best_winner_id,
  cs.best_eval_winner_id,
  cs.best_pa_winner_id,

  w.name AS best_winner_name,
  w.parameters AS best_winner_params,
  w.apex_pass_rate,
  w.apex_phase,
  r.profit_factor,
  r.max_drawdown,
  COALESCE(w.refinement_status, 'pending') AS refinement_status,

  pa_w.name AS best_pa_winner_name,
  pa_r.profit_factor AS pa_profit_factor,
  pa_r.max_drawdown AS pa_max_drawdown,

  CASE
    WHEN cs.variant_count >= 50 THEN 'converged'
    WHEN cs.variant_count >= 20 THEN 'confident'
    WHEN cs.variant_count >= 5 THEN 'validated'
    ELSE 'emerging'
  END AS confidence_tier

FROM category_summary_all cs
JOIN winners w ON w.id = COALESCE(cs.best_eval_winner_id, cs.best_winner_id)
JOIN runs r ON r.id = w.run_id
LEFT JOIN winners pa_w ON pa_w.id = cs.best_pa_winner_id
LEFT JOIN runs pa_r ON pa_r.id = pa_w.run_id
WHERE cs.best_score > 0
ORDER BY cs.best_score DESC;

COMMIT;

-- ===============================================================================
-- Verification
-- ===============================================================================

\timing on

-- Should show fewer categories (V5.1 only)
SELECT 'V5.1 only' AS view, COUNT(*) AS categories FROM category_leaderboard;
-- Should show more categories (includes legacy)
SELECT 'With legacy' AS view, COUNT(*) AS categories FROM category_leaderboard_all;

-- Verify PL instrument only appears in legacy view (if it's legacy-only)
SELECT 'V5.1 PL count' AS check, COUNT(*) FROM category_leaderboard WHERE instrument_id LIKE '%PL%';
SELECT 'Legacy PL count' AS check, COUNT(*) FROM category_leaderboard_all WHERE instrument_id LIKE '%PL%';

\timing off
