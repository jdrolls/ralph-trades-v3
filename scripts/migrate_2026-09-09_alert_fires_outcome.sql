-- Issue #1781: alert outcome classification for R1/R2 triage.
--
-- R1 (repeat_alert_killer) and R2 (critical_alert_promoter) currently select
-- on severity alone, so expected/successful/resolved events -- forward-test
-- suppression drops, lifecycle success notifications, benign close-lag
-- explainers -- get promoted into GitHub issues exactly like genuine
-- failures. This migration gives alert_fires an explicit outcome column so
-- triage can filter by classification instead of guessing from severity.
--
-- Append-only contract preserved (see migrate_v5-3_alert_fires.sql): this is
-- SCHEMA EVOLUTION ONLY -- a single ADD COLUMN, zero row rewrites. The
-- application still never UPDATEs or DELETEs alert_fires rows; writers set
-- outcome at INSERT time. Legacy rows keep outcome NULL and are classified
-- at READ time via the nt_rejection_events join implemented in
-- scripts/alert_outcome.py (90-minute nearest-match window around fired_at;
-- detected_at is a naive TIMESTAMP so the window absorbs session-timezone
-- skew).
--
-- Migration order: APPLY THIS SQL BEFORE deploying the R1/R2 outcome filter.
-- Both routines FAIL CLOSED: if the column is missing, their queries raise
-- and the wrapper pages. Degraded triage (a human paged about tooling) beats
-- the failure mode this issue fixes (expected events silently promoted as
-- unresolved failures, or genuine ones silently dropped).
--
-- Existing rows are all NULL, so a plain (validated) ADD CONSTRAINT is safe:
-- every row satisfies a constraint that only restricts non-NULL values.

ALTER TABLE public.alert_fires ADD COLUMN IF NOT EXISTS outcome TEXT;

ALTER TABLE public.alert_fires ADD CONSTRAINT alert_fires_outcome_check
  CHECK (outcome IS NULL OR outcome IN (
    'actionable',
    'lifecycle_start',
    'lifecycle_progress',
    'lifecycle_success',
    'lifecycle_resolved',
    'expected_suppression',
    'benign_close_lag'
  ));

COMMENT ON COLUMN public.alert_fires.outcome IS
  'Issue #1781: triage classification so R1/R2 never promote expected/successful/resolved events. '
  'actionable = genuine actionable failure/alarm; '
  'lifecycle_start/progress/success/resolved = start/progress/success/resolution notifications that must never count as unresolved failures; '
  'expected_suppression = forward-test suppression drop; '
  'benign_close_lag = db_pos!=0/nt_pos=0 explained by recent broker fill; '
  'NULL = legacy row, derived at read time (see scripts/alert_outcome.py), defaulting to actionable/unclassified.';
