\set ON_ERROR_STOP on
SET search_path TO public;

-- Issue #1901 (GAP-1) — a winner referenced by a live seat is frozen.
--
-- #1901 requires that "mutable current winner parameters cannot become the
-- historical reference for an existing account" and that "refreshes, restarts
-- and new-account rerankings do not replace it or change its exits". Until now
-- winners.parameters was immutable only by convention: the executor reloads
-- the CURRENT winners row on every load_strategies(), so an UPDATE of a live
-- seat's winner would silently change what that seat trades.
--
-- This trigger makes the convention a database invariant. A BEFORE UPDATE
-- on winners raises when an execution-relevant column actually changes
-- (IS DISTINCT FROM; a no-op rewrite is allowed) for a winner referenced by
-- ANY live_strategies row, enabled or not.
--
-- Frozen columns = the winners columns the frozen execution contract
-- (engine/src/live/execution_contract.py, `executable` section) and the live
-- executor (executor.py load_strategies) read, minus research-only columns
-- that have legitimate post-assignment writers:
--   frozen:   parameters, strategy_type_id, instrument_id, base_timeframe,
--             required_timeframes, contract_size, run_id, rule_version, name
--   NOT frozen (no live path reads them; legitimate writers exist):
--     best_session, session_selected_window -> scripts/session_grid_score.py
--         re-rank research (writes live-seat winners via --strategy-id)
--     refined_run_id -> engine refinement (main.py) provenance link
--   Scores/metrics/status columns (fresh_*, recent_*, edge_*, live_enabled,
--   refinement_status, sl_floor_status, metrics_entry_model, ...) are never
--   frozen: they are evaluations of the strategy, not the strategy.
--
-- A deliberate correction of a frozen winner is a new winner row and a new
-- seat, not an edit. An owner-level emergency correction must disable this
-- trigger explicitly inside its own transaction (ALTER TABLE ... DISABLE
-- TRIGGER requires table ownership), which leaves an auditable statement.
--
-- `BEFORE UPDATE OF <cols>` scopes the trigger: bulk score refreshes that do
-- not name a frozen column never invoke it.
--
-- Apply as postgres. Idempotent: safe to re-apply.

BEGIN;

DO $$
BEGIN
    IF to_regclass('winners') IS NULL OR to_regclass('live_strategies') IS NULL THEN
        RAISE EXCEPTION '#1901 frozen-winner migration refused: winners/live_strategies missing';
    END IF;
END $$;

CREATE OR REPLACE FUNCTION prevent_live_referenced_winner_execution_change()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    changed text[] := ARRAY[]::text[];
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id THEN changed := changed || 'id'::text; END IF;
    IF NEW.parameters IS DISTINCT FROM OLD.parameters THEN changed := changed || 'parameters'::text; END IF;
    IF NEW.strategy_type_id IS DISTINCT FROM OLD.strategy_type_id THEN
        changed := changed || 'strategy_type_id'::text;
    END IF;
    IF NEW.instrument_id IS DISTINCT FROM OLD.instrument_id THEN changed := changed || 'instrument_id'::text; END IF;
    IF NEW.base_timeframe IS DISTINCT FROM OLD.base_timeframe THEN changed := changed || 'base_timeframe'::text; END IF;
    IF NEW.required_timeframes IS DISTINCT FROM OLD.required_timeframes THEN
        changed := changed || 'required_timeframes'::text;
    END IF;
    IF NEW.contract_size IS DISTINCT FROM OLD.contract_size THEN changed := changed || 'contract_size'::text; END IF;
    IF NEW.run_id IS DISTINCT FROM OLD.run_id THEN changed := changed || 'run_id'::text; END IF;
    IF NEW.rule_version IS DISTINCT FROM OLD.rule_version THEN changed := changed || 'rule_version'::text; END IF;
    IF NEW.name IS DISTINCT FROM OLD.name THEN changed := changed || 'name'::text; END IF;

    IF cardinality(changed) = 0 THEN
        RETURN NEW;
    END IF;
    IF EXISTS (SELECT 1 FROM live_strategies ls WHERE ls.winner_id = OLD.id) THEN
        RAISE EXCEPTION '#1901 winner % is referenced by live_strategies; frozen column(s) % cannot change',
            OLD.id, array_to_string(changed, ',')
            USING ERRCODE = 'check_violation',
                  HINT = 'A live seat''s strategy is frozen for its lifecycle: create a new winner row instead.';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS winners_frozen_live_reference ON winners;
CREATE TRIGGER winners_frozen_live_reference
    BEFORE UPDATE OF id, parameters, strategy_type_id, instrument_id, base_timeframe,
                     required_timeframes, contract_size, run_id, rule_version, name
    ON winners
    FOR EACH ROW EXECUTE FUNCTION prevent_live_referenced_winner_execution_change();

COMMENT ON FUNCTION prevent_live_referenced_winner_execution_change() IS
    'Issue #1901: execution-relevant winners columns are immutable once any live_strategies row references the winner.';

COMMIT;
