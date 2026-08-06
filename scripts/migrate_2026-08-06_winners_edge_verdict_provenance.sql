-- migrate_2026-08-06_winners_edge_verdict_provenance.sql
-- Issue #1470 (child of #1469, L1 edge_validate v2) — verdict provenance on `winners`.
--
-- WHY: today the only L1 timestamp is `winners.edge_validated_at`, written ONLY on a pass
-- (scripts/edge_validate.py::_persist). Rejections are therefore UNDATABLE — 15,447 rejected
-- rows carry zero timestamps against 4,778 dated validations (probed live 2026-08-06) — so the
-- #1469 confound (calendar regime vs. #494 fill-model skew) cannot be separated at all. These
-- five columns make every DECIDED verdict self-describing: when it was scored, by which gate,
-- under which fill model, over which OOS window.
--
-- Migration order: standalone. No dependency on another migration; nothing else reads these
-- columns yet (scripts/edge_validate.py starts writing them in the same PR).
--
-- SAFETY:
--   * Additive only: five nullable columns + one partial index. No column is dropped, retyped,
--     or made NOT NULL; no existing column's value is changed.
--   * Transactional: one BEGIN/COMMIT.
--   * Idempotent: ADD COLUMN IF NOT EXISTS + every backfill guarded on `IS NULL`, so a re-run
--     is a no-op AND can never clobber a value edge_validate.py has since measured.
--   * Structural + backfill self-verify DO block; no business-row status writes.
\set ON_ERROR_STOP on

BEGIN;

ALTER TABLE winners
  ADD COLUMN IF NOT EXISTS edge_scored_at    timestamptz,
  ADD COLUMN IF NOT EXISTS edge_gate_version text,
  ADD COLUMN IF NOT EXISTS edge_fill_model   text,
  ADD COLUMN IF NOT EXISTS edge_oos_start    date,
  ADD COLUMN IF NOT EXISTS edge_oos_end      date;

-- ── Backfill 1 of 2: MEASURED ────────────────────────────────────────────────────────────
-- `edge_validated_at` is a real observed instant, so copying it into `edge_scored_at` is a
-- measurement, not an inference — it gets NO '?' suffix (it is a timestamp, not a tag).
-- `AT TIME ZONE 'UTC'` is explicit on purpose: `edge_validated_at` is `timestamp WITHOUT time
-- zone` written by `datetime.now()` on boxes whose clock is UTC (ralph-live and
-- ralph-discovery both probed UTC on 2026-08-06), so a bare cast would be correct only while
-- the SESSION TimeZone happens to stay `Etc/UTC`. Naming UTC pins the interpretation.
-- Rejections stay NULL here — there is nothing to copy. That is the gap #1470 closes going
-- forward, not one it can invent retroactively.
UPDATE winners
   SET edge_scored_at = edge_validated_at AT TIME ZONE 'UTC'
 WHERE edge_validated_at IS NOT NULL
   AND edge_scored_at IS NULL;

-- ── Backfill 2 of 2: INFERRED (trailing '?' = inferred, never measured) ───────────────────
-- Cutover instant = commit cc87618 "fix(backtest): adverse take-profit slippage behind a flag
-- (#494, S8)", authored 2026-06-09 12:46:24 -0600 = 2026-06-09 18:46:24 UTC, which is the
-- commit where edge_validate began opting into the conservative-TP fill BY DEFAULT.
--
-- READ THIS BEFORE USING `edge_fill_model` ON A BACKFILLED ROW. Probed live 2026-08-06: the
-- EARLIEST `edge_validated_at` in the table is 2026-06-10, i.e. every one of the 4,778 dated
-- validations postdates the cutover. The date rule therefore paints 100% of backfilled rows
-- 'pessimistic+conservative_tp?' and 0% 'pessimistic+optimistic_tp?' — it has NO discriminating
-- power on today's data, and it does NOT corroborate the #1469 hypothesis that June's 4,732
-- validations were minted under the softer model. It cannot refute it either: the lag between
-- the 2026-06-09 merge and the code actually reaching the scoring box was not verifiable
-- retroactively (June deploys predate the git-only deploy plane of #743). Settling that
-- question is #1474's flag-gated re-score, not this backfill. The '?' suffix exists precisely
-- so a consumer cannot mistake this tag for evidence.
--
-- The optimistic_tp branch is retained despite matching zero rows today: it is the correct
-- rule, and it keeps the migration right on any environment (or future restore) whose dated
-- verdicts do straddle the cutover.
UPDATE winners
   SET edge_gate_version = 'edge_validate/pre-2.0?',
       edge_fill_model = CASE
         WHEN edge_validated_at < TIMESTAMP '2026-06-09 18:46:24'
           THEN 'pessimistic+optimistic_tp?'
         ELSE 'pessimistic+conservative_tp?'
       END
 WHERE edge_validated_at IS NOT NULL
   AND edge_gate_version IS NULL
   AND edge_fill_model IS NULL;

-- `edge_oos_start` / `edge_oos_end` are deliberately NOT backfilled: the OOS window a past
-- verdict was computed over is a property of that run's trade set, which was never persisted.
-- Deriving it from `discovery_data_end` would fabricate the END bound (the data available on
-- scoring day), so those rows stay NULL and read as "provenance unknown" rather than as a
-- confidently wrong window.

-- Cohort analysis (#1469) scans by scored date; the column is NULL for every never-scored
-- winner, so a partial index keeps it small.
CREATE INDEX IF NOT EXISTS winners_edge_scored_at_idx
  ON winners (edge_scored_at)
  WHERE edge_scored_at IS NOT NULL;

COMMENT ON COLUMN winners.edge_scored_at IS
  'Issue #1470: UTC instant of the most recent DECIDED L1 verdict (validated, rejected, or '
  'defer) from scripts/edge_validate.py. Unlike edge_validated_at this is set on EVERY '
  'verdict, which is what makes rejections datable and cohort analysis possible.';
COMMENT ON COLUMN winners.edge_gate_version IS
  'Issue #1470: edge_validate.EDGE_GATE_VERSION at scoring time. A trailing "?" marks an '
  'INFERRED backfill value, never a measured one.';
COMMENT ON COLUMN winners.edge_fill_model IS
  'Issue #1470: fill model the verdict was scored under, "<slippage_tier>+<tp_leg>" — e.g. '
  'pessimistic+conservative_tp (post-#494) vs pessimistic+optimistic_tp (legacy). A trailing '
  '"?" marks an INFERRED backfill value; see this migration''s header before trusting one.';
COMMENT ON COLUMN winners.edge_oos_start IS
  'Issue #1470: first OOS trade entry date the verdict was computed over. NULL when the run '
  'produced no usable OOS trades, and on every pre-#1470 backfilled row.';
COMMENT ON COLUMN winners.edge_oos_end IS
  'Issue #1470: last OOS trade entry date the verdict was computed over. NULL when the run '
  'produced no usable OOS trades, and on every pre-#1470 backfilled row.';

DO $$
DECLARE
  n_cols            int;
  n_dated           int;
  n_unstamped       int;
  n_bad_suffix      int;
  n_rejected_dated  int;
  n_rejected_total  int;
  n_inferred_cons   int;
  n_inferred_opt    int;
  n_winners_total   int;
BEGIN
  -- 1. Structural: all five columns exist with the declared types.
  SELECT count(*) INTO n_cols
    FROM information_schema.columns
   WHERE table_schema = current_schema()
     AND table_name = 'winners'
     AND (column_name, data_type) IN (
           ('edge_scored_at',    'timestamp with time zone'),
           ('edge_gate_version', 'text'),
           ('edge_fill_model',   'text'),
           ('edge_oos_start',    'date'),
           ('edge_oos_end',      'date'));
  IF n_cols <> 5 THEN
    RAISE EXCEPTION 'winners edge-provenance columns: expected 5 with declared types, found %', n_cols;
  END IF;

  -- 2. Backfill completeness: every dated validation must now carry all three backfillable
  --    provenance fields. A partial backfill is worse than none — it reads as "this cohort
  --    was never scored" when in fact the UPDATE just missed it.
  SELECT count(*) INTO n_dated FROM winners WHERE edge_validated_at IS NOT NULL;
  SELECT count(*) INTO n_unstamped
    FROM winners
   WHERE edge_validated_at IS NOT NULL
     AND (edge_scored_at IS NULL OR edge_gate_version IS NULL OR edge_fill_model IS NULL);
  IF n_unstamped <> 0 THEN
    RAISE EXCEPTION 'winners edge-provenance backfill incomplete: % of % dated rows unstamped',
      n_unstamped, n_dated;
  END IF;

  --    EMPTY-INPUT-SET GUARD. `n_unstamped = 0` is ALSO trivially true when `n_dated = 0`, so
  --    the assertion above is green on a dataset it never examined — the fail-open this repo
  --    keeps re-discovering (#1100 AC-1, #1373). A populated `winners` with zero dated
  --    validations means the backfill inspected nothing, so "complete" is not a verdict about
  --    provenance. It is NOT an exception: a fresh/empty database must still be migratable,
  --    and the honest failure here is silence, not refusal. Production (4,778 dated rows on
  --    2026-08-06) takes neither branch.
  SELECT count(*) INTO n_winners_total FROM winners;
  IF n_dated = 0 AND n_winners_total > 0 THEN
    RAISE WARNING 'winners edge-provenance: VACUOUS backfill — % winner row(s) exist but NONE '
                  'carry edge_validated_at, so the completeness check above passed on an EMPTY '
                  'input set. Nothing was backfilled. If this is production, STOP and confirm '
                  'you are on the right database before trusting this run.', n_winners_total;
  ELSIF n_dated = 0 THEN
    RAISE NOTICE 'winners edge-provenance: winners table is empty — structural DDL applied, '
                 'nothing to backfill (expected on a fresh/test database).';
  END IF;

  -- 3. Inferred values must be MARKED inferred. A backfilled tag that lost its '?' would be
  --    indistinguishable from a measured stamp — the exact confusion AC-3 forbids.
  SELECT count(*) INTO n_bad_suffix
    FROM winners
   WHERE edge_gate_version = 'edge_validate/pre-2.0?'
     AND edge_fill_model NOT LIKE '%?';
  IF n_bad_suffix <> 0 THEN
    RAISE EXCEPTION 'winners edge_fill_model: % backfilled row(s) lack the inferred "?" marker',
      n_bad_suffix;
  END IF;

  -- 4. Report — not a gate. Rejections having zero provenance HERE is expected and correct;
  --    edge_validate.py stamps them from the next run onward.
  SELECT count(*) FILTER (WHERE edge_scored_at IS NOT NULL), count(*)
    INTO n_rejected_dated, n_rejected_total
    FROM winners WHERE edge_status = 'edge_rejected';
  SELECT count(*) FILTER (WHERE edge_fill_model = 'pessimistic+conservative_tp?'),
         count(*) FILTER (WHERE edge_fill_model = 'pessimistic+optimistic_tp?')
    INTO n_inferred_cons, n_inferred_opt
    FROM winners;

  RAISE NOTICE 'winners edge-provenance: % dated validation(s) backfilled (measured edge_scored_at)', n_dated;
  RAISE NOTICE 'winners edge-provenance: inferred fill model — % conservative_tp?, % optimistic_tp? '
               '(all-one-branch means the date rule carries NO discriminating power; see header)',
               n_inferred_cons, n_inferred_opt;
  RAISE NOTICE 'winners edge-provenance: % of % edge_rejected row(s) datable — the remainder stay '
               'undatable forever; edge_validate.py stamps every verdict from the next run on',
               n_rejected_dated, n_rejected_total;
END;
$$;

COMMIT;
