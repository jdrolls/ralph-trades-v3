-- ════════════════════════════════════════════════════════════════════════════
-- migrate_2026-08-06_1473_edge_appeal.sql
-- Issue #1473 (epic #1469, L1 edge_validate v2) — one-shot 90d appeal.
--
-- `edge_rejected` stops being a life sentence. A winner rejected by L1 gets
-- EXACTLY ONE pre-registered re-test at a STRICTER bar (CI 95% → 97.5%); pass
-- flips it back to `edge_validated`, fail lands it in the NEW terminal state
-- `edge_rejected_final`. There is no third look — the appeal counter is the
-- structural bound, not a convention.
--
-- Why one look at a stricter bar (issue body, first-principles review): unbounded
-- re-testing is resurrect-until-lucky (multiple comparisons). One pre-registered
-- look with a corrected threshold is standard sequential-testing hygiene.
--
-- What this migration installs:
--   1. `edge_rejected_final` added to the winners.edge_status closed set. The
--      CHECK is a closed set (`winners_edge_status_chk`), so the scorer CANNOT
--      write the new literal until this runs — APPLY THIS BEFORE DEPLOYING
--      scripts/edge_validate.py.
--   2. Appeal bookkeeping columns on `winners` — the appeal counter plus a
--      snapshot of the FIRST verdict's metrics, which the appeal re-score would
--      otherwise overwrite in place (both verdicts must survive, per AC).
--   3. `edge_appeal_overturn_rate` — the queryable half of the kill-switch
--      criterion (overturn rate > ~40% sustained ⇒ re-derive L1 thresholds and
--      reopen the remove-the-gate question with data).
--
-- Idempotent: safe to re-run. Read-committed, single transaction.
-- Apply:  psql "$DATABASE_URL" -f scripts/migrate_2026-08-06_1473_edge_appeal.sql
-- ════════════════════════════════════════════════════════════════════════════

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. Structural preflight — fail loudly rather than installing a partial gate.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
BEGIN
    IF to_regclass('winners') IS NULL THEN
        RAISE EXCEPTION '#1473 edge-appeal migration refused — winners table is missing';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_name = 'winners' AND column_name = 'edge_status'
    ) THEN
        RAISE EXCEPTION '#1473 edge-appeal migration refused — winners.edge_status is missing '
                        '(apply migrate_2026-06-06_ft_verification_pipeline.sql first)';
    END IF;
END $$;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Widen the edge_status closed set with the new TERMINAL literal.
--
--    `edge_rejected`       — appealable (non-terminal). The nightly drain now
--                            re-scores these once, at the stricter bar.
--    `edge_rejected_final` — terminal. Never re-scored again, by any mode.
--
--    DROP + ADD rather than a bare ADD: the constraint already exists with the
--    narrow set, and a CHECK cannot be replaced in place. Both statements are
--    guarded so a partially-applied run converges.
-- ─────────────────────────────────────────────────────────────────────────
ALTER TABLE winners DROP CONSTRAINT IF EXISTS winners_edge_status_chk;
ALTER TABLE winners ADD CONSTRAINT winners_edge_status_chk
    CHECK (edge_status IN ('discovered', 'edge_validated', 'edge_rejected', 'edge_rejected_final'));

-- ─────────────────────────────────────────────────────────────────────────
-- 3. Appeal bookkeeping.
--
--    edge_appeal_count is the STRUCTURAL "exactly once" bound — a CHECK caps it
--    at 1, so even a buggy caller cannot buy a third look; the DB refuses the
--    write. The edge_first_* columns snapshot the pre-appeal verdict, because
--    the appeal re-score overwrites oos_expectancy / oos_ci_low / oos_trade_count
--    in place and AC1 requires BOTH verdicts to survive.
--
--    edge_first_verdict_at is NULL for the pre-existing rejected cohort: nothing
--    ever timestamped a rejection (that gap is epic sibling #1470's job, and the
--    appeal schedule deliberately keys off DISCOVERY date, not rejection date, so
--    this migration does not depend on it).
-- ─────────────────────────────────────────────────────────────────────────
ALTER TABLE winners ADD COLUMN IF NOT EXISTS edge_appeal_count       INTEGER NOT NULL DEFAULT 0;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS edge_appeal_at          TIMESTAMP;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS edge_first_verdict      VARCHAR;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS edge_first_verdict_at   TIMESTAMP;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS edge_first_oos_n        INTEGER;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS edge_first_oos_expectancy DOUBLE PRECISION;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS edge_first_oos_ci_low   DOUBLE PRECISION;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS edge_appeal_ci_confidence DOUBLE PRECISION;
-- The DECISION, recorded once and never revised. edge_status keeps moving (the
-- all-statuses sweep can re-reject an overturned winner), so an overturn rate
-- inferred from current status would silently drift: the re-rejected row would sit
-- in the denominator while matching neither outcome, deflating the measured rate
-- that the kill-switch reads. Measuring a decision means storing the decision.
ALTER TABLE winners ADD COLUMN IF NOT EXISTS edge_appeal_outcome VARCHAR;
ALTER TABLE winners DROP CONSTRAINT IF EXISTS winners_edge_appeal_outcome_chk;
ALTER TABLE winners ADD CONSTRAINT winners_edge_appeal_outcome_chk
    CHECK (edge_appeal_outcome IS NULL OR edge_appeal_outcome IN ('overturned', 'upheld'));
-- An outcome exists exactly when an appeal was decided, and never otherwise.
ALTER TABLE winners DROP CONSTRAINT IF EXISTS winners_edge_appeal_outcome_pairs_chk;
ALTER TABLE winners ADD CONSTRAINT winners_edge_appeal_outcome_pairs_chk
    CHECK ((edge_appeal_outcome IS NULL) = (edge_appeal_count = 0));
-- A recorded bar must at least be a probability. The DB deliberately does NOT assert
-- that it EXCEEDS the first test's bar: the base bar is a CLI tunable the row never
-- stores, so that relation is enforced where both values exist (edge_validate.py
-- refuses --appeal-ci-confidence <= --ci-confidence).
ALTER TABLE winners DROP CONSTRAINT IF EXISTS winners_edge_appeal_ci_range_chk;
ALTER TABLE winners ADD CONSTRAINT winners_edge_appeal_ci_range_chk
    CHECK (edge_appeal_ci_confidence IS NULL
           OR (edge_appeal_ci_confidence > 0 AND edge_appeal_ci_confidence < 1));

-- DELIBERATELY NOT CONSTRAINED: `edge_rejected_final` + `edge_appeal_outcome='overturned'`.
-- That pairing looks contradictory but is legitimate HISTORY: the appeal overturned the
-- winner, and a later all-statuses decay re-score terminally re-rejected it. The outcome
-- column answers "what did the APPEAL decide?", which is what the kill-switch measures
-- (were L1's rejections wrong at appeal time?) — so such a row SHOULD count as an
-- overturn. Constraining the pair would force the outcome to track current status, which
-- is exactly the drift the column was added to eliminate.

ALTER TABLE winners DROP CONSTRAINT IF EXISTS winners_edge_appeal_count_chk;
ALTER TABLE winners ADD CONSTRAINT winners_edge_appeal_count_chk
    CHECK (edge_appeal_count >= 0 AND edge_appeal_count <= 1);

-- A terminal `edge_rejected_final` can only be reached THROUGH an appeal. This is
-- the DB-side statement of "no third look": the state is unreachable without the
-- counter having been consumed, so a caller cannot mint a final rejection that
-- bypassed the stricter-bar re-test.
ALTER TABLE winners DROP CONSTRAINT IF EXISTS winners_edge_rejected_final_needs_appeal_chk;
-- Requires the full APPEAL RECEIPT, not merely a counter: a terminal rejection must
-- carry the timestamp and the stricter CI it was decided at. A counter alone could be
-- set by any write; the receipt can only come from the appeal path.
ALTER TABLE winners ADD CONSTRAINT winners_edge_rejected_final_needs_appeal_chk
    CHECK (edge_status <> 'edge_rejected_final'
           OR (edge_appeal_count = 1
               AND edge_appeal_at IS NOT NULL
               AND edge_appeal_ci_confidence IS NOT NULL));

COMMENT ON COLUMN winners.edge_appeal_count IS
    '#1473: number of L1 appeals consumed (0 or 1). One pre-registered re-test at a stricter bar; capped by CHECK.';
COMMENT ON COLUMN winners.edge_appeal_at IS
    '#1473: when the one-shot appeal was DECIDED (not when it became eligible).';
COMMENT ON COLUMN winners.edge_first_verdict IS
    '#1473: the pre-appeal verdict (always edge_rejected today) — retained so both verdicts survive the re-score.';
COMMENT ON COLUMN winners.edge_first_oos_n IS
    '#1473: OOS trade count at the FIRST test. The appeal is ripe only when current OOS n >= 2x this.';
COMMENT ON COLUMN winners.edge_appeal_outcome IS
    '#1473: the appeal DECISION (overturned|upheld), written once. The overturn rate reads this, '
    'never the mutable edge_status, so a later re-score cannot drift the kill-switch measurement.';
COMMENT ON COLUMN winners.edge_appeal_ci_confidence IS
    '#1473: the stricter CI confidence the appeal was decided at (0.975 by default vs 0.95 for the first test).';

-- Appeal-selection support: the nightly drain admits rejected winners oldest-first
-- past their 90-day window. Partial index keeps that scan off the 15k-row table.
CREATE INDEX IF NOT EXISTS idx_winners_edge_appeal_pending
    ON winners (created_at)
    WHERE edge_status = 'edge_rejected' AND edge_appeal_count = 0;

-- ─────────────────────────────────────────────────────────────────────────
-- 4. Overturn rate — the kill-switch measurement, queryable (AC3).
--
--    overturn_rate = appeals PASSED / appeals DECIDED. It is the direct
--    measurement of the calendar-executioner false-negative hypothesis: if a
--    sustained rate exceeds ~40%, L1's thresholds are rejecting real edges and
--    must be re-derived (and "remove the gate entirely" reopens WITH data).
--
--    `decided` counts consumed appeals, so an un-ripe or deferred appeal (which
--    never consumes the counter) is correctly absent from the denominator —
--    the denominator is decisions, not attempts.
--
--    DROP + CREATE, never CREATE OR REPLACE: replacing a view aborts on any
--    column type/name drift (ralph #1466).
-- ─────────────────────────────────────────────────────────────────────────
DROP VIEW IF EXISTS edge_appeal_overturn_rate;
CREATE VIEW edge_appeal_overturn_rate AS
SELECT
    COUNT(*)                                                        AS appeals_decided,
    COUNT(*) FILTER (WHERE edge_appeal_outcome = 'overturned')      AS appeals_overturned,
    COUNT(*) FILTER (WHERE edge_appeal_outcome = 'upheld')          AS appeals_upheld,
    ROUND(
        COUNT(*) FILTER (WHERE edge_appeal_outcome = 'overturned')::numeric
        / NULLIF(COUNT(*), 0), 4)                                   AS overturn_rate,
    0.40::numeric                                                   AS kill_switch_threshold,
    -- Below the sample floor the ratio is noise, so the flag stays FALSE rather
    -- than firing on a 1-of-1 run — but the counts above are always visible, so a
    -- below-floor cohort is never silently hidden (ralph #1393 sample-floor rule).
    50                                                              AS kill_switch_min_sample,
    (COUNT(*) >= 50
     AND COUNT(*) FILTER (WHERE edge_appeal_outcome = 'overturned')::numeric
         / NULLIF(COUNT(*), 0) > 0.40)                              AS kill_switch_tripped,
    MIN(edge_appeal_at)                                             AS first_appeal_at,
    MAX(edge_appeal_at)                                             AS last_appeal_at
FROM winners
WHERE edge_appeal_count = 1;

COMMENT ON VIEW edge_appeal_overturn_rate IS
    '#1473: L1 appeal overturn rate (passed/decided) + the ~40% kill-switch criterion. '
    'Sustained overturn above the threshold means L1 thresholds must be re-derived and the '
    'remove-the-gate question reopens with data.';

COMMIT;

-- ════════════════════════════════════════════════════════════════════════════
-- Post-apply verification (read-only — run after COMMIT):
--
--   SELECT pg_get_constraintdef(oid) FROM pg_constraint
--    WHERE conrelid='winners'::regclass AND conname='winners_edge_status_chk';
--   -- expect the 4-literal set including edge_rejected_final
--
--   SELECT * FROM edge_appeal_overturn_rate;
--   -- expect appeals_decided=0 immediately after apply (no appeal has run yet)
--
--   SELECT count(*) FROM winners
--    WHERE status <> 'archived' AND edge_status='edge_rejected'
--      AND edge_appeal_count = 0 AND created_at <= now() - interval '90 days';
--   -- the initial appeal backlog (4,239 on 2026-08-06); drained oldest-first in
--   -- bounded batches by scripts/edge_validate.py --appeal-batch-size.
-- ════════════════════════════════════════════════════════════════════════════
