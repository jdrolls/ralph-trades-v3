-- migrate_2026-06-15_winners_session_backoff_kind.sql
-- Issue #612 [FT-pipeline][P1][#598] — two residuals from PR #611 (#610 defer-exit sentinel),
-- both EPIC #595/#598. Foundation columns this migration adds; the scorer change in the same
-- PR populates them. RE-RANK RESEARCH ONLY — no picker/executor/cron reads these yet -> zero
-- trading behavior change on apply.
--
-- Columns added to winners:
--   session_defer_count       INTEGER  — (#612 part 1) consecutive benign baseline-OOS<min
--                                        defers (decide_session_verdict :246). A genuinely
--                                        low-frequency winner whose total OOS never reaches
--                                        min_baseline_oos_trades defers there FOREVER, re-entering
--                                        the oldest-first cohort head every night and re-burning a
--                                        full backtest (head-of-line starvation the #610 sentinel
--                                        could NOT touch — that defer is transient/OOS-growth). The
--                                        cohort query backs such a winner off via an exponential
--                                        cooldown keyed on this count. NULL/absent = never deferred
--                                        (treated as 0). RESET to 0 when the winner finally scores.
--   session_last_attempt_at   TIMESTAMP— when the winner last had a benign defer recorded; the
--                                        cooldown window is measured from here.
--   session_verdict_kind      VARCHAR  — (#612 part 2) distinguishes the #610 sentinel-GLOBEX
--                                        ("could not evaluate, defaulted to GLOBEX") from a real
--                                        verdict, which best_session/sessions_tried alone CANNOT
--                                        (the sentinel writes best_session=GLOBEX, sessions_tried=0
--                                        — byte-identical to a legitimate K=0 GLOBEX-fallback).
--                                        CHECK-constrained set:
--                                          'discovered' — a non-GLOBEX window won (real discovery).
--                                          'baseline'   — the grid was fully evaluated and the 24/5
--                                                         GLOBEX baseline stood (a REAL verdict).
--                                          'sentinel'   — #610 permanent <2-in-sample defer wrote
--                                                         GLOBEX WITHOUT evaluating the grid.
--                                        The vintage-gated picker (sub-task 4b) must read this to
--                                        tell "evaluated" (discovered|baseline -> best_session is a
--                                        real verdict) from "not evaluated" (sentinel -> fallback).
--                                        NULL = not scored (or scored before this column existed).
--
-- SAFETY (mirrors #596/#598's additive-column doctrine, money-path):
--   * Additive: three new NULLABLE columns + one CHECK constraint that ALLOWS NULL. Existing rows
--     get NULL. NO existing column is mutated. No cron/picker/auto_bump/promotion/eviction reads
--     these (this PR wires the SCORER only) -> zero trading change on apply.
--   * Idempotent: ADD COLUMN IF NOT EXISTS + a pg_constraint-guarded CHECK add. Re-running yields
--     the same state.
--   * Transactional + STRUCTURAL self-verify (no business-row writes, per migration doctrine):
--     RAISEs if any column or the CHECK constraint is absent after the ALTER. The CHECK is part of
--     the verify because a NEW enum-shaped column's closed set is the failure mode that
--     column-existence probes miss (graduated FixIssue gotcha: probe pg_constraint, not just
--     information_schema.columns, when a write path introduces a new enum value).
--
-- APPLY (operator, on dora — safe any time: additive nullable, no restart, no behavior change.
-- Do NOT apply autonomously; this is a foundation migration for a multi-day P1):
--   cat scripts/migrate_2026-06-15_winners_session_backoff_kind.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -v ON_ERROR_STOP=1"

BEGIN;

ALTER TABLE winners ADD COLUMN IF NOT EXISTS session_defer_count     INTEGER;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS session_last_attempt_at  TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS session_verdict_kind     VARCHAR;

-- CHECK constraint (idempotent via pg_constraint guard — Postgres has no ADD CONSTRAINT IF NOT
-- EXISTS). NULL is explicitly allowed (un-scored winners). Guard is name-only (not
-- definition-aware): safe here because the column is brand new in this same migration, so no
-- prior constraint of this name with a different definition can exist (Forge LOW-2, #598).
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conname = 'winners_session_verdict_kind_chk'
       AND conrelid = 'winners'::regclass
  ) THEN
    ALTER TABLE winners
      ADD CONSTRAINT winners_session_verdict_kind_chk
      CHECK (session_verdict_kind IS NULL OR session_verdict_kind IN
             ('discovered','baseline','sentinel'));
  END IF;
END $$;

-- Structural self-verify: columns present AND the CHECK constraint installed.
DO $$
DECLARE
  missing text;
BEGIN
  SELECT string_agg(c, ', ') INTO missing
    FROM unnest(ARRAY[
      'session_defer_count','session_last_attempt_at','session_verdict_kind'
    ]) AS c
   WHERE NOT EXISTS (
     SELECT 1 FROM information_schema.columns
      WHERE table_name = 'winners' AND column_name = c
        AND table_schema = current_schema()   -- scope to this schema (Forge LOW-1, #598)
   );
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'winners session backoff/kind columns missing after migration: %', missing;
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conname = 'winners_session_verdict_kind_chk' AND conrelid = 'winners'::regclass
  ) THEN
    RAISE EXCEPTION 'winners_session_verdict_kind_chk CHECK constraint missing after migration';
  END IF;

  RAISE NOTICE 'winners session backoff/kind columns + verdict_kind CHECK added -- self-verify OK';
END $$;

COMMIT;
