BEGIN;

-- Issue #1653 follow-up: link every new live_orders attempt to the exact
-- candidate-decision receipt that caused it. NULL is intentional legacy or
-- evidence-build-failure provenance and must never prevent broker execution.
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
            );
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS idx_live_orders_strategy_decision_fingerprint
    ON live_orders (live_strategy_id, decision_fingerprint)
    WHERE decision_fingerprint IS NOT NULL;

-- The off-thread writer purges at most one bounded batch of receipts older
-- than 90 days per insert. This index keeps that age scan bounded and ordered.
CREATE INDEX IF NOT EXISTS idx_live_signal_decisions_captured_at
    ON live_signal_decisions (captured_at, id);

COMMENT ON COLUMN live_orders.decision_fingerprint IS
    'Issue #1653 exact candidate receipt link. NULL means legacy/no-evidence; never blocks order dispatch.';

COMMIT;
