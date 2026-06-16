-- heartbeat_seat.sql — synthetic "heartbeat safety" seat (AUTHOR ONLY).
--
-- ⚠️ DO NOT run this automatically. It is hand-applied by the operator, on dora,
--    in a flat-book window, AFTER reviewing every value below. It mutates prod
--    (winners / live_strategies / strategy_types).
--
-- WHAT IT CREATES (one idempotent transaction, safe to re-run):
--   1. a DISABLED strategy_types row 'heartbeat_safety' with active=FALSE
--      → the executor's load_strategies INNER JOINs strategy_types, so this row
--        MUST exist for the seat to load and for the time-exit gate to resolve
--        the type name == 'heartbeat_safety'. active=FALSE keeps it OUT of the
--        discovery loop, which samples `StrategyType WHERE active = True`
--        (engine/src/main.py:298). So it is reachable by the executor but invisible
--        to discovery — exactly the "keep it out of discovery" intent.
--   2. an ARCHIVED synthetic winners row (status='archived') carrying the bracket
--      + timing params in JSONB. status='archived' EXCLUDES it from BOTH scorers
--      that sweep winners (see the scorer-exclusion proof block below).
--   3. a DISABLED live_strategies seat (role='live', execution_status='grandfathered',
--      is_enabled=FALSE) on SimCT-Bulenox-2 (sim_account_id=34). grandfathered+role=live
--      EXCLUDES it from execution_verify AND satisfies the executor's real-seat
--      load predicate; is_enabled=FALSE keeps it dark until the operator flips it.
--
-- SCORER EXCLUSION — PROOF (filters read from the three scorer scripts):
--   • scripts/edge_validate.py (batch loader, ~line 567-569):
--         where = "WHERE status != 'archived'"
--         if not args.include_all_statuses:
--             where += " AND edge_status = 'discovered'"
--     → status='archived' is skipped. (Belt-and-suspenders, we also set
--       edge_status='edge_validated', so even an --include-all-statuses run that
--       only relaxes the edge_status clause still skips it via status != 'archived'.)
--   • scripts/refresh_winner_scores.py (both cohorts, ~line 653-666):
--         --live cohort:  ... WHERE ls.is_enabled = true AND w.status != 'archived'
--         full sweep:     ... FROM winners WHERE status != 'archived'
--     → status='archived' is skipped by the full sweep, AND is_enabled=FALSE on the
--       seat keeps it out of the --live cohort. Excluded by either path.
--   • scripts/execution_verify.py (cohort loader, ~line 1263-1265):
--         WHERE ls.execution_status IN ('pending','verifying')
--           AND ls.execution_status != 'grandfathered'
--           AND ls.role = 'bench'
--     → execution_status='grandfathered' AND role='live' is excluded twice over.
--
-- BRACKET-ATTACH GUARANTEE: tp_ticks=600 AND sl_ticks=100 (both > 0) live in
--   winners.parameters, which is what the executor reads for bracket sizing
--   (executor.py generate_signal: strategy.parameters.get("tp_ticks"/"sl_ticks")).
--   Both legs positive → the seat always takes the atomic place_bracket branch;
--   an SL-only (naked) order is impossible for this seat.

BEGIN;

-- 1. strategy_types: heartbeat_safety, INACTIVE (invisible to discovery).
--    id is a deterministic literal so re-runs are idempotent and the winners row
--    below can reference it without a lookup race.
INSERT INTO strategy_types (id, name, category, description, parameter_schema, active, created_at)
VALUES (
    'heartbeat_safety',
    'heartbeat_safety',
    'monitoring',
    'Deterministic clock-driven heartbeat-safety seat. No market edge. '
      || 'Fires one long per ET day at entry_time_et; force-flattened by the '
      || 'executor after max_hold_minutes. active=FALSE keeps it out of discovery.',
    '{}'::jsonb,
    FALSE,                     -- active=FALSE: NOT sampled by the discovery loop.
    now()
)
ON CONFLICT (id) DO UPDATE
    -- Re-assert the invariant fields on re-run; never flip active back on.
    SET name = EXCLUDED.name,
        category = EXCLUDED.category,
        active = FALSE;

-- 2 + 3. winners (archived) + live_strategies (disabled, grandfathered).
--    Guarded by NOT EXISTS on a stable identity (winner name) so re-running does
--    not create duplicate winners/seats. The winner id is generated once and
--    threaded into the live_strategies insert via CTE/RETURNING.
WITH existing_winner AS (
    SELECT id FROM winners WHERE name = 'Heartbeat Safety MNQ' LIMIT 1
),
new_winner AS (
    INSERT INTO winners (
        id, run_id, strategy_type_id, instrument_id, name,
        parameters, status, edge_status, winner_mode, live_enabled,
        contract_size, created_at
    )
    SELECT
        gen_random_uuid(),
        NULL,                                  -- synthetic: not born from a discovery run.
        'heartbeat_safety',                    -- FK -> strategy_types.id (created above).
        'MNQ.v.0',                             -- instruments.id (micro Nasdaq, CANONICAL .v.0 — executor INNER-JOINs instruments, plain 'MNQ' silently drops the seat).
        'Heartbeat Safety MNQ',
        jsonb_build_object(
            'entry_time_et', '09:35',          -- ET clock minute of the deterministic entry.
            'sl_ticks', 100,                   -- stop leg (ticks) — > 0, bracket guaranteed.
            'tp_ticks', 600,                   -- intentionally WIDE target — > 0, bracket guaranteed.
            'max_hold_minutes', 10,            -- executor force-flattens after this many minutes.
            'max_entries_per_day', 1           -- one heartbeat entry per day.
        ),
        'archived',                            -- EXCLUDES from edge_validate + refresh_winner_scores.
        'edge_validated',                      -- belt-and-suspenders: not 'discovered' → also skipped.
        NULL,                                  -- winner_mode: not an eval/pa discovery winner.
        FALSE,                                 -- live_enabled metadata FALSE.
        1.0,                                   -- 1 contract (MNQ, micro).
        now()
    WHERE NOT EXISTS (SELECT 1 FROM existing_winner)
    RETURNING id
),
winner_id AS (
    SELECT id FROM new_winner
    UNION ALL
    SELECT id FROM existing_winner
    LIMIT 1
)
INSERT INTO live_strategies (
    winner_id, sim_account_id, role, execution_status, is_enabled,
    contract_size, max_positions, daily_loss_limit, max_drawdown,
    session_start, session_end, trading_days,
    current_position, daily_pnl, total_pnl, historical_pnl,
    entry_timing_mode, created_at
)
SELECT
    (SELECT id FROM winner_id),
    34,                                        -- sim_account_id = SimCT-Bulenox-2.
    'live',                                    -- real seat (load predicate requires role/status pair).
    'grandfathered',                           -- satisfies executor predicate; excluded from execution_verify.
    FALSE,                                     -- is_enabled=FALSE → dark until operator flips it.
    1.0,                                       -- 1 contract.
    1,                                         -- one position at a time.
    200.0,                                     -- daily_loss_limit ($).
    600.0,                                     -- max_drawdown ($).
    TIME '09:30',                              -- RTH session window start (ET).
    TIME '16:00',                              -- RTH session window end (ET).
    'Mon,Tue,Wed,Thu,Fri',                     -- trading days.
    0, 0.0, 0.0, 0.0,                          -- flat runtime state.
    'signal_close',                            -- entry timing (matches CHECK default).
    now()
WHERE NOT EXISTS (
    -- Idempotency guard: skip if a seat already references this winner on sim 34.
    SELECT 1 FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    WHERE w.name = 'Heartbeat Safety MNQ' AND ls.sim_account_id = 34
);

COMMIT;

-- POST-APPLY SANITY (run read-only after COMMIT; should show one archived winner
-- and one disabled grandfathered seat, both correctly excluded from all scorers):
--   SELECT w.name, w.status, w.edge_status, ls.role, ls.execution_status, ls.is_enabled
--   FROM winners w JOIN live_strategies ls ON ls.winner_id = w.id
--   WHERE w.name = 'Heartbeat Safety MNQ';
