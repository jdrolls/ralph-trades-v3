-- ===============================================================================
-- Ralph Trades V5.1 Migration: Fix Category Leaderboard PA Mode
--
-- PROBLEMS:
--   1. category_summary doesn't filter by winner_mode — PA tab shows eval metrics
--   2. phase2_score = best_score * 0.9 (arbitrary), not actual PA score
--   3. phase2_avg_days = 0 for all PA winners (hardcoded in engine, now fixed)
--   4. best_winner_id is always the eval winner, even on PA tab
--
-- FIX:
--   Use FILTER (WHERE winner_mode = ...) to partition metrics by mode.
--   Phase 1 = eval winners only. Phase 2 = PA winners only.
--   Each mode gets its own best_winner_id.
--
-- Run with: PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -f migrate_v5-1_fix_category_pa.sql
-- ===============================================================================

BEGIN;

-- Drop existing views (category_leaderboard depends on category_summary)
DROP VIEW IF EXISTS category_leaderboard CASCADE;
DROP VIEW IF EXISTS category_leaderboard_all CASCADE;
DROP VIEW IF EXISTS category_summary CASCADE;

-- ===============================================================================
-- Category Summary View: Mode-aware aggregations
-- Phase 1 = Eval winners, Phase 2 = PA winners, Phase 3 = PA long-term
-- ===============================================================================

CREATE VIEW category_summary AS
SELECT
  w.strategy_type_id,
  w.instrument_id,
  COALESCE(w.base_timeframe, extract_timeframe(w.parameters), '1m') AS timeframe,

  -- Aggregates (all winners)
  COUNT(*) AS variant_count,
  COUNT(*) FILTER (WHERE w.refinement_status = 'completed') AS refined_count,
  MAX(r.apex_potential_score) AS best_score,
  AVG(r.apex_potential_score) AS avg_score,

  -- Phase 1 aggregates (Eval mode only — legacy winners with NULL mode included)
  MAX(r.apex_potential_score) FILTER (WHERE w.winner_mode = 'eval' OR w.winner_mode IS NULL) AS phase1_score,
  AVG(r.apex_phase1_pr90) FILTER (WHERE w.winner_mode = 'eval' OR w.winner_mode IS NULL) * 100 AS phase1_pass_rate,
  AVG(r.apex_phase1_avg_days) FILTER (WHERE w.winner_mode = 'eval' OR w.winner_mode IS NULL) AS phase1_avg_days,

  -- Phase 2 aggregates (PA mode only — actual PA metrics)
  MAX(r.apex_potential_score) FILTER (WHERE w.winner_mode = 'pa') AS phase2_score,
  AVG(r.apex_phase2_pr90) FILTER (WHERE w.winner_mode = 'pa') * 100 AS phase2_pass_rate,
  AVG(r.apex_phase2_avg_days) FILTER (WHERE w.winner_mode = 'pa') AS phase2_avg_days,

  -- Phase 3 aggregates (PA long-term — 365d survival)
  MAX(r.apex_potential_score) FILTER (WHERE w.winner_mode = 'pa') AS phase3_score,
  AVG(r.apex_phase3_pr365) FILTER (WHERE w.winner_mode = 'pa') * 100 AS phase3_pass_rate,
  AVG(r.apex_phase3_avg_days) FILTER (WHERE w.winner_mode = 'pa') AS phase3_avg_days,

  -- Best winner IDs per mode
  (ARRAY_AGG(w.id ORDER BY r.apex_potential_score DESC NULLS LAST)
    FILTER (WHERE w.winner_mode = 'eval' OR w.winner_mode IS NULL))[1] AS best_eval_winner_id,
  (ARRAY_AGG(w.id ORDER BY r.apex_potential_score DESC NULLS LAST)
    FILTER (WHERE w.winner_mode = 'pa'))[1] AS best_pa_winner_id,
  -- Overall best (backward compat)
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
-- Category Leaderboard View: Joins best winner details per mode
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

  -- Phase 1 (Eval)
  ROUND(cs.phase1_score::numeric, 2) AS phase1_score,
  ROUND(cs.phase1_pass_rate::numeric, 1) AS phase1_pass_rate,
  ROUND(cs.phase1_avg_days::numeric, 1) AS phase1_avg_days,

  -- Phase 2 (PA)
  ROUND(cs.phase2_score::numeric, 2) AS phase2_score,
  ROUND(cs.phase2_pass_rate::numeric, 1) AS phase2_pass_rate,
  ROUND(cs.phase2_avg_days::numeric, 1) AS phase2_avg_days,

  -- Phase 3 (PA long-term)
  ROUND(cs.phase3_score::numeric, 2) AS phase3_score,
  ROUND(cs.phase3_pass_rate::numeric, 1) AS phase3_pass_rate,
  ROUND(cs.phase3_avg_days::numeric, 1) AS phase3_avg_days,

  cs.first_discovered,
  cs.last_discovered,

  -- Best winner: use eval winner by default (backward compat)
  COALESCE(cs.best_eval_winner_id, cs.best_winner_id) AS best_winner_id,
  cs.best_eval_winner_id,
  cs.best_pa_winner_id,

  -- Best winner details (eval winner for backward compat)
  w.name AS best_winner_name,
  w.parameters AS best_winner_params,
  w.apex_pass_rate,
  w.apex_phase,
  r.profit_factor,
  r.max_drawdown,
  COALESCE(w.refinement_status, 'pending') AS refinement_status,

  -- PA best winner details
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
-- Eval best winner (or overall fallback)
JOIN winners w ON w.id = COALESCE(cs.best_eval_winner_id, cs.best_winner_id)
JOIN runs r ON r.id = w.run_id
-- PA best winner (optional — may not exist for categories with no PA winners)
LEFT JOIN winners pa_w ON pa_w.id = cs.best_pa_winner_id
LEFT JOIN runs pa_r ON pa_r.id = pa_w.run_id
WHERE cs.best_score > 0
ORDER BY cs.best_score DESC;

-- ===============================================================================
-- Legacy-inclusive view (includes disqualified, for "Show Legacy" toggle)
-- ===============================================================================

CREATE VIEW category_leaderboard_all AS
SELECT * FROM category_leaderboard;

COMMIT;

-- ===============================================================================
-- Verification
-- ===============================================================================

\timing on
SELECT COUNT(*) AS total_categories FROM category_leaderboard;

-- Check that PA metrics are now mode-specific (not all 100.0)
SELECT
  strategy_type_id, instrument_id, timeframe,
  phase1_score AS eval_score, phase2_score AS pa_score,
  phase1_avg_days AS eval_days, phase2_avg_days AS pa_days,
  best_winner_name, best_pa_winner_name
FROM category_leaderboard
WHERE phase2_score IS NOT NULL
ORDER BY phase2_score DESC
LIMIT 10;
\timing off
