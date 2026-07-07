-- migrate_2026-07-07_apex_native_candidate_leaderboard.sql
--
-- Issue #941 — Apex-native rows for candidate_leaderboard.
--
-- Apex is the native discovery target, so winner_firm_scores intentionally has
-- zero firm='apex' rows. The candidate endpoint nevertheless became the
-- FindStrategy NY/daily gate source of truth, which meant Apex evals had no
-- candidate-grain rows and fell back to stale/unknown category picks.
--
-- This migration keeps the existing non-Apex winner_firm_scores-backed rows and
-- UNION ALLs Apex-native winners from winners+runs. For Apex rows, the mode-specific
-- score is runs.optimization_score (V5.1) with a legacy apex_potential_score fallback;
-- freshness is sourced from winners.fresh_score_at / winners.fresh_data_end, not
-- winner_firm_scores.data_end_timestamp. Read-only view replacement; no data rows are
-- inserted/updated/deleted.

\set ON_ERROR_STOP on

BEGIN;

CREATE OR REPLACE VIEW candidate_leaderboard AS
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
        wfs.account_size,
        wfs.eval_pass_rate,
        wfs.pa_survival_rate,
        wfs.eval_avg_days,
        wfs.pa_avg_cycles,
        wfs.scored_at,
        wfs.data_end_timestamp,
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
      AND wfs.firm <> 'apex'

    UNION ALL

    SELECT
        w.id AS winner_id,
        'apex'::varchar AS firm,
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
        TRUE::boolean AS news_safe,
        NULL::double precision AS news_pct_pnl,
        TRUE::boolean AS contract_compatible,
        CASE WHEN w.winner_mode = 'eval' THEN COALESCE(r.optimization_score, w.apex_potential_score) ELSE NULL END::double precision AS eval_score,
        CASE WHEN w.winner_mode = 'pa' THEN COALESCE(r.optimization_score, w.apex_potential_score) ELSE NULL END::double precision AS pa_score,
        50000::integer AS account_size,
        w.apex_pass_rate::double precision AS eval_pass_rate,
        NULL::double precision AS pa_survival_rate,
        w.apex_avg_days::double precision AS eval_avg_days,
        NULL::double precision AS pa_avg_cycles,
        w.fresh_score_at AS scored_at,
        w.fresh_data_end AS data_end_timestamp,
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
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    LEFT JOIN live_agg la ON la.winner_id = w.id
    LEFT JOIN selected_ftb ftb ON ftb.winner_id = w.id
    WHERE w.status != 'disqualified'
      AND w.winner_mode IN ('eval', 'pa')
      AND COALESCE(r.optimization_score, w.apex_potential_score) IS NOT NULL
      AND COALESCE(r.optimization_score, w.apex_potential_score) > 0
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
    END AS gate_contract_compatible,
    account_size,
    eval_pass_rate,
    pa_survival_rate,
    eval_avg_days,
    pa_avg_cycles,
    scored_at,
    data_end_timestamp
FROM base;

COMMENT ON VIEW candidate_leaderboard IS
    'Issue #941: candidate surface backed by winner_firm_scores for non-Apex firms and Apex-native winners for firm=apex.';
COMMENT ON COLUMN candidate_leaderboard.data_end_timestamp IS
    'Issue #941: freshness data_end source. Non-Apex = winner_firm_scores.data_end_timestamp; Apex = winners.fresh_data_end.';
COMMENT ON COLUMN candidate_leaderboard.scored_at IS
    'Score freshness timestamp. Non-Apex = winner_firm_scores.scored_at; Apex = winners.fresh_score_at.';

DO $$
DECLARE
    has_view boolean;
    missing text;
BEGIN
    SELECT EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.relkind = 'v' AND c.relname = 'candidate_leaderboard'
           AND n.nspname = current_schema()
    ) INTO has_view;
    IF NOT has_view THEN
        RAISE EXCEPTION 'candidate_leaderboard view missing after CREATE OR REPLACE';
    END IF;

    SELECT string_agg(col, ', ') INTO missing
    FROM unnest(ARRAY[
        'eval_pass_rate','pa_survival_rate','eval_avg_days','pa_avg_cycles','scored_at','data_end_timestamp'
    ]) AS col
    WHERE NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_name = 'candidate_leaderboard' AND column_name = col
    );
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'candidate_leaderboard missing #941 columns: %', missing;
    END IF;

    RAISE NOTICE 'candidate_leaderboard #941 Apex-native self-verify OK';
END $$;

COMMIT;
