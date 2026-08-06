-- ════════════════════════════════════════════════════════════════════════════
-- migrate_2026-08-06_1474_edge_rescore_provenance.sql
-- Issue #1474 (child of #1469, L1 edge_validate v2) — explicit cohort re-score provenance.
--
-- WHY: the June-2026 `edge_validated` pool was minted before #494's conservative-TP fill
-- and #1471's clustered CI, then frozen by the terminal-verdict freeze. #1474 re-scores that
-- dated cohort under the current gate, but must preserve its ORIGINAL verdict so the two
-- measurements remain comparable rather than silently replacing the evidence.
--
-- NO BACKFILL: NULL `edge_rescore_batch` correctly means “never re-scored by a #1474 batch”.
-- There is no historical batch tag, instant, or prior snapshot to infer, and inventing one
-- would turn unknown provenance into false evidence.
--
-- SAFETY:
--   * Additive only: nine nullable columns + one partial index. No existing business value
--     changes, no column is dropped/retyped, and no backfill is attempted.
--   * Transactional: one BEGIN/COMMIT.
--   * Idempotent: ADD COLUMN IF NOT EXISTS and CREATE INDEX IF NOT EXISTS converge safely.
--   * Structural self-verify only: this migration never writes a winner verdict.
-- ════════════════════════════════════════════════════════════════════════════
\set ON_ERROR_STOP on

BEGIN;

ALTER TABLE winners
  ADD COLUMN IF NOT EXISTS edge_rescore_batch        text,
  ADD COLUMN IF NOT EXISTS edge_rescore_at           timestamptz,
  ADD COLUMN IF NOT EXISTS edge_prior_verdict        text,
  ADD COLUMN IF NOT EXISTS edge_prior_verdict_at     timestamptz,
  ADD COLUMN IF NOT EXISTS edge_prior_gate_version   text,
  ADD COLUMN IF NOT EXISTS edge_prior_fill_model     text,
  ADD COLUMN IF NOT EXISTS edge_prior_oos_n          integer,
  ADD COLUMN IF NOT EXISTS edge_prior_oos_expectancy double precision,
  ADD COLUMN IF NOT EXISTS edge_prior_oos_ci_low     double precision;

-- Resume scans only rows not stamped by this batch tag; keeping this partial index tiny avoids
-- taxing the normal winners table for a one-off, bounded cohort operation.
CREATE INDEX IF NOT EXISTS idx_winners_edge_rescore_batch
  ON winners (edge_rescore_batch)
  WHERE edge_rescore_batch IS NOT NULL;

COMMENT ON COLUMN winners.edge_rescore_batch IS
  '#1474: explicit batch tag of the current-gate re-score; NULL means never re-scored by a #1474 batch.';
COMMENT ON COLUMN winners.edge_rescore_at IS
  '#1474: UTC instant the row was re-scored under the current edge gate.';
COMMENT ON COLUMN winners.edge_prior_verdict IS
  '#1474: original pre-rescore edge_status, retained for current-vs-original cohort comparison.';
COMMENT ON COLUMN winners.edge_prior_verdict_at IS
  '#1474: original pre-rescore edge_scored_at, not edge_validated_at (which is NULL on rejection).';
COMMENT ON COLUMN winners.edge_prior_gate_version IS
  '#1474: original pre-rescore edge_gate_version.';
COMMENT ON COLUMN winners.edge_prior_fill_model IS
  '#1474: original pre-rescore edge_fill_model.';
COMMENT ON COLUMN winners.edge_prior_oos_n IS
  '#1474: original pre-rescore OOS trade count.';
COMMENT ON COLUMN winners.edge_prior_oos_expectancy IS
  '#1474: original pre-rescore OOS expectancy.';
COMMENT ON COLUMN winners.edge_prior_oos_ci_low IS
  '#1474: original pre-rescore OOS lower confidence bound.';

DO $$
DECLARE
  n_cols int;
  n_idx int;
BEGIN
  SELECT count(*) INTO n_cols
    FROM information_schema.columns
   WHERE table_schema = current_schema()
     AND table_name = 'winners'
     AND (column_name, data_type) IN (
       ('edge_rescore_batch', 'text'),
       ('edge_rescore_at', 'timestamp with time zone'),
       ('edge_prior_verdict', 'text'),
       ('edge_prior_verdict_at', 'timestamp with time zone'),
       ('edge_prior_gate_version', 'text'),
       ('edge_prior_fill_model', 'text'),
       ('edge_prior_oos_n', 'integer'),
       ('edge_prior_oos_expectancy', 'double precision'),
       ('edge_prior_oos_ci_low', 'double precision'));
  IF n_cols <> 9 THEN
    RAISE EXCEPTION 'winners #1474 re-score columns: expected 9 with declared types, found %', n_cols;
  END IF;

  SELECT count(*) INTO n_idx
    FROM pg_indexes
   WHERE schemaname = current_schema()
     AND tablename = 'winners'
     AND indexname = 'idx_winners_edge_rescore_batch'
     AND indexdef LIKE '%WHERE (edge_rescore_batch IS NOT NULL)%';
  IF n_idx <> 1 THEN
    RAISE EXCEPTION 'winners #1474 re-score partial index missing or not partial';
  END IF;

  RAISE NOTICE 'winners #1474 re-score provenance: 9 nullable columns + resume index installed; no rows backfilled.';
END;
$$;

COMMIT;
