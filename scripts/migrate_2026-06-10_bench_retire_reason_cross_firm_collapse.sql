-- migrate_2026-06-10_bench_retire_reason_cross_firm_collapse.sql
-- Issue #558 Phase 1 follow-through (PR #559): the new `reconcile` command retires
-- collapsed cross-firm clone rows with retire_reason='cross_firm_collapse', but the
-- live bench_retire_reason_chk CHECK predates that reason and rejects it. The first
-- prod apply (2026-06-10) failed LOUD and rolled back atomically — exactly the
-- designed behavior — leaving the ledgers untouched. This migration extends the
-- allowed set so the reconcile apply can land.
--
-- SAFETY:
--   * Additive: the new allowed set is a strict SUPERSET of the old one, so the
--     ADD CONSTRAINT validation over existing rows cannot fail.
--   * Transactional: DROP + ADD run inside one BEGIN/COMMIT — a failure at ADD
--     rolls back the DROP; the table is never left unconstrained.
--   * Idempotent: re-running yields the same end state.
--   * Structural self-verify only (no business-row writes, per migration doctrine):
--     RAISEs if the recreated constraint does not carry the new reason.
--
-- APPLY (operator, on dora):
--   cat scripts/migrate_2026-06-10_bench_retire_reason_cross_firm_collapse.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -v ON_ERROR_STOP=1"

BEGIN;

ALTER TABLE forward_test_bench DROP CONSTRAINT IF EXISTS bench_retire_reason_chk;
ALTER TABLE forward_test_bench ADD CONSTRAINT bench_retire_reason_chk
  CHECK (
    retire_reason IS NULL
    OR retire_reason::text = ANY (ARRAY[
      'decay',
      'timeout',
      'rule_violation',
      'quarantine',
      'upstream_demoted',
      'rotated_out',
      'cross_firm_collapse'
    ]::text[])
  );

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
      FROM pg_constraint
     WHERE conrelid = 'forward_test_bench'::regclass
       AND conname = 'bench_retire_reason_chk'
       AND pg_get_constraintdef(oid) LIKE '%cross_firm_collapse%'
  ) THEN
    RAISE EXCEPTION 'bench_retire_reason_chk missing cross_firm_collapse after migration';
  END IF;
  RAISE NOTICE 'bench_retire_reason_chk extended with cross_firm_collapse — self-verify OK';
END $$;

COMMIT;
