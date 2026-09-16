-- #1942: candidate_leaderboard is a diagnostic view over technically evaluable
-- corrected economics. Historical edge, session, SL, forward-test, news, and
-- assignment state are surfaced as diagnostics and do not remove a candidate
-- from the objective ranking. Rows with incomplete corrected economics remain
-- excluded and are reported by inventory reconciliation, never fabricated.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = public;
SET LOCAL lock_timeout = '3s';

DROP VIEW IF EXISTS public.candidate_leaderboard;
CREATE VIEW public.candidate_leaderboard AS
WITH selected_ftb AS (
    SELECT DISTINCT ON (ftb.winner_id)
           ftb.winner_id, ftb.graduated_eval_at AS ft_graduated_eval_at,
           ftb.graduated_pa_at AS ft_graduated_pa_at,
           ftb.forward_score_eval AS ft_forward_score_eval,
           ftb.forward_score_pa AS ft_forward_score_pa,
           ftb.sim_trade_count AS ft_sim_trade_count, ftb.status AS ft_status
      FROM public.forward_test_bench ftb
     ORDER BY ftb.winner_id, ftb.enrolled_at DESC
), live_agg AS (
    SELECT ls.winner_id, COUNT(*)::integer AS live_seat_count,
           BOOL_OR(ls.execution_status = 'execution_verified') AS any_execution_verified,
           BOOL_OR(ls.execution_status IN ('exec_failed', 'quarantined')) AS any_failed_or_quarantined
      FROM public.live_strategies ls GROUP BY ls.winner_id
), base AS (
    SELECT e.winner_id, e.firm, w.name AS winner_name, w.strategy_type_id,
           w.instrument_id, w.winner_mode, w.status AS winner_status,
           w.assignment_eligible, w.sl_floor_status, w.edge_status,
           r.profit_factor, r.max_drawdown,
           COALESCE(w.best_session, e.provenance->>'evaluated_session') AS best_session,
           w.session_verdict_kind, w.session_grid_version, w.session_oos_pvalue,
           w.oos_trade_count, w.trades_per_tradeable_day,
           wfs.news_safe, wfs.news_pct_pnl, wfs.contract_compatible,
           CASE WHEN jsonb_typeof(e.lifecycle_result->'pass_rate') = 'number'
                THEN (e.lifecycle_result->>'pass_rate')::double precision END AS eval_score,
           e.net_received_cash::double precision AS pa_score, e.account_size,
           CASE WHEN jsonb_typeof(e.lifecycle_result->'pass_rate') = 'number'
                THEN (e.lifecycle_result->>'pass_rate')::double precision END AS eval_pass_rate,
           CASE WHEN jsonb_typeof(e.lifecycle_result->'survival_rate') = 'number'
                THEN (e.lifecycle_result->>'survival_rate')::double precision END AS pa_survival_rate,
           CASE WHEN jsonb_typeof(e.lifecycle_result->'avg_days_to_pass') = 'number'
                THEN (e.lifecycle_result->>'avg_days_to_pass')::double precision END AS eval_avg_days,
           CASE WHEN jsonb_typeof(e.lifecycle_result->'mean_payout_count') = 'number'
                THEN (e.lifecycle_result->>'mean_payout_count')::double precision END AS pa_avg_cycles,
           e.evaluated_at AS scored_at, e.data_end_at AS data_end_timestamp,
           eme.epoch_key AS economic_publication_epoch_key,
           CASE WHEN e.stage = 'new_eval_attempt' THEN 'eval_pass_probability'
                ELSE 'pa_net_received_cash' END AS economic_objective_name,
           CASE WHEN e.stage = 'new_eval_attempt'
                THEN CASE WHEN jsonb_typeof(e.lifecycle_result->'pass_rate') = 'number'
                          THEN (e.lifecycle_result->>'pass_rate')::double precision END
                ELSE e.net_received_cash::double precision END AS economic_objective,
           ftb.ft_graduated_eval_at, ftb.ft_graduated_pa_at,
           ftb.ft_forward_score_eval, ftb.ft_forward_score_pa,
           ftb.ft_sim_trade_count, ftb.ft_status,
           COALESCE(la.live_seat_count, 0)::integer AS live_seat_count,
           public.current_session_grid_version() AS current_grid_version,
           (w.session_grid_version IS DISTINCT FROM public.current_session_grid_version()) AS stale_session,
           (ftb.winner_id IS NOT NULL) AS has_forward_test_row,
           (la.winner_id IS NOT NULL) AS has_live_seat,
           COALESCE(la.any_execution_verified, false) AS any_execution_verified,
           COALESCE(la.any_failed_or_quarantined, false) AS any_failed_or_quarantined,
           ROW_NUMBER() OVER (
             PARTITION BY e.winner_id, e.firm, e.account_size
             ORDER BY e.available_at DESC, e.evaluated_at DESC, e.id DESC
           ) AS evidence_ordinal
      FROM public.winner_economic_evaluations e
      JOIN public.opportunity_readable_epochs eme ON eme.id = e.epoch_id
      JOIN public.winners w ON w.id = e.winner_id
      JOIN public.runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
      LEFT JOIN public.winner_firm_scores_current wfs
        ON wfs.winner_id = e.winner_id AND wfs.firm = e.firm
       AND wfs.account_size = e.account_size
      LEFT JOIN live_agg la ON la.winner_id = w.id
      LEFT JOIN selected_ftb ftb ON ftb.winner_id = w.id
     WHERE e.integrity_status IN ('valid', 'partial')
       AND e.optimization_mode = w.winner_mode
       AND e.data_as_of <= clock_timestamp()
       AND e.available_at <= clock_timestamp()
       AND eme.data_as_of <= clock_timestamp()
       AND e.trader_cash_received IS NOT NULL
       AND e.account_withdrawal_debits IS NOT NULL
       AND e.total_fees IS NOT NULL
       AND e.net_received_cash IS NOT NULL
       AND e.sample_count IS NOT NULL
       AND ((w.winner_mode = 'eval' AND e.stage = 'new_eval_attempt')
         OR (w.winner_mode = 'pa' AND e.stage = 'fresh_pa_conditional'))
)
SELECT winner_id, firm, winner_name, strategy_type_id, instrument_id, winner_mode,
       winner_status, assignment_eligible, sl_floor_status, edge_status,
       profit_factor, max_drawdown, best_session, session_verdict_kind,
       session_grid_version, session_oos_pvalue, oos_trade_count,
       trades_per_tradeable_day, news_safe, news_pct_pnl, contract_compatible,
       eval_score, pa_score, account_size, eval_pass_rate, pa_survival_rate,
       eval_avg_days, pa_avg_cycles, scored_at, data_end_timestamp,
       economic_publication_epoch_key, economic_objective, economic_objective_name,
       ft_graduated_eval_at, ft_graduated_pa_at,
       ft_forward_score_eval, ft_forward_score_pa, ft_sim_trade_count, ft_status,
       live_seat_count, current_grid_version, stale_session,
       CASE WHEN session_verdict_kind IS NULL THEN 'not_scored'
            WHEN session_verdict_kind = 'discovered' AND stale_session IS FALSE THEN 'passed'
            WHEN session_verdict_kind = 'discovered' THEN 'pending' ELSE 'failed' END AS gate_session,
       CASE WHEN trades_per_tradeable_day IS NULL THEN 'not_scored'
            WHEN trades_per_tradeable_day >= 1.0 THEN 'passed' ELSE 'failed' END AS gate_daily,
       CASE WHEN has_forward_test_row IS FALSE THEN 'not_scored'
            WHEN ft_graduated_eval_at IS NOT NULL OR ft_graduated_pa_at IS NOT NULL THEN 'passed'
            ELSE 'pending' END AS gate_forward_test,
       CASE WHEN has_live_seat IS FALSE THEN 'not_scored'
            WHEN any_execution_verified THEN 'passed'
            WHEN any_failed_or_quarantined THEN 'failed' ELSE 'pending' END AS gate_execution_verified,
       CASE WHEN news_safe IS NULL THEN 'not_scored' WHEN news_safe THEN 'passed' ELSE 'failed' END AS gate_news_safe,
       CASE WHEN contract_compatible IS NULL THEN 'not_scored' WHEN contract_compatible THEN 'passed' ELSE 'failed' END AS gate_contract_compatible
  FROM base
 WHERE evidence_ordinal = 1;

COMMENT ON VIEW public.candidate_leaderboard IS
    '#1942 canonical diagnostic candidate ranking. Inclusion requires corrected economic identity and core cash evidence; historical verdicts and operational assignment state are diagnostics.';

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
