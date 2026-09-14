-- #1899 final consumer fence: the deployable candidate leaderboard must use
-- only the active corrected economic epoch.  The prior view mixed raw legacy
-- winner_firm_scores rows with Apex scores reconstructed from runs/winners.
-- Apply after publication_staging, which installs winner_firm_scores_current.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = public;

DO $$
BEGIN
    IF to_regclass('public.winner_firm_scores_current') IS NULL THEN
        RAISE EXCEPTION '#1899 candidate publication requires winner_firm_scores_current';
    END IF;
END $$;

-- DROP without CASCADE intentionally fails if an unexpected database object
-- depends on the old contract.  This matches the established candidate-view
-- migration pattern and prevents a partially rewired deployment.
DROP VIEW IF EXISTS public.candidate_leaderboard;
CREATE VIEW public.candidate_leaderboard AS
WITH live_agg AS (
    SELECT ls.winner_id,
           COUNT(*)::integer AS live_seat_count,
           BOOL_OR(ls.execution_status = 'execution_verified') AS any_execution_verified,
           BOOL_OR(ls.execution_status IN ('exec_failed', 'quarantined')) AS any_failed_or_quarantined
      FROM public.live_strategies ls
     GROUP BY ls.winner_id
), selected_ftb AS (
    SELECT DISTINCT ON (ftb.winner_id)
           ftb.winner_id,
           ftb.graduated_eval_at AS ft_graduated_eval_at,
           ftb.graduated_pa_at AS ft_graduated_pa_at,
           ftb.forward_score_eval AS ft_forward_score_eval,
           ftb.forward_score_pa AS ft_forward_score_pa,
           ftb.sim_trade_count AS ft_sim_trade_count,
           ftb.status AS ft_status
      FROM public.forward_test_bench ftb
     ORDER BY ftb.winner_id,
              (ftb.status IS DISTINCT FROM 'retired'
               AND ftb.status IS DISTINCT FROM 'failed') DESC,
              ftb.enrolled_at DESC
), base AS (
    SELECT w.id AS winner_id,
           wfs.firm,
           w.name AS winner_name,
           w.strategy_type_id,
           w.instrument_id,
           w.winner_mode,
           w.sl_floor_status,
           w.edge_status,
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
           CASE WHEN w.winner_mode = 'pa'
                THEN wfs.pa_net_received_cash::double precision
                ELSE wfs.pa_score
            END AS pa_score,
           wfs.account_size,
           wfs.eval_pass_rate,
           wfs.pa_survival_rate,
           wfs.eval_avg_days,
           wfs.pa_avg_cycles,
           wfs.scored_at,
           wfs.data_end_timestamp,
           wfs.economic_epoch_key AS economic_publication_epoch_key,
           ftb.ft_graduated_eval_at,
           ftb.ft_graduated_pa_at,
           ftb.ft_forward_score_eval,
           ftb.ft_forward_score_pa,
           ftb.ft_sim_trade_count,
           ftb.ft_status,
           COALESCE(la.live_seat_count, 0)::integer AS live_seat_count,
           public.current_session_grid_version() AS current_grid_version,
           (w.session_grid_version IS DISTINCT FROM public.current_session_grid_version()) AS stale_session,
           (ftb.winner_id IS NOT NULL) AS has_forward_test_row,
           (la.winner_id IS NOT NULL) AS has_live_seat,
           COALESCE(la.any_execution_verified, false) AS any_execution_verified,
           COALESCE(la.any_failed_or_quarantined, false) AS any_failed_or_quarantined
      FROM public.winner_firm_scores_current wfs
      JOIN public.winners w ON w.id = wfs.winner_id
      JOIN public.runs r
        ON r.id = w.run_id
       AND r.optimization_mode = w.winner_mode
      LEFT JOIN live_agg la ON la.winner_id = w.id
      LEFT JOIN selected_ftb ftb ON ftb.winner_id = w.id
     WHERE w.status != 'disqualified'
       AND w.winner_mode IN ('eval', 'pa')
       AND wfs.economic_optimization_mode = w.winner_mode
       AND w.sl_floor_status = 'pass'
       AND w.edge_status IS DISTINCT FROM 'edge_rejected'
       AND w.edge_status IS DISTINCT FROM 'edge_rejected_final'
       AND wfs.error_message IS NULL
       AND (wfs.firm <> 'apex'
            OR CASE w.winner_mode
                 WHEN 'eval' THEN wfs.eval_score
                 WHEN 'pa' THEN wfs.pa_score
               END > 0)
)
SELECT winner_id, firm, winner_name, strategy_type_id, instrument_id, winner_mode,
       profit_factor, max_drawdown, best_session, session_verdict_kind, session_grid_version,
       session_oos_pvalue, oos_trade_count, trades_per_tradeable_day, news_safe, news_pct_pnl,
       contract_compatible, eval_score, pa_score, ft_graduated_eval_at, ft_graduated_pa_at,
       ft_forward_score_eval, ft_forward_score_pa, ft_sim_trade_count, ft_status, live_seat_count,
       current_grid_version, stale_session,
       CASE WHEN session_verdict_kind IS NULL THEN 'not_scored'
            WHEN session_verdict_kind = 'discovered' AND stale_session IS FALSE THEN 'passed'
            WHEN session_verdict_kind = 'discovered' AND stale_session IS TRUE THEN 'pending'
            ELSE 'failed' END AS gate_session,
       CASE WHEN trades_per_tradeable_day IS NULL THEN 'not_scored'
            WHEN trades_per_tradeable_day >= 1.0 THEN 'passed' ELSE 'failed' END AS gate_daily,
       CASE WHEN has_forward_test_row IS FALSE THEN 'not_scored'
            WHEN ft_graduated_eval_at IS NOT NULL OR ft_graduated_pa_at IS NOT NULL THEN 'passed'
            ELSE 'pending' END AS gate_forward_test,
       CASE WHEN has_live_seat IS FALSE THEN 'not_scored'
            WHEN any_execution_verified IS TRUE THEN 'passed'
            WHEN any_failed_or_quarantined IS TRUE THEN 'failed' ELSE 'pending' END AS gate_execution_verified,
       CASE WHEN news_safe IS NULL THEN 'not_scored' WHEN news_safe THEN 'passed' ELSE 'failed' END AS gate_news_safe,
       CASE WHEN contract_compatible IS NULL THEN 'not_scored' WHEN contract_compatible THEN 'passed' ELSE 'failed' END AS gate_contract_compatible,
       account_size, eval_pass_rate, pa_survival_rate, eval_avg_days, pa_avg_cycles,
       scored_at, data_end_timestamp, sl_floor_status, edge_status,
       economic_publication_epoch_key
  FROM base;

COMMENT ON VIEW public.candidate_leaderboard IS
    'Issue #1899: deployable candidates are sourced exclusively from the active corrected economic epoch; no legacy or run-score fallback.';

DO $$
DECLARE role_name TEXT;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['ralph', 'dora_ro'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format('GRANT SELECT ON public.candidate_leaderboard TO %I', role_name);
        END IF;
    END LOOP;
END $$;

COMMIT;
