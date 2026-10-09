\set ON_ERROR_STOP on
SET search_path TO public;

-- Issue #1901 (part C) — persisted frozen execution contract per seat.
--
-- One row is one observed execution contract for one live_strategies row:
-- winner/run identity, parameters, instrument->contract mapping, sizing, bar
-- source/aggregation, session/calendar, order type/entry timing, bracket
-- rounding, position/reentry and strategy-native limits (the `executable`
-- section), the selection-time cost/fill identity (the `cost_model` section)
-- and links such as the archetype execution fingerprint (`links`).
--
-- The FIRST row per live_strategy_id is the historical reference. Mutable
-- current winner parameters therefore cannot silently become the reference
-- for an existing account: a later change produces a NEW row, never an edit.
--
-- Writers:
--   * the live executor, at load_strategies(), insert-if-absent, best-effort,
--     off the event loop (source = 'executor_load'). This is evidence only and
--     never gates trading.
--   * scripts/backfill_execution_contracts.py (source = 'backfill'). A backfill
--     row is NOT proof of selection-time state; it records the state observed
--     when the backfill ran.
--
-- Append-only: UPDATE / DELETE / TRUNCATE are rejected by trigger (this also
-- binds the table owner) and the runtime role gets SELECT + INSERT only.
-- Idempotent: safe to re-apply.

BEGIN;

DO $$
BEGIN
    IF to_regclass('live_strategies') IS NULL THEN
        RAISE EXCEPTION '#1901 migration refused: live_strategies is missing';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS live_strategy_execution_contracts (
    id                        BIGSERIAL PRIMARY KEY,
    live_strategy_id          INTEGER NOT NULL REFERENCES live_strategies(id),
    schema_version            TEXT NOT NULL
        CHECK (schema_version ~ '^live-execution-contract/v[0-9]+$'),
    contract_hash             TEXT NOT NULL CHECK (contract_hash ~ '^sha256:[0-9a-f]{64}$'),
    executable_hash           TEXT NOT NULL CHECK (executable_hash ~ '^sha256:[0-9a-f]{64}$'),
    cost_hash                 TEXT NOT NULL CHECK (cost_hash ~ '^sha256:[0-9a-f]{64}$'),
    contract                  JSONB NOT NULL CHECK (jsonb_typeof(contract) = 'object'),
    source                    TEXT NOT NULL CHECK (source IN ('executor_load', 'backfill')),
    recorded_by               TEXT NOT NULL CHECK (length(trim(recorded_by)) > 0),
    -- #1943 live_strategy_configuration_fingerprint observed when this row was
    -- first written. Not part of contract_hash: it also covers follower
    -- accounts, which change during an account lifecycle.
    configuration_fingerprint TEXT,
    winner_id                 UUID,
    recorded_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT live_strategy_execution_contracts_seat_hash_unique
        UNIQUE (live_strategy_id, contract_hash)
);

CREATE INDEX IF NOT EXISTS idx_live_strategy_execution_contracts_seat_recorded
    ON live_strategy_execution_contracts (live_strategy_id, recorded_at, id);

CREATE OR REPLACE FUNCTION prevent_live_strategy_execution_contract_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '#1901 live_strategy_execution_contracts is append-only';
END $$;

DROP TRIGGER IF EXISTS live_strategy_execution_contracts_immutable
    ON live_strategy_execution_contracts;
CREATE TRIGGER live_strategy_execution_contracts_immutable
    BEFORE UPDATE OR DELETE ON live_strategy_execution_contracts
    FOR EACH ROW EXECUTE FUNCTION prevent_live_strategy_execution_contract_mutation();
DROP TRIGGER IF EXISTS live_strategy_execution_contracts_no_truncate
    ON live_strategy_execution_contracts;
CREATE TRIGGER live_strategy_execution_contracts_no_truncate
    BEFORE TRUNCATE ON live_strategy_execution_contracts
    FOR EACH STATEMENT EXECUTE FUNCTION prevent_live_strategy_execution_contract_mutation();

-- Prod applies migrations as postgres; the services connect as ralph. Keep the
-- block portable for isolated tests where the role may be absent.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
        REVOKE ALL ON TABLE live_strategy_execution_contracts FROM ralph;
        GRANT SELECT, INSERT ON TABLE live_strategy_execution_contracts TO ralph;
        GRANT USAGE, SELECT ON SEQUENCE live_strategy_execution_contracts_id_seq TO ralph;
    END IF;
END $$;

COMMENT ON TABLE live_strategy_execution_contracts IS
    'Issue #1901 append-only frozen execution contracts per live seat. First row per seat is the reference; '
    'source=backfill rows are not proof of selection-time state.';

COMMIT;
