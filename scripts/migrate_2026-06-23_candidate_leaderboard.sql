-- migrate_2026-06-23_candidate_leaderboard.sql
--
-- Issue #771 (wave 1/5 of #769) — additive candidate leaderboard view.
--
-- WHY: the legacy category_leaderboard intentionally summarizes each
-- (strategy_type, instrument, timeframe) category to one best-scored winner via
-- ARRAY_AGG(... ORDER BY score DESC)[1]. That is useful for a category dashboard, but it
-- hides other gate-validated candidates in the same category. This read-only view keeps the
-- grain at one row per (winner_id, firm), sourced from winner_firm_scores, and exposes both
-- raw gate evidence and derived per-gate statuses for downstream candidate selection.
--
-- SAFETY:
--   * Additive: new function + new view name only. Existing leaderboard views are untouched.
--   * Read-only: no business rows are inserted, updated, or deleted.
--   * Idempotent: CREATE OR REPLACE FUNCTION + DROP VIEW IF EXISTS / CREATE VIEW.
--   * Anti-fan-out: live_strategies and forward_test_bench are joined only through
--     pre-aggregated one-row-per-winner CTEs.

\set ON_ERROR_STOP on

BEGIN;

CREATE OR REPLACE FUNCTION current_session_grid_version()
RETURNS integer
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
AS $$ SELECT 3 $$;

DROP VIEW IF EXISTS candidate_leaderboard;

CREATE VIEW candidate_leaderboard AS
WITH live_agg AS (
    SELECT
        ls.winner_id,
        COUNT(*)::integer AS live_seat_count,
        BOOL_OR(ls.execution_status = 'execution_verified') AS any_execution_verified,
        BOOL_OR(ls.execution_status IN ('exec_failed', 'quarantined')) AS any_failed_or_quarantined
    FROM live_strategies ls
    GROUP BY ls.winner_id
),
selected_ftb AS (
    SELECT DISTINCT ON (ftb.winner_id)
        ftb.winner_id,
        ftb.graduated_eval_at AS ft_graduated_eval_at,
        ftb.graduated_pa_at AS ft_graduated_pa_at,
        ftb.forward_score_eval AS ft_forward_score_eval,
        ftb.forward_score_pa AS ft_forward_score_pa,
        ftb.sim_trade_count AS ft_sim_trade_count,
        ftb.status AS ft_status
    FROM forward_test_bench ftb
    ORDER BY
        ftb.winner_id,
        -- Prefer a non-terminal (active) bench row over EITHER terminal state
        -- ('retired' OR 'failed', per the bench_terminal_has_reason CHECK), NULL-safe,
        -- so a newer 'failed' row never shadows an older still-active row.
        (ftb.status IS DISTINCT FROM 'retired' AND ftb.status IS DISTINCT FROM 'failed') DESC,
        ftb.enrolled_at DESC
),
base AS (
    SELECT
        w.id AS winner_id,
        wfs.firm,
        w.name AS winner_name,
        w.strategy_type_id,
        w.instrument_id,
        w.winner_mode,
        r.profit_factor,
        r.max_drawdown,
        w.best_session,
        w.session_verdict_kind,
        w.session_grid_version,
        w.session_oos_pvalue,
        w.oos_trade_count,
        w.trades_per_tradeable_day,
        wfs.news_safe,
        wfs.news_pct_pnl,
        wfs.contract_compatible,
        wfs.eval_score,
        wfs.pa_score,
        ftb.ft_graduated_eval_at,
        ftb.ft_graduated_pa_at,
        ftb.ft_forward_score_eval,
        ftb.ft_forward_score_pa,
        ftb.ft_sim_trade_count,
        ftb.ft_status,
        COALESCE(la.live_seat_count, 0)::integer AS live_seat_count,
        current_session_grid_version() AS current_grid_version,
        (w.session_grid_version IS DISTINCT FROM current_session_grid_version()) AS stale_session,
        (ftb.winner_id IS NOT NULL) AS has_forward_test_row,
        (la.winner_id IS NOT NULL) AS has_live_seat,
        COALESCE(la.any_execution_verified, false) AS any_execution_verified,
        COALESCE(la.any_failed_or_quarantined, false) AS any_failed_or_quarantined
    FROM winner_firm_scores wfs
    JOIN winners w ON w.id = wfs.winner_id
    JOIN runs r ON r.id = w.run_id
    LEFT JOIN live_agg la ON la.winner_id = w.id
    LEFT JOIN selected_ftb ftb ON ftb.winner_id = w.id
    WHERE w.status != 'disqualified'
)
SELECT
    winner_id,
    firm,
    winner_name,
    strategy_type_id,
    instrument_id,
    winner_mode,
    profit_factor,
    max_drawdown,
    best_session,
    session_verdict_kind,
    session_grid_version,
    session_oos_pvalue,
    oos_trade_count,
    trades_per_tradeable_day,
    news_safe,
    news_pct_pnl,
    contract_compatible,
    eval_score,
    pa_score,
    ft_graduated_eval_at,
    ft_graduated_pa_at,
    ft_forward_score_eval,
    ft_forward_score_pa,
    ft_sim_trade_count,
    ft_status,
    live_seat_count,
    current_grid_version,
    stale_session,
    CASE
        WHEN session_verdict_kind IS NULL THEN 'not_scored'
        WHEN session_verdict_kind = 'discovered' AND stale_session IS FALSE THEN 'passed'
        WHEN session_verdict_kind = 'discovered' AND stale_session IS TRUE THEN 'pending'
        ELSE 'failed'
    END AS gate_session,
    CASE
        WHEN trades_per_tradeable_day IS NULL THEN 'not_scored'
        WHEN trades_per_tradeable_day >= 1.0 THEN 'passed'
        ELSE 'failed'
    END AS gate_daily,
    CASE
        WHEN has_forward_test_row IS FALSE THEN 'not_scored'
        WHEN ft_graduated_eval_at IS NOT NULL OR ft_graduated_pa_at IS NOT NULL THEN 'passed'
        ELSE 'pending'
    END AS gate_forward_test,
    CASE
        WHEN has_live_seat IS FALSE THEN 'not_scored'
        WHEN any_execution_verified IS TRUE THEN 'passed'
        WHEN any_failed_or_quarantined IS TRUE THEN 'failed'
        ELSE 'pending'
    END AS gate_execution_verified,
    CASE
        WHEN news_safe IS NULL THEN 'not_scored'
        WHEN news_safe THEN 'passed'
        ELSE 'failed'
    END AS gate_news_safe,
    CASE
        WHEN contract_compatible IS NULL THEN 'not_scored'
        WHEN contract_compatible THEN 'passed'
        ELSE 'failed'
    END AS gate_contract_compatible
FROM base;

COMMENT ON VIEW candidate_leaderboard IS
    'Issue #771: read-only one-row-per-(winner_id, firm) candidate surface from winner_firm_scores. Unlike category_leaderboard, this view does not collapse a category to one top-scored winner.';

COMMENT ON COLUMN candidate_leaderboard.trades_per_tradeable_day IS
    'Raw trade frequency evidence. gate_daily uses the default minimum 1.0 here; the #772 API re-thresholds this exposed raw value via query parameter.';

COMMENT ON COLUMN candidate_leaderboard.stale_session IS
    'True when winners.session_grid_version IS DISTINCT FROM current_session_grid_version(); NULL winner vintage is stale.';

COMMENT ON COLUMN candidate_leaderboard.gate_session IS
    'not_scored when session_verdict_kind is NULL; discovered at current grid passes; discovered at stale grid is pending; baseline/sentinel/fdr_rejected fail.';

COMMENT ON COLUMN candidate_leaderboard.gate_forward_test IS
    'not_scored when no forward_test_bench row exists for the winner; graduated eval/PA passes; otherwise the selected bench row is pending.';

COMMENT ON COLUMN candidate_leaderboard.gate_execution_verified IS
    'not_scored when the winner has no live_strategies rows; any execution_verified seat passes; failed/quarantined seats fail only when none are verified.';

COMMENT ON COLUMN candidate_leaderboard.gate_news_safe IS
    'not_scored when winner_firm_scores.news_safe is NULL; true passes; false fails.';

COMMENT ON COLUMN candidate_leaderboard.gate_contract_compatible IS
    'not_scored when winner_firm_scores.contract_compatible is NULL; true passes; false fails.';

-- Structural self-verify only: catalog probes, no business-row writes.
DO $$
DECLARE
    has_view boolean;
    has_function boolean;
BEGIN
    SELECT EXISTS (
        SELECT 1
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.relkind = 'v'
           AND c.relname = 'candidate_leaderboard'
           AND n.nspname = current_schema()
    ) INTO has_view;

    IF NOT has_view THEN
        RAISE EXCEPTION 'candidate_leaderboard view was not created';
    END IF;

    SELECT EXISTS (
        SELECT 1
          FROM pg_proc p
          JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE p.proname = 'current_session_grid_version'
           AND n.nspname = current_schema()
    ) INTO has_function;

    IF NOT has_function THEN
        RAISE EXCEPTION 'current_session_grid_version() function was not created';
    END IF;

    RAISE NOTICE 'candidate_leaderboard + current_session_grid_version() self-verify OK';
END $$;

COMMIT;
