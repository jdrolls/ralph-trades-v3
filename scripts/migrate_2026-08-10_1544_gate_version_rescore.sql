-- Issue #1544 — gate-version stamp + audited re-score path for stale fidelity verdicts.
--
-- THE RATCHET THIS EXISTS TO BREAK:
--   `live_strategies.execution_status` persists forever; the EVIDENCE that produced it
--   expires out of execution_verify.py's staleness window. A seat demoted to `exec_failed`
--   by a gate later found defective (#1524) or recalibrated (#1174/#1178/#1246/#1526/#1543)
--   therefore stays demoted with nothing able to re-open it:
--     * the nightly scorer's default cohort is `role='bench' AND is_enabled` — 62 of the 74
--       persisted exec_failed rows are DISABLED, so no run loads them at all;
--     * evidence_velocity_allocator.classifyEvidence maps exec_failed -> 'fidelity_failed'
--       -> disposition 'repair', and refresh_bench.benchSeatAccruing positively EXCLUDES
--       exec_failed, so the verdict also keeps the seat out of the accruing cohort.
--   23 of those disabled rows still carry reasons only REMOVED gates could have written
--   ("T1 rate 0.870 below threshold 0.900", "live net P&L ... <= floor"). Nothing re-scores
--   them; the block is one-way and permanent.
--
-- WHAT THIS MIGRATION ADDS (schema only — it changes NO verdict and NO seat state):
--   1. live_strategies.execution_gate_version — the gate generation that wrote the row's
--      current verdict. execution_verify.py stamps it on every persist from #1544 onward.
--      This is the only signal that can see a WITHIN-family recalibration (prose cannot:
--      a pre-#1543 fill-delta verdict reads exactly like a post-#1543 one).
--   2. execution_verdict_rescore_audit — who cleared which seat, when, from which gate
--      version, with the pre-image of the verdict that was cleared. Its UNIQUE
--      (live_strategy_id, superseded_gate_version) is the ONE-SHOT-PER-GATE-VERSION rule:
--      a seat may be re-opened once per superseded gate, never repeatedly until it passes.
--      That is what stops the re-score path becoming a promotion gate with an unlimited
--      retry budget (#1544 decision 3).
--   3. A prose backfill of (1) for the pre-stamp rows, recorded HONESTLY: a row whose
--      reason merely LOOKS like a current-gate reason is stamped 'pre-stamp:current-family',
--      NOT the current version. Claiming we know it was written under today's gate when we
--      do not would silently make it un-rescorable forever — the exact defect being fixed.
--
-- WHAT IT DELIBERATELY DOES NOT DO:
--   * It does not clear, demote, promote, enable, or disable any seat. Clearing is the
--     opt-in job of `scripts/execution_verdict_rescore.py --apply`, which refuses to run
--     without the audit table this migration creates.
--   * It does not touch execution_evidence_reset_at. That column floors the scorer's window
--     at GREATEST(window_start, execution_evidence_reset_at) — stamping it DISCARDS the
--     seat's accrued evidence. It is the identity-change lever (#530), and it is the WRONG
--     lever for a gate defect: there the evidence is still valid and it is the VERDICT that
--     is stale. See the header of execution_verdict_rescore.py.
--   * It creates no SQL function, so scripts/check_migrations_applied.sh is unaffected.
--
-- SAFETY / APPLY NOTES:
--   * ADD COLUMN ... (nullable, no default) is a catalog-only change in PG11+ — no table
--     rewrite — but it still briefly takes ACCESS EXCLUSIVE on live_strategies. Apply with
--     the market closed, like every other live_strategies DDL in this repo.
--   * Idempotent: re-running is a no-op. Self-verifying: the final DO block RAISEs if any
--     object is missing or the backfill left an exec_failed row unstamped.
--   * The catalog changes, so refresh the schema snapshot after applying
--     (scripts/systemd/ralph-schema-snapshot-refresh, or scripts/schema-snapshot-refresh.ts).
--
--   cat scripts/migrate_2026-08-10_1544_gate_version_rescore.sql \
--     | ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -v ON_ERROR_STOP=1 -f -"

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. Gate-version stamp on the verdict row.
-- ─────────────────────────────────────────────────────────────────────────
ALTER TABLE live_strategies
    ADD COLUMN IF NOT EXISTS execution_gate_version TEXT;

COMMENT ON COLUMN live_strategies.execution_gate_version IS
    '#1544: gate generation that produced execution_status/fail_reason. Written by '
    'execution_verify.py (scripts/execution_gate_version.py EXECUTION_GATE_VERSION). '
    'A ''pre-stamp:*'' value is a prose-classified backfill, not a scorer stamp.';

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Audit trail + one-shot-per-gate-version enforcement.
-- ─────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS execution_verdict_rescore_audit (
    id                       BIGSERIAL PRIMARY KEY,
    live_strategy_id         INTEGER NOT NULL REFERENCES live_strategies(id),
    winner_id                UUID,
    -- The gate version/generation the CLEARED verdict was written under. Half of the
    -- one-shot key: re-opening the same seat again requires a NEW superseded version.
    superseded_gate_version  TEXT NOT NULL,
    -- The gate version in force when the clear happened.
    current_gate_version     TEXT NOT NULL,
    prior_execution_status   TEXT NOT NULL,
    prior_fail_reason        TEXT,
    prior_matched_trades     INTEGER,
    prior_pnl_gap            NUMERIC,
    new_execution_status     TEXT NOT NULL,
    actor                    TEXT NOT NULL,
    issue_ref                TEXT,
    created_at               TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
    CONSTRAINT execution_verdict_rescore_audit_role_chk
        CHECK (prior_execution_status IN ('exec_failed')),
    CONSTRAINT execution_verdict_rescore_audit_new_status_chk
        CHECK (new_execution_status IN ('verifying'))
);

COMMENT ON TABLE execution_verdict_rescore_audit IS
    '#1544: append-only record of every fidelity verdict cleared because the gate that '
    'wrote it was superseded. UNIQUE(live_strategy_id, superseded_gate_version) is the '
    'one-shot rule that keeps the re-score path from becoming an unlimited retry budget.';

CREATE UNIQUE INDEX IF NOT EXISTS execution_verdict_rescore_audit_once_per_gate
    ON execution_verdict_rescore_audit (live_strategy_id, superseded_gate_version);

CREATE INDEX IF NOT EXISTS execution_verdict_rescore_audit_created_at
    ON execution_verdict_rescore_audit (created_at DESC);

-- ─────────────────────────────────────────────────────────────────────────
-- 3. Prose backfill of the stamp for pre-#1544 verdicts.
--
-- These regexes MIRROR scripts/execution_gate_version.py (CURRENT_REASON_PATTERNS /
-- SUPERSEDED_REASON_PATTERNS). scripts/__tests__/test_execution_verdict_rescore.py asserts
-- the two agree on a shared corpus, so a change to one that is not mirrored fails a test
-- rather than silently splitting the classification in half.
--
-- Superseded signatures are matched FIRST, exactly as the Python does.
-- ─────────────────────────────────────────────────────────────────────────
UPDATE live_strategies
   SET execution_gate_version = CASE
        WHEN fail_reason ~* 'live[[:space:]]+(net[[:space:]]+)?P&L[[:space:]]+-?[0-9.]+[[:space:]]+(below|<=)'
            THEN 'pre-stamp:legacy-realized-pnl'
        WHEN fail_reason ~* 'T1[[:space:]]+rate[[:space:]]+[0-9.]+[[:space:]]+below[[:space:]]+threshold'
            THEN 'pre-stamp:legacy-t1-rate'
        WHEN fail_reason ~* 'median[[:space:]]+(entry|exit)[[:space:]]+fill[[:space:]]+delta'
          OR fail_reason ~* '(entry|exit)[[:space:]]+fill-delta[[:space:]]+p95'
          OR fail_reason ~* 'bracket-flip[[:space:]]+direction[[:space:]]+skew'
            THEN 'pre-stamp:current-family'
        ELSE 'pre-stamp:unknown'
       END
 WHERE execution_status = 'exec_failed'
   AND execution_gate_version IS NULL;

-- ─────────────────────────────────────────────────────────────────────────
-- 4. Self-verification — RAISE rather than leave a half-applied migration.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    n_col        INTEGER;
    n_tbl        INTEGER;
    n_uniq       INTEGER;
    n_unstamped  INTEGER;
BEGIN
    SELECT count(*) INTO n_col FROM information_schema.columns
     WHERE table_name = 'live_strategies' AND column_name = 'execution_gate_version';
    IF n_col <> 1 THEN
        RAISE EXCEPTION '#1544 FAILED — live_strategies.execution_gate_version missing (found %)', n_col;
    END IF;

    SELECT count(*) INTO n_tbl FROM information_schema.tables
     WHERE table_name = 'execution_verdict_rescore_audit';
    IF n_tbl <> 1 THEN
        RAISE EXCEPTION '#1544 FAILED — execution_verdict_rescore_audit missing (found %)', n_tbl;
    END IF;

    -- Verify the CONSTRAINT, not the NAME. `CREATE UNIQUE INDEX IF NOT EXISTS` is a no-op
    -- when an index of that name already exists — including a NON-unique one, or one over
    -- different columns. A name-only check would then pass while the one-shot rule does not
    -- exist at all, leaving the re-score path with the unlimited retry budget this whole
    -- migration is meant to prevent. So assert uniqueness and the exact key columns, and do
    -- not bind to the name: any index that enforces the rule satisfies it.
    SELECT count(*) INTO n_uniq
      FROM pg_index i
      JOIN pg_class t ON t.oid = i.indrelid
     WHERE t.relname = 'execution_verdict_rescore_audit'
       AND i.indisunique
       AND i.indnkeyatts = 2
       AND (SELECT array_agg(a.attname::text ORDER BY a.attname)
              FROM pg_attribute a
             WHERE a.attrelid = t.oid AND a.attnum = ANY (i.indkey))
           = ARRAY['live_strategy_id', 'superseded_gate_version'];
    IF n_uniq < 1 THEN
        RAISE EXCEPTION '#1544 FAILED — no UNIQUE index on '
                        'execution_verdict_rescore_audit(live_strategy_id, superseded_gate_version). '
                        'Without it the re-score path has an unlimited retry budget. '
                        'A pre-existing index of the same NAME makes CREATE UNIQUE INDEX IF NOT '
                        'EXISTS a silent no-op — drop it and re-run.';
    END IF;

    SELECT count(*) INTO n_unstamped FROM live_strategies
     WHERE execution_status = 'exec_failed' AND execution_gate_version IS NULL;
    IF n_unstamped > 0 THEN
        RAISE EXCEPTION '#1544 FAILED — % exec_failed row(s) left unstamped by the backfill', n_unstamped;
    END IF;

    RAISE NOTICE '#1544 OK — gate-version stamp + audited one-shot re-score path installed; % exec_failed row(s) classified',
        (SELECT count(*) FROM live_strategies WHERE execution_status = 'exec_failed');
END $$;

COMMIT;
