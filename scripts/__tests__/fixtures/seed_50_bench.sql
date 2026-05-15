-- seed_50_bench.sql — fixture seed for the R5 load test (PRD §11 ISC).
--
-- Seeds 50 forward_test_bench rows distributed across 6 firms in 'testing'
-- status, plus the prerequisite winners + sim_accounts + runs + instruments
-- + forward_test_config rows. Designed for the local docker fixture at
-- 127.0.0.1:55432; refuses (via guard in caller) to run against dora prod.
--
-- Used by run_50_row_load_test.sh which times `bun refresh_bench.ts full
-- --firm=all` and asserts <60s end-to-end.

BEGIN;

-- ============================================================================
-- 1. forward_test_config: 6 firms, target_bench_size=10 each (room for 60).
-- ============================================================================
INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots, enabled, notes)
VALUES
    ('apex',     10, 6, 4, true, 'load-test fixture'),
    ('bulenox',  10, 6, 4, true, 'load-test fixture'),
    ('goat',     10, 6, 4, true, 'load-test fixture'),
    ('lucid',    10, 6, 4, true, 'load-test fixture'),
    ('mffu',     10, 6, 4, true, 'load-test fixture'),
    ('tradeify', 10, 6, 4, true, 'load-test fixture')
ON CONFLICT (firm) DO UPDATE
    SET target_bench_size = 10,
        target_pa_slots = 6,
        target_eval_slots = 4,
        enabled = true,
        notes = 'load-test fixture (overridden)';

-- ============================================================================
-- 2. instruments: ensure NQ/MNQ/CL/MCL/ES/MES/GC/SI exist + active.
-- ============================================================================
INSERT INTO instruments (id, symbol, tick_size, tick_value, point_value, fee, slippage_ticks, slippage_pessimistic_ticks, active)
VALUES
    ('NQ.v.0',  'NQ',  0.25, 5.0,  20.0, 4.0, 1, 2, true),
    ('MNQ.v.0', 'MNQ', 0.25, 0.5,  2.0,  1.5, 1, 2, true),
    ('CL.v.0',  'CL',  0.01, 10.0, 1000.0, 4.0, 1, 2, true),
    ('MCL.v.0', 'MCL', 0.01, 1.0,  100.0,  1.5, 1, 2, true),
    ('ES.v.0',  'ES',  0.25, 12.5, 50.0, 4.0, 1, 2, true),
    ('MES.v.0', 'MES', 0.25, 1.25, 5.0,  1.5, 1, 2, true),
    ('GC.v.0',  'GC',  0.10, 10.0, 100.0, 4.0, 1, 2, true),
    ('SI.v.0',  'SI',  0.005, 25.0, 5000.0, 4.0, 1, 2, true)
ON CONFLICT (id) DO UPDATE SET active = true;

-- Update next_roll_date well into the future so assertNoContractRoll passes.
UPDATE instruments
   SET next_roll_date = (CURRENT_DATE + INTERVAL '180 days')::date
 WHERE id IN ('NQ.v.0','MNQ.v.0','CL.v.0','MCL.v.0','ES.v.0','MES.v.0','GC.v.0','SI.v.0');

-- ============================================================================
-- 3. instrument_roll_calendar: stub a roll date 180d out for every instrument.
--    (assertNoContractRoll's 14-day pre-roll guard treats anything >14d away
--    as safe.)
-- ============================================================================
INSERT INTO instrument_roll_calendar (instrument_id, roll_date, source)
VALUES
    ('NQ.v.0',  (CURRENT_DATE + INTERVAL '180 days')::date, 'load-test-fixture'),
    ('MNQ.v.0', (CURRENT_DATE + INTERVAL '180 days')::date, 'load-test-fixture'),
    ('CL.v.0',  (CURRENT_DATE + INTERVAL '180 days')::date, 'load-test-fixture'),
    ('MCL.v.0', (CURRENT_DATE + INTERVAL '180 days')::date, 'load-test-fixture'),
    ('ES.v.0',  (CURRENT_DATE + INTERVAL '180 days')::date, 'load-test-fixture'),
    ('MES.v.0', (CURRENT_DATE + INTERVAL '180 days')::date, 'load-test-fixture'),
    ('GC.v.0',  (CURRENT_DATE + INTERVAL '180 days')::date, 'load-test-fixture'),
    ('SI.v.0',  (CURRENT_DATE + INTERVAL '180 days')::date, 'load-test-fixture')
ON CONFLICT DO NOTHING;

-- ============================================================================
-- 4. 50 sim_accounts with role='bench' (load_test_sa_001..050).
-- ============================================================================
INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
SELECT
    'load_test_sa_' || lpad(g::text, 3, '0') AS name,
    'LT-SA-' || lpad(g::text, 3, '0') AS tradovate_account_id,
    'demo' AS environment,
    true AS is_active,
    50000 AS balance,
    'bench' AS role
FROM generate_series(1, 50) AS g
ON CONFLICT DO NOTHING;

-- ============================================================================
-- 5. 50 runs + 50 winners with high apex_potential_score (load_test_w_001..050).
--    backtest_end is far in the past so assertNoLookAheadLeakage passes.
-- ============================================================================
-- runs has no UNIQUE on parameter_hash alone; idempotency handled by deleting
-- pre-existing load-test rows in caller setup. No ON CONFLICT here.
INSERT INTO runs (id, parameters, parameter_hash, backtest_start, backtest_end)
SELECT
    gen_random_uuid() AS id,
    '{}'::jsonb AS parameters,
    'load_test_run_hash_' || lpad(g::text, 3, '0') AS parameter_hash,
    (NOW() - INTERVAL '180 days') AS backtest_start,
    (NOW() - INTERVAL '60 days') AS backtest_end
FROM generate_series(1, 50) AS g;

INSERT INTO winners (
    id, run_id, strategy_type_id, instrument_id, parameters,
    net_profit, trials_at_discovery, status,
    apex_potential_score, trades_per_tradeable_day, name
)
SELECT
    gen_random_uuid() AS id,
    r.id AS run_id,
    -- Cycle through 5 strategy types so candidate diversity is realistic.
    (ARRAY['orb','donchian','bb_squeeze','stoch_pop','trend_mtf'])[1 + (g % 5)] AS strategy_type_id,
    -- Cycle through 8 instruments so seat assignment is realistic.
    (ARRAY['NQ.v.0','MNQ.v.0','CL.v.0','MCL.v.0','ES.v.0','MES.v.0','GC.v.0','SI.v.0'])[1 + (g % 8)] AS instrument_id,
    '{}'::jsonb AS parameters,
    5000 + (g * 100) AS net_profit,
    100 AS trials_at_discovery,
    'validated' AS status,
    (8000 + g)::numeric AS apex_potential_score,  -- 8001..8050, all distinct, well above bench-empty-firm threshold
    (1.5 + (g % 4) * 0.5)::numeric AS trades_per_tradeable_day,
    'LoadTest-' || lpad(g::text, 3, '0') AS name
FROM (
    SELECT id, ROW_NUMBER() OVER (ORDER BY parameter_hash) AS rn
    FROM runs
    WHERE parameter_hash LIKE 'load_test_run_hash_%'
) r
JOIN generate_series(1, 50) g ON g = r.rn
ON CONFLICT DO NOTHING;

-- ============================================================================
-- 6. live_strategies rows mapping each load-test winner to a load-test sim_account.
--    Required because forward_test_bench has FK to (winner_id, sim_account_id) via
--    the bench seat reservation pattern.
-- ============================================================================
INSERT INTO live_strategies (winner_id, sim_account_id, is_enabled, role, created_at, updated_at)
SELECT
    w.id AS winner_id,
    sa.id AS sim_account_id,
    true AS is_enabled,
    'bench' AS role,
    NOW() AS created_at,
    NOW() AS updated_at
FROM (
    SELECT id, ROW_NUMBER() OVER (ORDER BY name) AS rn
    FROM winners WHERE name LIKE 'LoadTest-%'
) w
JOIN (
    SELECT id, ROW_NUMBER() OVER (ORDER BY name) AS rn
    FROM sim_accounts WHERE name LIKE 'load_test_sa_%'
) sa ON sa.rn = w.rn
ON CONFLICT (winner_id, sim_account_id) DO UPDATE
    SET is_enabled = true, role = 'bench', updated_at = NOW();

-- ============================================================================
-- 7. 50 forward_test_bench rows in 'testing' status, distributed across 6 firms.
--    enrolled_at staggered over the past 30 days so update+graduate+retire have
--    realistic age distributions to walk.
-- ============================================================================
INSERT INTO forward_test_bench (
    winner_id, firm, sim_account_id, status,
    backtest_expectancy_per_trade,
    backtest_pa_score_at_enrollment,
    backtest_eval_score_at_enrollment,
    backtest_training_end_date,
    expected_weekly_trades,
    sim_trade_count, sim_session_count, sim_eligible_session_count,
    quarantine_events, dll_breaches,
    enrolled_at
)
SELECT
    w.id AS winner_id,
    -- 6 firms cycled; 50 / 6 = ~8 per firm.
    (ARRAY['apex','bulenox','goat','lucid','mffu','tradeify'])[1 + (rn % 6)] AS firm,
    sa.id AS sim_account_id,
    'testing' AS status,
    50.0 AS backtest_expectancy_per_trade,
    (8000 + rn)::numeric AS backtest_pa_score_at_enrollment,
    (8000 + rn)::numeric AS backtest_eval_score_at_enrollment,
    (CURRENT_DATE - INTERVAL '60 days')::date AS backtest_training_end_date,
    (10.0 + (rn % 5) * 2.0)::numeric AS expected_weekly_trades,
    -- sim_trade_count varies 0..30 so retirement-decay predicate has variance.
    (rn % 30)::int AS sim_trade_count,
    (rn % 21)::int AS sim_session_count,
    (rn % 21)::int AS sim_eligible_session_count,
    0 AS quarantine_events,
    0 AS dll_breaches,
    -- Stagger enrolled_at over 1..30 days back.
    NOW() - ((rn % 30) || ' days')::interval AS enrolled_at
FROM (
    SELECT
        w.id,
        sa.id AS sa_id,
        ROW_NUMBER() OVER (ORDER BY w.name) AS rn
    FROM winners w
    JOIN sim_accounts sa ON sa.name = REPLACE(LOWER(w.name), 'loadtest-', 'load_test_sa_')
    WHERE w.name LIKE 'LoadTest-%'
      AND sa.name LIKE 'load_test_sa_%'
) j
JOIN winners w ON w.id = j.id
JOIN sim_accounts sa ON sa.id = j.sa_id;
-- No ON CONFLICT: caller deletes pre-existing load-test rows in setup (idempotent at the script boundary, not the row boundary).

COMMIT;

-- ============================================================================
-- Sanity check (printed by caller via separate query).
-- ============================================================================
SELECT 'load_test_summary' AS metric,
       COUNT(*) FILTER (WHERE name LIKE 'LoadTest-%') AS load_test_winners,
       (SELECT COUNT(*) FROM sim_accounts WHERE name LIKE 'load_test_sa_%') AS load_test_sas,
       (SELECT COUNT(*) FROM forward_test_bench WHERE backtest_training_end_date = (CURRENT_DATE - INTERVAL '60 days')::date) AS load_test_bench_rows,
       (SELECT COUNT(*) FROM live_strategies WHERE role = 'bench') AS load_test_live_strategies
FROM winners;
