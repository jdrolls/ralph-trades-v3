-- Issue #1683 — make the deployable candidate surface reject stale session scores.
--
-- This migration is intentionally read-only with respect to candidate rows. It
-- adds audit columns to the regenerable winner_firm_scores cache and replaces
-- candidate_leaderboard with the same #1486 definition plus a fail-closed
-- session-contract gate:
--   * Apex-native rows require current runs/winners metric metadata and the
--     current raw-results session contract.
--   * Non-Apex rows require the current firm score version and populated
--     session-calendar metadata.
--
-- Existing rows that predate #1683 remain in their source tables but are not
-- deployable candidates until the existing re-score jobs regenerate them.

\set ON_ERROR_STOP on

SELECT current_database() AS applying_to_database, inet_server_port() AS server_port;

BEGIN;

ALTER TABLE winner_firm_scores
    ADD COLUMN IF NOT EXISTS session_calendar_id TEXT,
    ADD COLUMN IF NOT EXISTS session_calendar_version TEXT,
    ADD COLUMN IF NOT EXISTS simulation_contract_version TEXT,
    ADD COLUMN IF NOT EXISTS entry_window_version TEXT,
    ADD COLUMN IF NOT EXISTS early_closes_version TEXT,
    ADD COLUMN IF NOT EXISTS evaluation_expiry_version TEXT,
    ADD COLUMN IF NOT EXISTS evaluation_expiry_days INTEGER,
    ADD COLUMN IF NOT EXISTS payout_qualifying_rule_version TEXT,
    ADD COLUMN IF NOT EXISTS payout_qualifying_days INTEGER,
    ADD COLUMN IF NOT EXISTS payout_min_day_profit DOUBLE PRECISION;

COMMENT ON COLUMN winner_firm_scores.session_calendar_id IS
    '#1683: trading-session calendar identity used by the firm simulation.';
COMMENT ON COLUMN winner_firm_scores.session_calendar_version IS
    '#1683: version of the trading-session calendar used by the firm simulation.';
COMMENT ON COLUMN winner_firm_scores.simulation_contract_version IS
    '#1683: version of the firm simulation rule contract.';
COMMENT ON COLUMN winner_firm_scores.entry_window_version IS
    '#1683: version of the permitted entry/close window contract.';
COMMENT ON COLUMN winner_firm_scores.early_closes_version IS
    '#1683: version of the early-close schedule used by the simulation.';
COMMENT ON COLUMN winner_firm_scores.evaluation_expiry_version IS
    '#1683: version of the evaluation-expiry rule contract.';
COMMENT ON COLUMN winner_firm_scores.evaluation_expiry_days IS
    '#1683: evaluation expiry days used by the simulation.';
COMMENT ON COLUMN winner_firm_scores.payout_qualifying_rule_version IS
    '#1683: version of the payout qualifying-day rule contract.';
COMMENT ON COLUMN winner_firm_scores.payout_qualifying_days IS
    '#1683: payout qualifying-day count used by the simulation.';
COMMENT ON COLUMN winner_firm_scores.payout_min_day_profit IS
    '#1683: minimum profit per payout qualifying day used by the simulation.';

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_name = 'runs' AND column_name = 'metric_version') THEN
    RAISE EXCEPTION '#1683 refused — runs.metric_version is missing; apply the #1681 migration first';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_name = 'winners' AND column_name = 'metric_version') THEN
    RAISE EXCEPTION '#1683 refused — winners.metric_version is missing; apply the #1681 migration first';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_name = 'winner_firm_scores' AND column_name = 'score_version') THEN
    RAISE EXCEPTION '#1683 refused — winner_firm_scores.score_version is missing';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_name = 'candidate_leaderboard') THEN
    RAISE EXCEPTION '#1683 refused — candidate_leaderboard is missing; apply the current candidate leaderboard migration first';
  END IF;
END $$;

-- DROP + CREATE matches the established candidate-leaderboard migration
-- pattern.  DROP without CASCADE fails loudly if an unexpected database
-- dependency would make this contract replacement unsafe.
DROP VIEW IF EXISTS candidate_leaderboard;
CREATE VIEW candidate_leaderboard AS
WITH live_agg AS (
  SELECT ls.winner_id, COUNT(*)::integer AS live_seat_count,
         BOOL_OR(ls.execution_status = 'execution_verified') AS any_execution_verified,
         BOOL_OR(ls.execution_status IN ('exec_failed', 'quarantined')) AS any_failed_or_quarantined
    FROM live_strategies ls GROUP BY ls.winner_id
), selected_ftb AS (
  SELECT DISTINCT ON (ftb.winner_id) ftb.winner_id,
         ftb.graduated_eval_at AS ft_graduated_eval_at, ftb.graduated_pa_at AS ft_graduated_pa_at,
         ftb.forward_score_eval AS ft_forward_score_eval, ftb.forward_score_pa AS ft_forward_score_pa,
         ftb.sim_trade_count AS ft_sim_trade_count, ftb.status AS ft_status
    FROM forward_test_bench ftb
   ORDER BY ftb.winner_id,
            (ftb.status IS DISTINCT FROM 'retired' AND ftb.status IS DISTINCT FROM 'failed') DESC,
            ftb.enrolled_at DESC
), base AS (
  SELECT w.id AS winner_id, wfs.firm, w.name AS winner_name, w.strategy_type_id, w.instrument_id,
         w.winner_mode, w.sl_floor_status, w.edge_status, r.profit_factor, r.max_drawdown, w.best_session,
         w.session_verdict_kind, w.session_grid_version, w.session_oos_pvalue, w.oos_trade_count,
         w.trades_per_tradeable_day, wfs.news_safe, wfs.news_pct_pnl, wfs.contract_compatible,
         wfs.eval_score, wfs.pa_score, wfs.account_size, wfs.eval_pass_rate, wfs.pa_survival_rate,
         wfs.eval_avg_days, wfs.pa_avg_cycles, wfs.scored_at, wfs.data_end_timestamp,
         ftb.ft_graduated_eval_at, ftb.ft_graduated_pa_at, ftb.ft_forward_score_eval,
         ftb.ft_forward_score_pa, ftb.ft_sim_trade_count, ftb.ft_status,
         COALESCE(la.live_seat_count, 0)::integer AS live_seat_count,
         current_session_grid_version() AS current_grid_version,
         (w.session_grid_version IS DISTINCT FROM current_session_grid_version()) AS stale_session,
         (ftb.winner_id IS NOT NULL) AS has_forward_test_row, (la.winner_id IS NOT NULL) AS has_live_seat,
         COALESCE(la.any_execution_verified, false) AS any_execution_verified,
         COALESCE(la.any_failed_or_quarantined, false) AS any_failed_or_quarantined
    FROM winner_firm_scores wfs
    JOIN winners w ON w.id = wfs.winner_id
    JOIN runs r ON r.id = w.run_id
    LEFT JOIN live_agg la ON la.winner_id = w.id
    LEFT JOIN selected_ftb ftb ON ftb.winner_id = w.id
   WHERE w.status != 'disqualified' AND wfs.firm <> 'apex' AND w.sl_floor_status = 'pass'
     AND w.edge_status IS DISTINCT FROM 'edge_rejected'
     AND w.edge_status IS DISTINCT FROM 'edge_rejected_final'
     AND wfs.score_version = 8
     AND wfs.error_message IS NULL
     AND wfs.session_calendar_id = 'cme-globex'
     AND wfs.session_calendar_version = 'cme-globex-session-v1'
     AND wfs.simulation_contract_version = 'firm-simulation-v1'
     AND wfs.entry_window_version = 'apex-entry-window-v1'
     AND wfs.early_closes_version = 'apex-early-closes-v1'
     AND wfs.evaluation_expiry_version = 'apex-eval-expiry-v1'
     AND wfs.evaluation_expiry_days = 30
     AND wfs.payout_qualifying_rule_version = 'apex-pa-qualifying-day-v1'
     AND wfs.payout_qualifying_days > 0
     AND wfs.payout_min_day_profit >= 0
  UNION ALL
  SELECT w.id AS winner_id, CAST('apex' AS varchar) AS firm, w.name AS winner_name, w.strategy_type_id,
         w.instrument_id, w.winner_mode, w.sl_floor_status, w.edge_status, r.profit_factor, r.max_drawdown,
         w.best_session, w.session_verdict_kind, w.session_grid_version, w.session_oos_pvalue,
         w.oos_trade_count, w.trades_per_tradeable_day, TRUE::boolean AS news_safe,
         NULL::double precision AS news_pct_pnl, TRUE::boolean AS contract_compatible,
         CASE WHEN w.winner_mode = 'eval' THEN COALESCE(r.optimization_score, w.apex_potential_score) ELSE NULL END::double precision AS eval_score,
         CASE WHEN w.winner_mode = 'pa' THEN COALESCE(r.optimization_score, w.apex_potential_score) ELSE NULL END::double precision AS pa_score,
         50000::integer AS account_size, w.apex_pass_rate::double precision AS eval_pass_rate,
         NULL::double precision AS pa_survival_rate, w.apex_avg_days::double precision AS eval_avg_days,
         NULL::double precision AS pa_avg_cycles, w.fresh_score_at AS scored_at, w.fresh_data_end AS data_end_timestamp,
         ftb.ft_graduated_eval_at, ftb.ft_graduated_pa_at, ftb.ft_forward_score_eval,
         ftb.ft_forward_score_pa, ftb.ft_sim_trade_count, ftb.ft_status,
         COALESCE(la.live_seat_count, 0)::integer AS live_seat_count,
         current_session_grid_version() AS current_grid_version,
         (w.session_grid_version IS DISTINCT FROM current_session_grid_version()) AS stale_session,
         (ftb.winner_id IS NOT NULL) AS has_forward_test_row, (la.winner_id IS NOT NULL) AS has_live_seat,
         COALESCE(la.any_execution_verified, false) AS any_execution_verified,
         COALESCE(la.any_failed_or_quarantined, false) AS any_failed_or_quarantined
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    LEFT JOIN live_agg la ON la.winner_id = w.id
    LEFT JOIN selected_ftb ftb ON ftb.winner_id = w.id
   WHERE w.status != 'disqualified' AND w.sl_floor_status = 'pass'
     AND w.edge_status IS DISTINCT FROM 'edge_rejected'
     AND w.edge_status IS DISTINCT FROM 'edge_rejected_final'
     AND w.winner_mode IN ('eval', 'pa')
     AND COALESCE(r.optimization_score, w.apex_potential_score) IS NOT NULL
     AND COALESCE(r.optimization_score, w.apex_potential_score) > 0
     AND r.metric_version = 'session-return-v2'
     AND w.metric_version = 'session-return-v2'
     AND r.raw_results->'metric_contract'->>'metric_version' = 'session-return-v2'
     AND r.raw_results->'metric_contract'->>'trading_session_calendar_id' = 'cme-globex'
     AND r.raw_results->'metric_contract'->>'trading_session_calendar_version' = 'cme-globex-session-v1'
     AND r.raw_results->'v5'->'simulation_contract'->>'simulation_contract_version' = 'apex-simulation-v1'
     AND r.raw_results->'v5'->'simulation_contract'->'entry_window'->>'version' = 'apex-entry-window-v1'
     AND r.raw_results->'v5'->'simulation_contract'->'entry_window'->>'early_closes_version' = 'apex-early-closes-v1'
     AND r.raw_results->'v5'->'simulation_contract'->'evaluation_expiry'->>'version' = 'apex-eval-expiry-v1'
     AND (r.raw_results->'v5'->'simulation_contract'->'evaluation_expiry'->>'days')::integer = 30
     AND r.raw_results->'v5'->'simulation_contract'->'payout_qualifying_rule'->>'version' = 'apex-pa-qualifying-day-v1'
     AND (r.raw_results->'v5'->'simulation_contract'->'payout_qualifying_rule'->>'days')::integer > 0
     AND (r.raw_results->'v5'->'simulation_contract'->'payout_qualifying_rule'->>'minimum_profit')::double precision >= 0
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
       account_size, eval_pass_rate, pa_survival_rate, eval_avg_days, pa_avg_cycles, scored_at, data_end_timestamp,
       sl_floor_status, edge_status
  FROM base;

COMMENT ON VIEW candidate_leaderboard IS
  'Issue #1683: deployable candidates require the current session/metric contract; stale rows remain in source tables for re-scoring.';

DO $$
DECLARE
  leaked bigint;
BEGIN
  SELECT COUNT(*) INTO leaked
    FROM candidate_leaderboard cl
    JOIN winners w ON w.id = cl.winner_id
    JOIN runs r ON r.id = w.run_id
    LEFT JOIN winner_firm_scores wfs
      ON wfs.winner_id = cl.winner_id
     AND wfs.firm = cl.firm
     AND wfs.account_size = cl.account_size
   WHERE (cl.firm = 'apex' AND (
            r.metric_version IS DISTINCT FROM 'session-return-v2'
         OR w.metric_version IS DISTINCT FROM 'session-return-v2'
         OR r.raw_results->'metric_contract'->>'trading_session_calendar_id' IS DISTINCT FROM 'cme-globex'
         OR r.raw_results->'metric_contract'->>'trading_session_calendar_version' IS DISTINCT FROM 'cme-globex-session-v1'
         OR r.raw_results->'v5'->'simulation_contract'->>'simulation_contract_version' IS DISTINCT FROM 'apex-simulation-v1'
         OR r.raw_results->'v5'->'simulation_contract'->'entry_window'->>'version' IS DISTINCT FROM 'apex-entry-window-v1'
         OR r.raw_results->'v5'->'simulation_contract'->'entry_window'->>'early_closes_version' IS DISTINCT FROM 'apex-early-closes-v1'
         OR r.raw_results->'v5'->'simulation_contract'->'evaluation_expiry'->>'version' IS DISTINCT FROM 'apex-eval-expiry-v1'
         OR (r.raw_results->'v5'->'simulation_contract'->'evaluation_expiry'->>'days')::integer IS DISTINCT FROM 30
         OR r.raw_results->'v5'->'simulation_contract'->'payout_qualifying_rule'->>'version' IS DISTINCT FROM 'apex-pa-qualifying-day-v1'
         OR (r.raw_results->'v5'->'simulation_contract'->'payout_qualifying_rule'->>'days')::integer <= 0
         OR (r.raw_results->'v5'->'simulation_contract'->'payout_qualifying_rule'->>'minimum_profit')::double precision < 0
         ))
      OR (cl.firm <> 'apex' AND (
         wfs.score_version IS DISTINCT FROM 8
         OR wfs.error_message IS NOT NULL
         OR wfs.session_calendar_id IS DISTINCT FROM 'cme-globex'
         OR wfs.session_calendar_version IS DISTINCT FROM 'cme-globex-session-v1'
         OR wfs.simulation_contract_version IS DISTINCT FROM 'firm-simulation-v1'
         OR wfs.entry_window_version IS DISTINCT FROM 'apex-entry-window-v1'
         OR wfs.early_closes_version IS DISTINCT FROM 'apex-early-closes-v1'
         OR wfs.evaluation_expiry_version IS DISTINCT FROM 'apex-eval-expiry-v1'
         OR wfs.evaluation_expiry_days IS DISTINCT FROM 30
         OR wfs.payout_qualifying_rule_version IS DISTINCT FROM 'apex-pa-qualifying-day-v1'
         OR wfs.payout_qualifying_days IS NULL OR wfs.payout_qualifying_days <= 0
         OR wfs.payout_min_day_profit IS NULL OR wfs.payout_min_day_profit < 0
         ));
  IF leaked > 0 THEN
    RAISE EXCEPTION '#1683 self-verify failed — % stale-contract row(s) visible', leaked;
  END IF;
  RAISE NOTICE '#1683 session-contract candidate gate self-verify OK';
END $$;

COMMIT;
