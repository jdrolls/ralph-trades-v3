-- v5.2.3 — issue #320
-- Persist entry_timing_mode on live_orders / nt_executions at fill creation time.
--
-- Problem: PR #313 / v4.1.44 added live_strategies.entry_timing_mode and the
-- A/B report (scripts/entry_timing_ab_report.py) GROUPed fills BY that
-- per-strategy column. live_strategies.entry_timing_mode is MUTABLE — an
-- operator flips a bench seat from 'signal_close' to 'next_bar_open' mid-window
-- and every historical fill the strategy executed before the flip is silently
-- re-attributed to the new mode in the next report run. silent-failure-hunter
-- on PR #313 flagged this exact pattern:
--   "Executed mode is not persisted on live_orders/nt_executions; the A/B
--    report joins to the mutable live_strategies.entry_timing_mode, so any
--    mid-window flip silently re-attributes historical fills to the wrong
--    bucket."
--
-- Required before ANY operator flip from 'signal_close' to 'next_bar_open'.
--
-- Fix: capture the mode at the moment the order is created (live_orders) and
-- at the moment the NT execution is reconciled to that order (nt_executions),
-- so the per-fill value is immutable and survives a mid-window strategy-level
-- flag flip.
--
-- Schema additions
-- ----------------
--   live_orders.entry_timing_mode      TEXT  (NULL allowed pre-deploy;
--                                              executor populates at INSERT;
--                                              backfill below sets all
--                                              existing rows to 'signal_close')
--   nt_executions.entry_timing_mode    TEXT  (NULL allowed; reconciler copies
--                                              from matched live_orders;
--                                              remains NULL for unmatched
--                                              executions — mirrors, exits,
--                                              partial siblings on positions —
--                                              which the A/B report ignores
--                                              via WHERE-clause filter on
--                                              the matched-fill cohort)
--
-- Anti-criteria honored:
--   - ALTER ... IF NOT EXISTS: idempotent. Re-running the migration on a DB
--     that already has the column is a no-op.
--   - NO CHECK constraint on the new columns. Unlike
--     live_strategies.entry_timing_mode (where the column drives executor
--     branching at run time), the live_orders / nt_executions columns are
--     observational — they record what mode the executor ran under. A NULL
--     here means "not recorded" (legacy row or unmatched execution), not
--     "unknown branch". The A/B report SQL filters NULL out of the cohorts
--     it groups by, so the absence of a CHECK does not weaken correctness.
--   - Backfill UPDATE uses WHERE entry_timing_mode IS NULL so re-runs do not
--     overwrite rows the executor or reconciler has since populated.
--   - No write to live_strategies. PR #313's per-strategy column is left
--     intact as the operator-facing knob; this migration only adds the
--     per-fill observability columns.

BEGIN;

-- ---------- live_orders ------------------------------------------------------

ALTER TABLE live_orders
  ADD COLUMN IF NOT EXISTS entry_timing_mode TEXT;

COMMENT ON COLUMN live_orders.entry_timing_mode IS
  'v5.2.3 / issue #320: per-fill snapshot of strategy.entry_timing_mode at order '
  'creation time. NULL on legacy rows pre-deploy (backfilled to signal_close). '
  'Immutable after INSERT — the A/B report groups by this column instead of '
  'live_strategies.entry_timing_mode to defeat mid-window-flip re-attribution.';

-- ---------- nt_executions ----------------------------------------------------

ALTER TABLE nt_executions
  ADD COLUMN IF NOT EXISTS entry_timing_mode TEXT;

COMMENT ON COLUMN nt_executions.entry_timing_mode IS
  'v5.2.3 / issue #320: copied from live_orders.entry_timing_mode by the '
  'NT-webhook reconciler when an execution is matched to an order '
  '(classification=matched_order or partial_fill on a matched-order parent). '
  'NULL for unmatched executions (mirror fills, position-only matches, '
  'pre-deploy legacy rows). The A/B report fill-side cohort filters on '
  'entry_timing_mode IS NOT NULL to ignore the NULL bucket.';

-- ---------- Backfill: live_orders -> signal_close ----------------------------
-- All rows before PR #313 ran under signal_close (the only mode that existed
-- prior to v4.1.44). Mark them so. Idempotent: WHERE clause ensures rows the
-- executor has populated post-deploy are not touched.

UPDATE live_orders
   SET entry_timing_mode = 'signal_close'
 WHERE entry_timing_mode IS NULL;

-- ---------- Backfill: nt_executions -> matched live_orders ------------------
-- For already-reconciled executions that have a matched_order_id, copy the
-- (just-backfilled) live_orders.entry_timing_mode value. Unmatched rows
-- (matched_order_id IS NULL) are left NULL by design — they are not in the
-- A/B-report fill cohort. Idempotent on the same WHERE-clause guarantee.

UPDATE nt_executions ne
   SET entry_timing_mode = lo.entry_timing_mode
  FROM live_orders lo
 WHERE ne.matched_order_id IS NOT NULL
   AND ne.matched_order_id = lo.id
   AND ne.entry_timing_mode IS NULL
   AND lo.entry_timing_mode IS NOT NULL;

COMMIT;
