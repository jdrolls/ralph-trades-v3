-- Add verification_pin to protect deliberately clustered forward-test cohorts.
--
-- The archetype-pooling verifier needs multiple bench seats to share an
-- archetype, but the daily diversified picker and auto-bump paths are designed
-- to spread seats out. This additive flag marks operator-enrolled verification
-- cohorts as inert to those daily maintenance paths while preserving default
-- behavior for every existing row.
--
-- Idempotent (ADD COLUMN IF NOT EXISTS), self-verifying (RAISE aborts the
-- transaction on a bad column shape), and metadata-only (does NOT alter any
-- existing row beyond the default value of the new columns). Apply on dora:
--   cat scripts/migrate_2026-06-09_verification_pin.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -"

BEGIN;

ALTER TABLE forward_test_bench
    ADD COLUMN IF NOT EXISTS verification_pin BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE live_strategies
    ADD COLUMN IF NOT EXISTS verification_pin BOOLEAN NOT NULL DEFAULT false;

-- Verify: both columns exist as boolean NOT NULL DEFAULT false. Abort otherwise.
DO $$
DECLARE
    bad_columns INT;
BEGIN
    SELECT COUNT(*) INTO bad_columns
    FROM (
        VALUES
            ('forward_test_bench'::text),
            ('live_strategies'::text)
    ) AS expected(table_name)
    WHERE NOT EXISTS (
        SELECT 1
        FROM information_schema.columns c
        WHERE c.table_schema = 'public'
          AND c.table_name = expected.table_name
          AND c.column_name = 'verification_pin'
          AND c.data_type = 'boolean'
          AND c.is_nullable = 'NO'
          AND c.column_default ILIKE '%false%'
    );

    IF bad_columns > 0 THEN
        RAISE EXCEPTION 'verification_pin migration failed: % table(s) missing boolean NOT NULL DEFAULT false verification_pin', bad_columns;
    END IF;
END $$;

COMMIT;
