-- #1121: Separate coverage verification from diversified per-firm bench quotas.
--
-- `firm` remains an FK-backed attribution label for every bench row. This scope is
-- deliberately only on forward_test_bench: coverage rows stay in the ordinary
-- lifecycle (retire/rotate/disable) instead of inheriting verification_pin immunity.

BEGIN;

ALTER TABLE forward_test_bench
  ADD COLUMN IF NOT EXISTS enrollment_scope TEXT NOT NULL DEFAULT 'diversified';

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
      FROM pg_constraint
     WHERE conrelid = 'forward_test_bench'::regclass
       AND conname = 'forward_test_bench_enrollment_scope_chk'
  ) THEN
    ALTER TABLE forward_test_bench
      ADD CONSTRAINT forward_test_bench_enrollment_scope_chk
      CHECK (enrollment_scope IN ('diversified', 'coverage'));
  END IF;
END $$;

DO $$
DECLARE
  bad_columns integer;
  bad_constraints integer;
BEGIN
  SELECT COUNT(*) INTO bad_columns
    FROM information_schema.columns
   WHERE table_schema = 'public'
     AND table_name = 'forward_test_bench'
     AND column_name = 'enrollment_scope'
     AND (data_type <> 'text' OR is_nullable <> 'NO' OR COALESCE(column_default, '') NOT ILIKE '%diversified%');
  IF bad_columns <> 0 THEN
    RAISE EXCEPTION 'enrollment_scope migration failed: expected TEXT NOT NULL DEFAULT diversified';
  END IF;

  SELECT COUNT(*) INTO bad_constraints
    FROM pg_constraint
   WHERE conrelid = 'forward_test_bench'::regclass
     AND conname = 'forward_test_bench_enrollment_scope_chk'
     AND pg_get_constraintdef(oid) ILIKE '%coverage%'
     AND pg_get_constraintdef(oid) ILIKE '%diversified%';
  IF bad_constraints <> 1 THEN
    RAISE EXCEPTION 'enrollment_scope migration failed: coverage/diversified CHECK missing';
  END IF;
END $$;

COMMIT;
