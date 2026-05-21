-- ============================================================================
-- v5.2.4_live_strategies_disable_open_position_guard.sql
-- Issue #340 (FU on #336 / PR #338) — H1: TOCTOU window violates gotcha #83
--
-- `eval_threshold_monitor.handle_eval_pass()` reads strategies + open-position
-- counts at L283 (Gate A), then runs the async broker-flat REST round-trip
-- (~1-5s) at L310 (Gate B), then UPDATE/disable at L370. Between L283 and
-- L370 the live executor can open a new `live_positions` row on one of those
-- strategies — when the disable lands at L370, it disables a strategy WITH
-- an open position. Exact gotcha #83 violation.
--
-- CLAUDE.md gotcha #83 (Critical Gotchas Inline):
--   "Never disable a `live_strategies` row that has an open `live_positions`
--    row — executor stops monitoring it, position becomes orphaned. Migration
--    `DO $$` block must raise if a position is open."
--
-- This migration backstops EVERY future writer (not just the monitor) with a
-- BEFORE UPDATE trigger on `live_strategies`. If any caller attempts the
-- transition (is_enabled true → false) while an open `live_positions` row
-- exists for that strategy, the UPDATE raises and the transaction aborts.
--
-- The eval-threshold monitor catches this exception in
-- `handle_eval_pass()` and emits a per-strategy REFUSE Telegram. Any other
-- writer (manual `psql`, future scripts) will see the raise as well — the
-- defense is centralized at the DB layer, not duplicated per call site.
-- ============================================================================

BEGIN;

CREATE OR REPLACE FUNCTION block_disable_live_strategy_with_open_position()
RETURNS TRIGGER AS $$
DECLARE
    open_position_count INTEGER;
BEGIN
    -- Only fire on the transition is_enabled true → false. Re-enabling a
    -- disabled strategy, or any non-disable UPDATE, passes through.
    IF NEW.is_enabled = false AND OLD.is_enabled = true THEN
        SELECT COUNT(*) INTO open_position_count
        FROM live_positions
        WHERE live_strategy_id = NEW.id
          AND closed_at IS NULL;

        IF open_position_count > 0 THEN
            RAISE EXCEPTION 'gotcha_83_violation: cannot disable live_strategies.id=% — % open live_positions row(s) exist (closed_at IS NULL). Close positions first, then disable.',
                NEW.id, open_position_count
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS live_strategies_block_disable_with_open_position
    ON live_strategies;
CREATE TRIGGER live_strategies_block_disable_with_open_position
    BEFORE UPDATE OF is_enabled ON live_strategies
    FOR EACH ROW
    EXECUTE FUNCTION block_disable_live_strategy_with_open_position();

COMMIT;

-- ===== Verification probe (after apply) ====================================
--
--   -- Should SUCCEED (no open positions):
--   UPDATE live_strategies SET is_enabled=false WHERE id=<id_with_no_open_pos>;
--
--   -- Should RAISE gotcha_83_violation:
--   --   Open a sim position on <strategy_id> first, then:
--   UPDATE live_strategies SET is_enabled=false WHERE id=<strategy_id>;
--   -- ERROR:  gotcha_83_violation: cannot disable live_strategies.id=<id>
--   --        — 1 open live_positions row(s) exist (closed_at IS NULL).
--
--   -- Re-enabling MUST pass (no guard on false → true):
--   UPDATE live_strategies SET is_enabled=true  WHERE id=<id>;
