-- migrate_runs_stats_cache.sql
--
-- Issue #168: materialized view that absorbs the expensive aggregate scan
-- over `runs` performed by /api/stats and /api/stats/enhanced. Refreshed
-- every 5 minutes by `ralph-stats-refresh.timer`.
--
-- Column shape mirrors the live query in api/src/routes/engine.ts (NOT the
-- spec in the issue body — the issue used the V5_RESET cutoff while the live
-- code uses FRESH_CUTOFF and emits phase1/phase2/phase3 pass rates).
--
-- Idempotent: safe to rerun. Drops the view first to ensure the column shape
-- matches when this file evolves.
--
-- Concurrent refresh requires a UNIQUE index on the view; since the view
-- always returns exactly one row, we index on a constant 1 wrapped in a
-- single-column hash so any future REFRESH ... CONCURRENTLY succeeds.

DROP MATERIALIZED VIEW IF EXISTS runs_stats_cache;

CREATE MATERIALIZED VIEW runs_stats_cache AS
SELECT
  -- Single-row marker. UNIQUE indexed below so REFRESH CONCURRENTLY works.
  1::int                                                                              AS singleton,

  -- Counts gated to Databento-era data (post 2026-04-26 15:11:00).
  COUNT(*)                                                                            AS total_runs,
  COUNT(*) FILTER (WHERE passed_filter = true)                                        AS total_winners,
  COUNT(*) FILTER (WHERE run_timestamp > NOW() - INTERVAL '24 hours')                 AS runs_today,

  -- Apex phase pass rates (max score / 100). MAX rather than AVG mirrors the
  -- live API which advertises "best phase score" not average.
  COALESCE(MAX(phase1_score) FILTER (WHERE phase1_score > 0) / 100.0, 0)              AS apex_phase1_pass_rate,
  COALESCE(MAX(phase2_score) FILTER (WHERE phase2_score > 0) / 100.0, 0)              AS apex_phase2_pass_rate,
  COALESCE(MAX(phase3_score) FILTER (WHERE phase3_score > 0) / 100.0, 0)              AS apex_phase3_pass_rate,

  -- Score aggregates used by /api/stats/enhanced.
  AVG(optimization_score) FILTER (WHERE optimization_score > 0)                       AS avg_score,
  MAX(optimization_score)                                                             AS max_score,
  PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY optimization_score)
    FILTER (WHERE optimization_score > 0)                                             AS median_score,
  AVG(optimization_score) FILTER (
    WHERE optimization_score > 0 AND run_timestamp > NOW() - INTERVAL '30 days'
  )                                                                                   AS avg_30d,

  -- Diagnostic: when this snapshot was taken. Operators can read this to
  -- detect a wedged refresh timer without parsing systemd journal.
  NOW()                                                                               AS refreshed_at
FROM runs
WHERE run_timestamp >= '2026-04-26 15:11:00'::timestamp;

-- UNIQUE index required for CONCURRENT refresh. The view has exactly one row
-- (no GROUP BY), so the constant `singleton` column is sufficient.
CREATE UNIQUE INDEX runs_stats_cache_singleton_idx ON runs_stats_cache (singleton);

-- Initial refresh happened implicitly at CREATE time; subsequent refreshes
-- are driven by ralph-stats-refresh.timer.
