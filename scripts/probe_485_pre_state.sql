-- #485 AC8 — read-only information_schema existence + row-COUNT probe.
-- Run against the LIVE ralph DB BEFORE applying migrate_2026-06-06_ft_verification_pipeline.sql
-- to capture the pre-state (new columns absent, backfill scope). Read-only — safe any time.
--   cat scripts/probe_485_pre_state.sql | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -"
--
-- Captured pre-apply on 2026-06-06 (live ralph DB):
--   winners_new_cols_present          = 0   (none of the 6 new winners columns exist yet)
--   live_strategies_new_cols_present  = 0   (none of the 9 new live_strategies columns exist yet)
--   ft_pipeline_config_present        = 0   (config table does not exist yet)
--   total_winners                     = 15867  (all get discovery_data_end backfilled)
--   total_live_strategies             = 195
--   live_enabled_grandfather_targets  = 7   (currently role='live' AND is_enabled → 'grandfathered')
--   bench_rows_with_training_end      = 118  (backfill source for winners.discovery_data_end)

\echo '=== #485 AC8 pre-state probe (live ralph DB, read-only) ==='
\echo '--- new columns/table must NOT exist yet (expect 0 / 0 / 0 pre-apply) ---'
SELECT count(*) AS winners_new_cols_present FROM information_schema.columns
 WHERE table_schema='public' AND table_name='winners'
   AND column_name IN ('edge_status','edge_validated_at','oos_trade_count','oos_expectancy','oos_ci_low','discovery_data_end');
SELECT count(*) AS live_strategies_new_cols_present FROM information_schema.columns
 WHERE table_schema='public' AND table_name='live_strategies'
   AND column_name IN ('execution_status','execution_verified_at','t0_count','t1_count','t2_count','matched_trades','regime_buckets_covered','pnl_gap','fail_reason');
SELECT count(*) AS ft_pipeline_config_present FROM information_schema.tables
 WHERE table_schema='public' AND table_name='ft_pipeline_config';
\echo '--- row counts the migration will touch (backfill scope) ---'
SELECT (SELECT count(*) FROM winners) AS total_winners,
       (SELECT count(*) FROM live_strategies) AS total_live_strategies,
       (SELECT count(*) FROM live_strategies WHERE role='live' AND is_enabled=true) AS live_enabled_grandfather_targets,
       (SELECT count(*) FROM forward_test_bench WHERE backtest_training_end_date IS NOT NULL) AS bench_rows_with_training_end;
