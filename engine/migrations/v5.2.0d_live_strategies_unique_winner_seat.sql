-- v5.2.0d — unique index on live_strategies(winner_id, sim_account_id)
--
-- Source: HANDOFF-2026-05-15C-RECONCILIATION.md Phantom-7 design decision.
-- Issue: #259
--
-- WHY: refresh_bench.tryEnrollOne uses ON CONFLICT (winner_id, sim_account_id) DO NOTHING
-- as a double-deploy guard for GRADUATE_PA-on-already-graduated rows. This requires a
-- unique index. Without it, ON CONFLICT errors out.
--
-- Live verification (2026-05-15): no live_positions are open right now (16 active
-- strategies all flat post-close), so CREATE UNIQUE INDEX is safe inside a single txn
-- — no CONCURRENTLY needed.

BEGIN;

CREATE UNIQUE INDEX IF NOT EXISTS uniq_live_strategies_winner_seat
    ON live_strategies(winner_id, sim_account_id);

COMMIT;
