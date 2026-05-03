-- V4.1.27 — issue #125
-- Persist nt_executions classification so reconciler and audit cannot drift.
--
-- Problem: pre/post-market audit SQL in PAI skill workflows derived the
-- classification on-the-fly with 6 buckets (pending, matched_order,
-- matched_position, mirror, orphan), while the reconciler classified into
-- 7 buckets (the same five plus pre_session_test, possibly_external,
-- partial_fill). Pre-session NT connectivity test fills (~34/session) and
-- partial-fill exit siblings were lumped into "orphan" by the audit query,
-- inflating the alarm signal and obscuring real Ralph fill-misses.
--
-- Fix: persist the reconciler's classification in a new TEXT column.
-- Audit queries read it directly; the two classifiers cannot diverge.
--
-- Backfill is best-effort:
--   - matched_order / matched_position derive from the FK columns
--   - mirror derives from sim_accounts membership
--   - pre_session_test derives from nt_time < 14:30 UTC (V4.1.24 logic)
--   - everything else past grace becomes 'orphan'
-- Historical partial_fill rows are indistinguishable from matched_position
-- without log replay; they keep the matched_position label. Historical
-- possibly_external rows fall into 'orphan'. Going forward the reconciler
-- writes the precise label.
--
-- Idempotent: ADD COLUMN IF NOT EXISTS, CREATE INDEX IF NOT EXISTS, and
-- the backfill UPDATE only touches rows where classification IS NULL.

BEGIN;

ALTER TABLE nt_executions
  ADD COLUMN IF NOT EXISTS classification TEXT;

CREATE INDEX IF NOT EXISTS idx_nt_executions_classification
  ON nt_executions (classification)
  WHERE classification IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_nt_executions_classification_received
  ON nt_executions (classification, received_at DESC)
  WHERE classification IS NOT NULL;

WITH classified AS (
  SELECT
    ne.id,
    CASE
      WHEN ne.matched_order_id IS NOT NULL THEN 'matched_order'
      WHEN ne.matched_position_id IS NOT NULL THEN 'matched_position'
      WHEN ne.reconciled_at IS NULL THEN NULL
      WHEN NOT EXISTS (
        SELECT 1 FROM sim_accounts sa
         WHERE LOWER(sa.name) = LOWER(ne.account)
            OR LOWER(sa.broker_account_name) = LOWER(ne.account)
      ) THEN 'mirror'
      WHEN (
        EXTRACT(HOUR   FROM ne.nt_time AT TIME ZONE 'UTC') * 60
      + EXTRACT(MINUTE FROM ne.nt_time AT TIME ZONE 'UTC')
      ) < 870  -- 14*60 + 30 — V4.1.24 pre-session cutoff (09:30 ET)
        THEN 'pre_session_test'
      ELSE 'orphan'
    END AS classification
    FROM nt_executions ne
)
UPDATE nt_executions ne
   SET classification = c.classification
  FROM classified c
 WHERE ne.id = c.id
   AND ne.classification IS NULL
   AND c.classification IS NOT NULL;

COMMIT;
