-- Issue #1653 follow-up: link every new live_orders attempt to the exact
-- candidate-decision receipt that caused it. NULL is intentional legacy or
-- evidence-build-failure provenance and must never prevent broker execution.
--
-- This migration is intentionally psql/autocommit-only: concurrent index DDL
-- cannot run inside an outer transaction. Stop on the first failed statement.
\set ON_ERROR_STOP on
SET lock_timeout = '3s';

ALTER TABLE live_orders
    ADD COLUMN IF NOT EXISTS decision_fingerprint CHAR(64);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'live_orders_decision_fingerprint_hex'
          AND conrelid = 'live_orders'::regclass
    ) THEN
        ALTER TABLE live_orders
            ADD CONSTRAINT live_orders_decision_fingerprint_hex
            CHECK (
                decision_fingerprint IS NULL
                OR decision_fingerprint ~ '^[0-9a-f]{64}$'
            ) NOT VALID;
    END IF;
END
$$;

-- Validation is separate from constraint installation so reruns can resume
-- safely after any partial application.
ALTER TABLE live_orders
    VALIDATE CONSTRAINT live_orders_decision_fingerprint_hex;

COMMENT ON COLUMN live_orders.decision_fingerprint IS
    'Issue #1653 exact candidate receipt link. NULL means legacy/no-evidence; never blocks order dispatch.';

-- A failed concurrent build leaves an invalid same-named index. IF NOT EXISTS
-- would silently skip it forever, so drop only invalid remnants before retrying.
SELECT format('DROP INDEX CONCURRENTLY %I.%I', index_ns.nspname, index_rel.relname)
FROM pg_class AS index_rel
JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
JOIN pg_index AS index_state ON index_state.indexrelid = index_rel.oid
WHERE index_rel.relname = 'idx_live_orders_strategy_decision_fingerprint'
  AND index_state.indrelid = 'live_orders'::regclass
  AND NOT index_state.indisvalid
\gexec

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_live_orders_strategy_decision_fingerprint
    ON live_orders (live_strategy_id, decision_fingerprint)
    WHERE decision_fingerprint IS NOT NULL;

SELECT format('DROP INDEX CONCURRENTLY %I.%I', index_ns.nspname, index_rel.relname)
FROM pg_class AS index_rel
JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
JOIN pg_index AS index_state ON index_state.indexrelid = index_rel.oid
WHERE index_rel.relname = 'idx_live_signal_decisions_captured_at'
  AND index_state.indrelid = 'live_signal_decisions'::regclass
  AND NOT index_state.indisvalid
\gexec

-- The off-thread writer purges at most one bounded batch of receipts older
-- than 90 days per insert. Match its age-order scan exactly.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_live_signal_decisions_captured_at
    ON live_signal_decisions (captured_at, id);

-- Fail loud if either build is absent, invalid, not ready, or attached to the
-- wrong table. This also verifies successful recovery after interrupted builds.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS index_rel
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        JOIN pg_index AS index_state ON index_state.indexrelid = index_rel.oid
        WHERE index_rel.relname = 'idx_live_orders_strategy_decision_fingerprint'
          AND index_state.indrelid = 'live_orders'::regclass
          AND index_state.indisvalid
          AND index_state.indisready
    ) THEN
        RAISE EXCEPTION
            'idx_live_orders_strategy_decision_fingerprint is absent, invalid, or not ready';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS index_rel
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        JOIN pg_index AS index_state ON index_state.indexrelid = index_rel.oid
        WHERE index_rel.relname = 'idx_live_signal_decisions_captured_at'
          AND index_state.indrelid = 'live_signal_decisions'::regclass
          AND index_state.indisvalid
          AND index_state.indisready
    ) THEN
        RAISE EXCEPTION
            'idx_live_signal_decisions_captured_at is absent, invalid, or not ready';
    END IF;
END
$$;

RESET lock_timeout;
