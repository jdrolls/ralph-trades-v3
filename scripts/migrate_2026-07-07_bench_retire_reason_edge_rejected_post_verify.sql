-- migrate_2026-07-07_bench_retire_reason_edge_rejected_post_verify.sql
-- Issue #870: refresh_bench can now retire execution-verified bench seats whose
-- winner later decays to edge_rejected. Extend the forward_test_bench
-- bench_retire_reason_chk CHECK before that retire_reason is written.
--
-- SAFETY:
--   * Additive: the recreated allowed set is a strict superset of the current set.
--   * Transactional: DROP + ADD run in one BEGIN/COMMIT.
--   * Idempotent: re-running yields the same constraint definition.
--   * Structural self-verify only: no business-row writes.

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
      'cross_firm_collapse',
      'edge_rejected_post_verify'
    ]::text[])
  );

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
      FROM pg_constraint
     WHERE conrelid = 'forward_test_bench'::regclass
       AND conname = 'bench_retire_reason_chk'
       AND pg_get_constraintdef(oid) LIKE '%edge_rejected_post_verify%'
  ) THEN
    RAISE EXCEPTION 'bench_retire_reason_chk missing edge_rejected_post_verify after migration';
  END IF;
  RAISE NOTICE 'bench_retire_reason_chk extended with edge_rejected_post_verify - self-verify OK';
END $$;

COMMIT;
