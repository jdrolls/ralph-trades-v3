-- v5.2.0e — add instruments.next_roll_date column
--
-- Source: HANDOFF-2026-05-15C-RECONCILIATION.md R3 step 1 (assertNoContractRoll).
-- Issue: #259
-- Follow-up: FU-2026-05-25-INSTRUMENT-ROLL-CALENDAR (population is a separate engine concern)
--
-- WHY: refresh_bench.assertNoContractRoll checks whether a futures contract rolls within 14 days
-- before enrolling a winner; if it does, enrollment is blocked (operator override via
-- --allow-roll-test). Population of the roll calendar is a separate engine concern (a
-- weekly job that reads CME futures calendars and updates per-instrument) — out of scope
-- for this overnight session. Until populated, NULL → allowRollTest decides (default behavior
-- unchanged, i.e., no roll blocking).

BEGIN;

ALTER TABLE instruments
    ADD COLUMN IF NOT EXISTS next_roll_date DATE NULL;

CREATE INDEX IF NOT EXISTS idx_instruments_next_roll_date ON instruments(next_roll_date)
    WHERE next_roll_date IS NOT NULL;

COMMIT;
