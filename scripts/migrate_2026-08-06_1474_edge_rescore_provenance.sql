-- migrate_2026-08-06_1474_edge_rescore_provenance.sql
-- Issue #1474 (child of #1469, L1 edge_validate v2) — one-off re-score of a
-- date-bounded pool of `edge_validated` winners under the current fill model + CI.
--
-- WHY: the June-2026 validated cohort (4,732 winners) was minted before/around the
-- #494 conservative-TP fill became the edge_validate default, and those rows are
-- frozen by the wrapper's terminal-verdict freeze. A flag-gated batch re-score
-- (scripts/edge_validate.py --rescore-validated-from ... --rescore-validated-to ...)
-- writes new verdicts under the CURRENT gate. This column preserves the ORIGINAL
-- verdict + provenance that the re-score overwrites, so the two verdicts remain
-- comparable after the write.
--
-- Migration order: depends on #1470 (winners edge_* provenance columns). It is
-- standalone otherwise; edge_validate.py only writes this column in rescore mode.
--
-- SAFETY:
--   * Additive only: one nullable jsonb column + partial index. No existing data
--     is modified.
--   * Transactional: one BEGIN/COMMIT.
--   * Idempotent: ADD COLUMN IF NOT EXISTS; re-runs are a no-op.
--   * Structural self-verify DO block; no business-row status writes.
\set ON_ERROR_STOP on

BEGIN;

ALTER TABLE winners
  ADD COLUMN IF NOT EXISTS edge_rescore_original_verdict jsonb;

-- Re-score queries filter by `edge_status='edge_validated'` + `edge_scored_at`,
-- and also need to skip winners already stamped by the current rescore generation.
-- A partial index keeps the scan small once most rows carry a non-NULL snapshot.
CREATE INDEX IF NOT EXISTS winners_edge_rescore_original_verdict_idx
  ON winners USING GIN (edge_rescore_original_verdict)
  WHERE edge_rescore_original_verdict IS NOT NULL;

COMMENT ON COLUMN winners.edge_rescore_original_verdict IS
  'Issue #1474: snapshot of the original verdict + provenance before a flag-gated '
  '--rescore-validated batch overwrites it. Stored as JSONB so the original '
  'edge_status, oos_expectancy, oos_ci_low, oos_trade_count, edge_scored_at, '
  'edge_gate_version, edge_fill_model, edge_oos_start/end, and edge_validated_at '
  'all survive the re-score for later comparison.';

DO $$
DECLARE
  n_cols int;
BEGIN
  -- Structural: the column exists with the declared type.
  SELECT count(*) INTO n_cols
    FROM information_schema.columns
   WHERE table_schema = current_schema()
     AND table_name = 'winners'
     AND column_name = 'edge_rescore_original_verdict'
     AND data_type = 'jsonb';
  IF n_cols <> 1 THEN
    RAISE EXCEPTION 'winners edge_rescore_original_verdict: expected jsonb column, found %', n_cols;
  END IF;
END;
$$;

COMMIT;
