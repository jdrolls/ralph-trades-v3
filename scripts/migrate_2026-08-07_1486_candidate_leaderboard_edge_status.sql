-- Issue #1486 — candidate_leaderboard must respect L1 edge verdicts (epic #1469 follow-through).
--
-- The view has never referenced winners.edge_status: measured on the money-path DB
-- 2026-08-07 (post-#1474), 236,852 view rows joined to 209,161 edge_rejected winners,
-- 26,666 discovered, 1,025 edge_validated. Now that #1469 made L1 verdicts trustworthy
-- (provenance, clustered CI, regime DEFER, appeal path, June re-score applied), the
-- deployable-picks surface (dashboard leaderboard + FindStrategy) must respect them.
--
-- Change vs migrate_2026-08-06_candidate_leaderboard_sl_floor.sql (#1460), which this
-- supersedes: retain every branch, output column and gate, and add
--   1. `edge_status` as an exposed view column, and
--   2. a default EXCLUSION of the two rejected verdicts.
--
-- Filter shape — DENYLIST, not allowlist. `discovered` means "not yet decided", which is
-- not the same as rejected, so it stays visible; the same reasoning applies to any verdict
-- literal added to winners_edge_status_chk later. An allowlist (`IN ('discovered',
-- 'edge_validated')`) would silently drop a future literal out of the surface the day it
-- is introduced. `IS DISTINCT FROM` keeps the predicate NULL-safe even though the column
-- is currently NOT NULL DEFAULT 'discovered'.
--
-- Rejected rows are not "hidden" — they remain readable from `winners` directly; this view
-- is the deployable-candidate surface only, mirroring how #1460 treats sub-floor winners.
--
-- Migration order: apply migrate_2026-08-06_winners_sl_floor_status.sql and
-- migrate_2026-08-06_1473_edge_appeal.sql FIRST (this migration reads both columns).
\set ON_ERROR_STOP on

-- DB-safety preflight: echo the connection identity into the apply transcript BEFORE
-- any DDL. This drops a money-path view; ralph-discovery's :5432 is a TUNNEL to the
-- ralph-live DB (#1335), so "it's localhost" proves nothing about which database
-- this is. Read the output — it must be the database you intended.
SELECT current_database() AS applying_to_database, inet_server_port() AS server_port;

BEGIN;

-- Refuse to run against a schema that predates the columns this view now reads,
-- rather than emitting a view whose first SELECT explodes.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_name = 'winners' AND column_name = 'edge_status') THEN
    RAISE EXCEPTION '#1486 refused — winners.edge_status is missing; apply '
                    'migrate_2026-06-06_ft_verification_pipeline.sql first';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_name = 'winners' AND column_name = 'sl_floor_status') THEN
    RAISE EXCEPTION '#1486 refused — winners.sl_floor_status is missing; apply '
                    'migrate_2026-08-06_winners_sl_floor_status.sql first';
  END IF;
END $$;

-- DROP + CREATE (not CREATE OR REPLACE): the deployed view pins firm as
-- varchar(50); OR REPLACE cannot change a column's data type and aborts.
-- DROP without CASCADE fails loud if any dependent object exists.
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
     -- #1486: L1-rejected verdicts are not deployable candidates.
     AND w.edge_status IS DISTINCT FROM 'edge_rejected'
     AND w.edge_status IS DISTINCT FROM 'edge_rejected_final'
  UNION ALL
  SELECT w.id AS winner_id, 'apex'::varchar AS firm, w.name AS winner_name, w.strategy_type_id,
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
     -- #1486: L1-rejected verdicts are not deployable candidates.
     AND w.edge_status IS DISTINCT FROM 'edge_rejected'
     AND w.edge_status IS DISTINCT FROM 'edge_rejected_final'
     AND w.winner_mode IN ('eval', 'pa')
     AND COALESCE(r.optimization_score, w.apex_potential_score) IS NOT NULL
     AND COALESCE(r.optimization_score, w.apex_potential_score) > 0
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
  'Issue #1460/#1486: deployable candidate surface; only winners with persisted sl_floor_status=pass '
  'and an edge_status other than edge_rejected/edge_rejected_final are included.';
COMMENT ON COLUMN candidate_leaderboard.data_end_timestamp IS
  'Issue #941: freshness data_end source. Non-Apex = winner_firm_scores.data_end_timestamp; Apex = winners.fresh_data_end.';
COMMENT ON COLUMN candidate_leaderboard.scored_at IS
  'Score freshness timestamp. Non-Apex = winner_firm_scores.scored_at; Apex = winners.fresh_score_at.';
COMMENT ON COLUMN candidate_leaderboard.edge_status IS
  'Issue #1486: winners.edge_status passthrough. The view default-EXCLUDES edge_rejected and '
  'edge_rejected_final, so surfaced values are discovered (not yet decided) or edge_validated — '
  'plus any future non-rejected literal, since the filter is a denylist.';

DO $$
DECLARE
  has_view boolean;
  missing text;
  leaked bigint;
BEGIN
  SELECT EXISTS (
    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.relkind = 'v' AND c.relname = 'candidate_leaderboard'
       AND n.nspname = current_schema()
  ) INTO has_view;
  IF NOT has_view THEN
    RAISE EXCEPTION 'candidate_leaderboard view missing after CREATE';
  END IF;

  SELECT string_agg(col, ', ') INTO missing
  FROM unnest(ARRAY[
    'sl_floor_status','edge_status',
    'eval_pass_rate','pa_survival_rate','eval_avg_days','pa_avg_cycles','scored_at','data_end_timestamp'
  ]) AS col
  WHERE NOT EXISTS (
    SELECT 1 FROM information_schema.columns
     WHERE table_name = 'candidate_leaderboard' AND column_name = col
  );
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'candidate_leaderboard missing columns: %', missing;
  END IF;

  -- Behavioural self-verify: the exclusion must actually hold on the data the view
  -- was just created over, not merely exist as a predicate in the definition.
  SELECT COUNT(*) INTO leaked FROM candidate_leaderboard
   WHERE edge_status IN ('edge_rejected', 'edge_rejected_final');
  IF leaked > 0 THEN
    RAISE EXCEPTION '#1486 self-verify failed — % rejected-verdict row(s) still visible in candidate_leaderboard', leaked;
  END IF;

  RAISE NOTICE 'candidate_leaderboard #1486 edge_status self-verify OK';
END $$;
COMMIT;
