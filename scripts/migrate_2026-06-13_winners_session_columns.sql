-- migrate_2026-06-13_winners_session_columns.sql
-- Issue #598 [FT-pipeline][P1]: session as a discovered, OOS-validated per-strategy
-- parameter. This is the FOUNDATION migration only — it adds the columns the P1
-- scorer will populate. It does NOT score anything and changes no trading behavior.
--
-- Columns (adversarial-review #17/#18):
--   best_session          VARCHAR  — the grid window the winner scores best on, CHECK-
--                                    constrained to the exact epic grid names so a typo
--                                    can never silently fall through to RTH. NULL = not
--                                    yet scored (distinct from 'RTH' = RTH explicitly won).
--   session_scored_at     TIMESTAMP— when this winner was last session-grid-scored.
--                                    NULL = never scored (the picker treats NULL as
--                                    ineligible-for-session-rank, NOT as "RTH chosen").
--   sessions_tried        INTEGER  — K, the number of grid windows evaluated, for the
--                                    selection-aware multiple-comparisons correction.
--   session_grid_version  INTEGER  — vintage marker; the picker ranks within-vintage or
--                                    treats un-re-scored winners as ineligible.
--
-- SAFETY (mirrors #596's additive-column doctrine, money-path):
--   * Additive: four new NULLABLE columns + one CHECK constraint that ALLOWS NULL.
--     Existing rows get NULL. NO existing column is mutated. NO cron/picker/auto_bump/
--     promotion/eviction path reads these yet (this PR wires nothing) -> zero trading
--     change on apply.
--   * Idempotent: ADD COLUMN IF NOT EXISTS + a pg_constraint-guarded constraint add.
--     Re-running yields the same state.
--   * Transactional + STRUCTURAL self-verify (no business-row writes, per migration
--     doctrine): RAISEs if any column or the CHECK constraint is absent after the ALTER.
--     The CHECK is part of the verify because a NEW enum-shaped column's closed set is
--     the failure mode that column-existence probes miss.
--
-- APPLY (operator, on dora -- safe any time: additive nullable, no restart, no behavior
-- change. Do NOT apply autonomously; this is a foundation migration for a multi-day P1):
--   cat scripts/migrate_2026-06-13_winners_session_columns.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -v ON_ERROR_STOP=1"

BEGIN;

ALTER TABLE winners ADD COLUMN IF NOT EXISTS best_session         VARCHAR;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS session_scored_at    TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS sessions_tried       INTEGER;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS session_grid_version INTEGER;

-- CHECK constraint (idempotent via pg_constraint guard — Postgres has no
-- ADD CONSTRAINT IF NOT EXISTS). NULL is explicitly allowed (un-scored winners).
-- Guard is name-only (not definition-aware): safe here because the column is brand
-- new in this same migration, so no prior constraint of this name with a different
-- definition can exist (Forge LOW-2).
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conname = 'winners_best_session_chk'
       AND conrelid = 'winners'::regclass
  ) THEN
    ALTER TABLE winners
      ADD CONSTRAINT winners_best_session_chk
      CHECK (best_session IS NULL OR best_session IN
             ('RTH','NY_EXT','LONDON','OVERLAP','ASIA','GLOBEX'));
  END IF;
END $$;

-- Structural self-verify: columns present AND the CHECK constraint installed.
DO $$
DECLARE
  missing text;
BEGIN
  SELECT string_agg(c, ', ') INTO missing
    FROM unnest(ARRAY[
      'best_session','session_scored_at','sessions_tried','session_grid_version'
    ]) AS c
   WHERE NOT EXISTS (
     SELECT 1 FROM information_schema.columns
      WHERE table_name = 'winners' AND column_name = c
        AND table_schema = current_schema()   -- scope to this schema (Forge LOW-1)
   );
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'winners session columns missing after migration: %', missing;
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conname = 'winners_best_session_chk' AND conrelid = 'winners'::regclass
  ) THEN
    RAISE EXCEPTION 'winners_best_session_chk CHECK constraint missing after migration';
  END IF;

  RAISE NOTICE 'winners session columns + best_session CHECK added -- self-verify OK';
END $$;

COMMIT;
