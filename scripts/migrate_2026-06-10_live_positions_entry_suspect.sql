-- migrate_2026-06-10_live_positions_entry_suspect.sql
-- Issue #564: stale NT sim-master fills (~45pt, GC 15:01 @4169.6 vs broker 4124)
-- booked a phantom +$9k master P&L. The `source=broker` branch of
-- _resolve_entry_fill_price trusted the stale sim-master nt_executions fill and
-- skipped all staleness gating; the robust detector lives at _close_position
-- (round-trip realized move >> the strategy's own bracket distance is physically
-- impossible under correct fills). This column lets the executor MARK such a
-- round-trip suspect so the daily P&L summary / post-market audit can flag the
-- phantom P&L instead of reporting it as legitimate profit.
--
-- SAFETY:
--   * Additive: a new nullable BOOLEAN column. Existing rows get NULL (= "not
--     evaluated / not suspect"); no existing read path references it, so no
--     behavior changes until the executor writes it.
--   * Idempotent: ADD COLUMN IF NOT EXISTS — re-running yields the same state.
--   * Transactional + structural self-verify (no business-row writes, per
--     migration doctrine): RAISEs if the column is absent after the ALTER.
--
-- APPLY (operator, on dora):
--   cat scripts/migrate_2026-06-10_live_positions_entry_suspect.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -v ON_ERROR_STOP=1"

BEGIN;

ALTER TABLE live_positions ADD COLUMN IF NOT EXISTS entry_suspect BOOLEAN;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
      FROM information_schema.columns
     WHERE table_name = 'live_positions'
       AND column_name = 'entry_suspect'
  ) THEN
    RAISE EXCEPTION 'live_positions.entry_suspect missing after migration';
  END IF;
  RAISE NOTICE 'live_positions.entry_suspect added — self-verify OK';
END $$;

COMMIT;
