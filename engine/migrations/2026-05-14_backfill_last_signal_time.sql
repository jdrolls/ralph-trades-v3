-- Issue #236: Backfill live_strategies.last_signal_time from live_positions.opened_at
--
-- Root cause: load_strategies() omitted last_signal_time from the SELECT, so
-- every reload (every 60s when fingerprint changes) and every restart rebuilt
-- LiveStrategy with the dataclass default of None. The next _save_strategy_state
-- call overwrote the DB column to NULL.
--
-- 14 of 16 enabled strategies showed NULL despite dozens of closed positions
-- each — breaking the Gate 8 silent-since-deployment detector (PR #222).
--
-- This migration backfills the column from live_positions.opened_at, which is
-- the closest available proxy for actual signal time (a position opens within
-- seconds of the executor acting on a signal).
--
-- IDEMPOTENT: the `last_signal_time IS NULL` guard ensures re-running the
-- migration after the fix lands does NOT overwrite genuine writes that
-- accumulated between deploys.
--
-- Run on dora: PGPASSWORD=ralph psql -h localhost -U ralph -d ralph \
--                -f engine/migrations/2026-05-14_backfill_last_signal_time.sql
--
-- Verify after: SELECT id, last_signal_time IS NULL AS still_null,
--                      last_signal_time
--               FROM live_strategies WHERE is_enabled = TRUE ORDER BY id;

UPDATE live_strategies ls
SET last_signal_time = sub.last_position_opened
FROM (
    SELECT live_strategy_id, MAX(opened_at) AS last_position_opened
    FROM live_positions
    GROUP BY live_strategy_id
) sub
WHERE sub.live_strategy_id = ls.id
  AND ls.last_signal_time IS NULL;
