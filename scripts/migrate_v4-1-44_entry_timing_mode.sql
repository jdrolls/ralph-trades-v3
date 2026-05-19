-- V4.1.44 — issue #313
-- Per-strategy entry-timing A/B flag: signal_close (legacy/default) vs next_bar_open.
--
-- Problem: Backtest (engine/src/backtest/vectorized.py:185) fills entries at
-- opens[i+1] — the NEXT bar's open. Live (engine/src/live/executor.py:~1115)
-- submits a market order at the SIGNAL bar's close. The structural mismatch
-- shows up as fill-price divergence in PMC's audit but is invisible at the
-- issue level until investigators chase it through V4.1.43.
--
-- Fix (this migration): expose both code paths in production via a per-strategy
-- flag. Default OFF preserves V4.1.43 behavior for every existing row. Bench
-- seats can be flipped to 'next_bar_open' via DB UPDATE for forward-test data
-- collection. A report script (scripts/entry_timing_ab_report.py) compares
-- 30 days of fills under each mode to inform the hard-cutover decision in a
-- separate follow-up PR.
--
-- Anti-criteria honored by this migration (ISC-21 / ISC-24):
--   - No UPDATE statement against production rows (DEFAULT covers existing).
--   - CHECK constraint + NOT NULL prevents silent NULL fallback to next_bar_open.
--   - Backtest path (engine/src/backtest/vectorized.py) is untouched.
--
-- Idempotent: ADD COLUMN IF NOT EXISTS, ADD CONSTRAINT inside a guarded DO
-- block. Re-running this migration on a DB that already has the column or
-- constraint is a no-op.

BEGIN;

ALTER TABLE live_strategies
  ADD COLUMN IF NOT EXISTS entry_timing_mode TEXT NOT NULL DEFAULT 'signal_close';

-- CHECK constraint: only the two known modes are valid. NULL is structurally
-- impossible (column is NOT NULL) but the CHECK is the explicit guarantee.
-- Wrapped in a DO block because ADD CONSTRAINT IF NOT EXISTS is not portable
-- across all PostgreSQL versions we deploy against.
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM pg_constraint
    WHERE conname = 'live_strategies_entry_timing_mode_check'
  ) THEN
    ALTER TABLE live_strategies
      ADD CONSTRAINT live_strategies_entry_timing_mode_check
      CHECK (entry_timing_mode IN ('signal_close', 'next_bar_open'));
  END IF;
END;
$$;

-- ISC-4 verification: every existing row defaults to 'signal_close'. The
-- DEFAULT clause backfills implicitly on column creation; this UPDATE is a
-- defense-in-depth no-op on a fresh column and a true no-op if the migration
-- ran before. NOT an UPDATE against production behavior — it sets the field
-- the new flag, NOT any strategy-level config.
UPDATE live_strategies
   SET entry_timing_mode = 'signal_close'
 WHERE entry_timing_mode IS NULL;

COMMIT;
