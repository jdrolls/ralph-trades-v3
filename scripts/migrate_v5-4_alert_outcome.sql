-- V5.4 / issues #1802 + #1781: outcome classification for the alert_fires ledger.
--
-- #1781 prescribed the design this column implements: give each fire an
-- outcome that distinguishes actionable failure from start, progress, success,
-- resolution, expected suppression, and benign close lag, so R1 (the
-- repeat-alert killer) and R2 (the critical-alert promoter) select actionable
-- unresolved outcomes rather than severity alone.
--
-- The immediate driver was #1802 (and siblings #1803/#1804/#1806): the
-- executor deliberately drops Telegram pages for forward-test seats
-- (SimRalph-*, V4.1.40 #239) and benign DB-close-lag cases (#783), but the
-- dropped forensic rows still carried severity=CRITICAL, so R1/R2 counted
-- expected events as chronic pages and filed per-strategy P1 issues.
--
-- Semantics:
--   NULL                     unclassified — legacy rows and producers that do
--                            not classify. Consumers MUST treat NULL as
--                            actionable (fail-open): a genuinely silent
--                            failure must never vanish because a producer
--                            forgot to classify it (#1781 explicitly forbids
--                            blanket-ignoring drops).
--   expected_suppressed      the alert path deliberately dropped the page
--                            because the seat is expected to mismatch
--                            (forward-test rows, V4.1.40 #239).
--   benign_close_lag         issue #783's suppress_telegram path — broker
--                            flat, DB still open, explained by a recent exit
--                            fill.
--
-- severity is deliberately left untouched on classified rows (#1781: select
-- on outcome, not severity), and the column has no CHECK constraint so
-- future literals remain additive at deploy, matching the table's other
-- open-vocabulary columns.
--
-- Migration order: APPLY THIS SQL BEFORE deploying the executor change. The
-- writer treats the column as best-effort metadata (a missing column fails
-- the INSERT, which the audit writer logs and swallows), but the R1/R2
-- filters reference it, so production triage fidelity depends on it.

ALTER TABLE alert_fires ADD COLUMN IF NOT EXISTS outcome TEXT;

COMMENT ON COLUMN alert_fires.outcome IS
  'V5.4 / issues #1802 + #1781: outcome classification distinguishing actionable failure from expected_suppressed and benign_close_lag. NULL means unclassified (legacy rows or unclassified producers) and MUST be treated as actionable by consumers. Values remain open for future literals.';
