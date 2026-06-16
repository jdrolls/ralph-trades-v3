-- migrate_2026-06-15_winners_session_fdr.sql
-- Issue #625 [FT-pipeline][P1][#598] — block-level Benjamini–Hochberg FDR gate on the
-- session-grid candidate block. EPIC #595/#598. Foundation columns this migration adds; the
-- scorer + the new `--bh-fdr` finalizer in the same PR populate/consume them. RE-RANK RESEARCH
-- ONLY — no picker/executor/cron reads these columns -> zero trading behavior change on apply.
--
-- Columns added to winners:
--   session_oos_pvalue       DOUBLE PRECISION — (#625) the selected window's one-sided OOS
--                                        p-value (H0: window OOS mean <= 0), already Šidák-by-K
--                                        adjusted for best-of-K selection. Recorded ONLY on a
--                                        'discovered' verdict; NULL otherwise. The --bh-fdr
--                                        finalizer reads this across the whole block, applies
--                                        Benjamini–Hochberg at q (default 0.05), and demotes the
--                                        discoveries that do NOT survive the block FDR. NULL =
--                                        not a discovered candidate (or scored before this col).
--   session_selected_window  VARCHAR — (#625) the PRE-FDR picked window for a discovered
--                                        candidate (e.g. 'RTH'). Preserved independently of
--                                        best_session so the --bh-fdr pass can demote
--                                        (best_session->GLOBEX) AND restore (->the window) across
--                                        re-runs WITHOUT losing the pick — i.e. BH is idempotent
--                                        and reversible. NULL on baseline/sentinel (no window).
--
-- Constraint changed:
--   winners_session_verdict_kind_chk — EXTENDED to allow the new value 'fdr_rejected' (a
--                                        discovered window the block FDR rejected: best_session
--                                        was set back to GLOBEX). The constraint DEFINITION
--                                        changes, so this is a DROP + re-ADD (not a name-only
--                                        guard, which would skip re-adding when the old 3-value
--                                        definition already exists). New full set:
--                                          'discovered'   — window won AND survived block FDR.
--                                          'baseline'     — grid evaluated; 24/5 GLOBEX stood.
--                                          'sentinel'     — #610 permanent <2-in-sample defer.
--                                          'fdr_rejected' — window won the per-winner gate but
--                                                           was rejected by the block BH-FDR
--                                                           (best_session reset to GLOBEX).
--
-- SAFETY (mirrors #596/#598/#612's additive-column doctrine, money-path):
--   * Additive: two new NULLABLE columns; the CHECK is only WIDENED (every previously-valid
--     value stays valid; existing rows are unaffected). NO existing column is mutated. Nothing
--     live reads these -> zero trading change on apply.
--   * Idempotent: ADD COLUMN IF NOT EXISTS + DROP CONSTRAINT IF EXISTS then ADD. Re-running
--     yields the same state (the re-added CHECK has the identical widened definition).
--   * Transactional + STRUCTURAL self-verify (no business-row writes, per migration doctrine):
--     RAISEs if a column is absent OR the CHECK does not contain 'fdr_rejected' after the ALTER.
--     The constraint-definition probe (pg_get_constraintdef LIKE '%fdr_rejected%') is the
--     failure mode column-existence probes miss (graduated FixIssue gotcha: probe pg_constraint,
--     not just information_schema.columns, when a write path introduces a new enum value).
--
-- APPLY (operator, on dora — safe any time: additive nullable + widened CHECK, no restart, no
-- behavior change. Do NOT apply autonomously; this is a foundation migration for a multi-day P1.
-- A SESSION_GRID_VERSION bump (2 -> 3) ships in the same PR, so the nightly scorer re-drains the
-- fleet to populate session_oos_pvalue; run `--bh-fdr` only AFTER that re-score completes):
--   cat scripts/migrate_2026-06-15_winners_session_fdr.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -v ON_ERROR_STOP=1"

BEGIN;

ALTER TABLE winners ADD COLUMN IF NOT EXISTS session_oos_pvalue       DOUBLE PRECISION;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS session_selected_window  VARCHAR;

-- Widen the verdict_kind CHECK to include 'fdr_rejected'. DROP + re-ADD (not a name-only guard):
-- the constraint DEFINITION changes, so a guard that only checks the name would leave the old
-- 3-value definition in place. NULL stays explicitly allowed (un-scored winners).
ALTER TABLE winners DROP CONSTRAINT IF EXISTS winners_session_verdict_kind_chk;
ALTER TABLE winners
  ADD CONSTRAINT winners_session_verdict_kind_chk
  CHECK (session_verdict_kind IS NULL OR session_verdict_kind IN
         ('discovered','baseline','sentinel','fdr_rejected'));

-- Structural self-verify: both columns present AND the CHECK now admits 'fdr_rejected'.
DO $$
DECLARE
  missing text;
  condef  text;
BEGIN
  SELECT string_agg(c, ', ') INTO missing
    FROM unnest(ARRAY['session_oos_pvalue','session_selected_window']) AS c
   WHERE NOT EXISTS (
     SELECT 1 FROM information_schema.columns
      WHERE table_name = 'winners' AND column_name = c
        AND table_schema = current_schema()
   );
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'winners session FDR columns missing after migration: %', missing;
  END IF;

  SELECT pg_get_constraintdef(oid) INTO condef
    FROM pg_constraint
   WHERE conname = 'winners_session_verdict_kind_chk'
     AND conrelid = 'winners'::regclass;
  IF condef IS NULL THEN
    RAISE EXCEPTION 'winners_session_verdict_kind_chk CHECK constraint missing after migration';
  END IF;
  IF condef NOT LIKE '%fdr_rejected%' THEN
    RAISE EXCEPTION 'winners_session_verdict_kind_chk does not admit fdr_rejected: %', condef;
  END IF;

  RAISE NOTICE 'winners session FDR columns + widened verdict_kind CHECK added -- self-verify OK';
END $$;

COMMIT;
