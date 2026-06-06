-- Issue #485 — [FT-pipeline P0] Forward-Test → Evidence-Based Verification Pipeline
-- Split-table verification state machine + DB invariant + guarded promotion-write.
--
-- PRD: docs/prd/forward-test-verification-pipeline.md §7 (corrected split-table model,
-- post PLAN-end Advisor + Cato design review).
--
-- WHAT THIS DOES (all additive, idempotent, self-verifying, feature-flagged OFF):
--   1. winners.edge_status (+ OOS metrics + discovery_data_end)         — per-WINNER edge gate
--   2. live_strategies.execution_status (+ tier counts + metrics)       — per-SEAT exec gate
--   3. ft_pipeline_config single-row feature flag (invariant_enforced)  — staged cutover switch
--   4. Grandfather backfill: currently-live rows → 'grandfathered'      — explicit, NOT silent
--   5. live_strategies BEFORE guard: cross-product invariant + transition legality
--   6. winners CHECK on edge_status vocab
--   7. promote_live_strategy() guarded promotion-write function         — single writer, capped, audited
--
-- SAFETY POSTURE (why this is safe to apply to the running fleet):
--   * Every column is ADD COLUMN IF NOT EXISTS — no rewrite of existing rows' trading params.
--   * The invariant + transition guard are GATED behind ft_pipeline_config.invariant_enforced,
--     which DEFAULTS FALSE. With the flag false the BEFORE trigger is a pure pass-through, so
--     applying this migration changes ZERO behavior on the live fleet (no outage — Cato C2).
--   * Currently role='live' AND is_enabled rows are marked execution_status='grandfathered'
--     — an EXPLICIT, queryable marker (SELECT ... WHERE execution_status='grandfathered'),
--     never a silent pass (AC #4: "zero silently-grandfathered-unverified live seats").
--   * Cutover (a later, deliberate op): UPDATE ft_pipeline_config SET invariant_enforced=true.
--     At that point grandfathered rows remain legal; only NEW unverified promotions are rejected.
--
-- Idempotent — safe to re-run (ADD COLUMN IF NOT EXISTS / CREATE OR REPLACE /
-- DROP TRIGGER IF EXISTS / pg_constraint guard). Self-verifying (DO blocks RAISE on bad state).
--
-- This migration is NOT auto-applied to the live ralph DB by the PR that lands it. P0's
-- merge gate is "migration green on a local fixture; invariant rejects the illegal cross-product"
-- (PRD §12). Apply on dora deliberately, then update the schema snapshot fixture:
--   cat scripts/migrate_2026-06-06_ft_verification_pipeline.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -"

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. winners — per-WINNER edge-validation state + OOS metrics
-- ─────────────────────────────────────────────────────────────────────────
-- edge_status is NON-TERMINAL: a winner re-enters 'discovered' on re-score, can
-- decay edge_validated→edge_rejected, or recover edge_rejected→edge_validated.
-- There is deliberately NO 'live' in the edge vocab (PRD §7.1 — liveness is a
-- separate axis derived from is_enabled AND sim_accounts.is_active).
ALTER TABLE winners ADD COLUMN IF NOT EXISTS edge_status        VARCHAR NOT NULL DEFAULT 'discovered';
ALTER TABLE winners ADD COLUMN IF NOT EXISTS edge_validated_at  TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS oos_trade_count    INTEGER;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS oos_expectancy     DOUBLE PRECISION;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS oos_ci_low         DOUBLE PRECISION;
-- discovery_data_end: the OOS boundary — edge-validation re-scores strictly AFTER this.
ALTER TABLE winners ADD COLUMN IF NOT EXISTS discovery_data_end TIMESTAMP WITHOUT TIME ZONE;

-- Constrain edge_status vocabulary (NULL disallowed — defaulted 'discovered').
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'winners_edge_status_chk') THEN
        ALTER TABLE winners
            ADD CONSTRAINT winners_edge_status_chk
            CHECK (edge_status IN ('discovered', 'edge_validated', 'edge_rejected'));
    END IF;
END $$;

-- Backfill discovery_data_end: prefer the bench's frozen training-end boundary, else created_at.
-- One winner can have N forward_test_bench rows (per-seat); take the MAX training-end (the most
-- recent discovery boundary) as the conservative OOS split. created_at is the fallback.
UPDATE winners w
SET discovery_data_end = COALESCE(
        (SELECT MAX(ftb.backtest_training_end_date)::timestamp
           FROM forward_test_bench ftb
          WHERE ftb.winner_id = w.id),
        w.created_at)
WHERE w.discovery_data_end IS NULL;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. live_strategies — per-SEAT execution-verification state + tier metrics
-- ─────────────────────────────────────────────────────────────────────────
-- execution_status state machine (per PRD §7):
--   pending → verifying → execution_verified | exec_failed | quarantined
-- Plus 'grandfathered' (migration-only seed for pre-existing live seats).
-- Verification TOPS OUT at execution_verified — there is NO 'live' value (PRD §7.1).
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS execution_status       VARCHAR NOT NULL DEFAULT 'pending';
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS execution_verified_at  TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS t0_count               INTEGER NOT NULL DEFAULT 0;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS t1_count               INTEGER NOT NULL DEFAULT 0;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS t2_count               INTEGER NOT NULL DEFAULT 0;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS matched_trades         INTEGER NOT NULL DEFAULT 0;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS regime_buckets_covered INTEGER NOT NULL DEFAULT 0;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS pnl_gap                NUMERIC;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS fail_reason            TEXT;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'live_strategies_execution_status_chk') THEN
        ALTER TABLE live_strategies
            ADD CONSTRAINT live_strategies_execution_status_chk
            CHECK (execution_status IN (
                'pending', 'verifying', 'execution_verified',
                'exec_failed', 'quarantined', 'grandfathered'));
    END IF;
END $$;

-- Grandfather backfill: any row that is CURRENTLY a live, enabled seat is marked
-- 'grandfathered' so the invariant (once enforced) treats it as an explicit, legal
-- pre-existing seat. Every other row stays 'pending' (the column default). This is
-- the ONLY place pre-existing live rows are exempted, and it is EXPLICIT — queryable
-- via execution_status='grandfathered'. Nothing is silently passed.
UPDATE live_strategies
SET execution_status = 'grandfathered'
WHERE role = 'live'
  AND is_enabled = TRUE
  AND execution_status = 'pending';   -- only touch freshly-defaulted rows (idempotent)

-- ─────────────────────────────────────────────────────────────────────────
-- 3. ft_pipeline_config — single-row feature flag (staged cutover switch)
-- ─────────────────────────────────────────────────────────────────────────
-- One row, enforced via a boolean PK that can only be TRUE. The invariant +
-- transition guard read invariant_enforced on every fire. DEFAULT FALSE so this
-- migration is a no-op on the running fleet until a deliberate cutover.
CREATE TABLE IF NOT EXISTS ft_pipeline_config (
    id                   BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
    invariant_enforced   BOOLEAN NOT NULL DEFAULT FALSE,
    grandfather_cutover_at TIMESTAMP WITHOUT TIME ZONE,
    notes                TEXT,
    updated_at           TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW()
);
INSERT INTO ft_pipeline_config (id, invariant_enforced, notes)
VALUES (TRUE, FALSE, 'Seeded by #485 migration. Flip invariant_enforced=true at P5 cutover.')
ON CONFLICT (id) DO NOTHING;

-- ─────────────────────────────────────────────────────────────────────────
-- 4. live_strategies BEFORE guard — cross-product invariant + transition legality
-- ─────────────────────────────────────────────────────────────────────────
-- BOTH checks are gated behind ft_pipeline_config.invariant_enforced. With the
-- flag FALSE (migration default) this trigger is a pure pass-through.
--
-- Cross-product invariant (Cato C1 / AC #3): a row may be role='live' AND is_enabled
--   only if execution_status='grandfathered' (explicit pre-existing exemption) OR
--   (execution_status='execution_verified' AND its winner edge_status='edge_validated').
--   This is the DB-level gate so a manual psql / canary / guarded-fn write cannot leak
--   an unverified strategy onto a real seat. NOTE: in P0 the executor predicate is
--   UNCHANGED (executor.py:571,826 read only is_enabled AND sim_accounts.is_active), so
--   this trigger is currently the SOLE gate, not yet defense-in-depth. P5/S2 adds the
--   executor-side execution_status='execution_verified' check, at which point the DB
--   trigger becomes the backstop behind it.
--
-- Transition legality (AC #3 "illegal transitions rejected"): execution_status may
--   only move along defined edges; the headline forbidden edge is pending→execution_verified
--   (skipping 'verifying'). Demotion / re-verify / quarantine edges are explicitly allowed.
CREATE OR REPLACE FUNCTION live_strategies_verification_guard_fn() RETURNS TRIGGER AS $$
DECLARE
    enforced  BOOLEAN;
    w_edge    VARCHAR;
    legal     BOOLEAN;
BEGIN
    SELECT invariant_enforced INTO enforced FROM ft_pipeline_config WHERE id = TRUE;
    IF NOT FOUND THEN
        -- Money-gate FAIL-CLOSED: a missing ft_pipeline_config row is an abnormal state
        -- (the migration seeds exactly one row). Err toward ENFORCING rather than silently
        -- unguarding the fleet — this is outage-free, because under enforcement the existing
        -- grandfathered + execution_verified live seats still pass; only an *illegal* live
        -- write (unverified row -> live) is blocked, which is the safe direction. Loud so
        -- the missing config is diagnosable.
        RAISE WARNING 'FT-pipeline: ft_pipeline_config row missing — failing CLOSED (enforcing invariant)';
        enforced := TRUE;
    END IF;

    IF NOT enforced THEN
        RETURN NEW;          -- staged: flag off → pure pass-through
    END IF;

    -- ── Transition legality (UPDATE only, and only when execution_status changes) ──
    IF TG_OP = 'UPDATE' AND NEW.execution_status IS DISTINCT FROM OLD.execution_status THEN
        legal := CASE OLD.execution_status
            WHEN 'pending'             THEN NEW.execution_status IN ('verifying', 'exec_failed', 'quarantined')
            WHEN 'verifying'           THEN NEW.execution_status IN ('execution_verified', 'exec_failed', 'quarantined', 'pending')
            WHEN 'execution_verified'  THEN NEW.execution_status IN ('verifying', 'exec_failed', 'quarantined')
            WHEN 'exec_failed'         THEN NEW.execution_status IN ('verifying', 'pending', 'quarantined')
            WHEN 'quarantined'         THEN NEW.execution_status IN ('verifying', 'pending', 'exec_failed')
            WHEN 'grandfathered'       THEN NEW.execution_status IN ('verifying', 'execution_verified', 'exec_failed', 'quarantined', 'pending')
            ELSE FALSE
        END;
        IF NOT legal THEN
            RAISE EXCEPTION
                'FT-pipeline transition guard: illegal execution_status transition % -> % on live_strategies.id=%',
                OLD.execution_status, NEW.execution_status, NEW.id;
        END IF;
    END IF;

    -- ── Cross-product invariant (INSERT + UPDATE) ──
    IF NEW.role = 'live' AND NEW.is_enabled = TRUE THEN
        IF NEW.execution_status = 'grandfathered' AND TG_OP = 'UPDATE' THEN
            -- Explicit pre-existing exemption — honored ONLY on UPDATE of an already-
            -- grandfathered seat. The migration backfill (flag-off) is the SOLE producer
            -- of the grandfathered state; a fresh INSERT cannot self-grandfather a row
            -- onto a real seat, and the transition guard above forbids any UPDATE *into*
            -- grandfathered. So this branch only ever passes the real pre-existing seats.
            NULL;
        ELSIF NEW.execution_status = 'execution_verified' THEN
            SELECT edge_status INTO w_edge FROM winners WHERE id = NEW.winner_id;
            IF w_edge IS DISTINCT FROM 'edge_validated' THEN
                RAISE EXCEPTION
                    'FT-pipeline invariant: live+enabled live_strategies.id=% requires its winner edge_validated (winner_id=% has edge_status=%)',
                    NEW.id, NEW.winner_id, COALESCE(w_edge, '<no winner row>');
            END IF;
        ELSE
            RAISE EXCEPTION
                'FT-pipeline invariant: live+enabled live_strategies.id=% requires execution_status=execution_verified (with an edge_validated winner); grandfathered is honored only on pre-existing seats (UPDATE), not %  (got execution_status=%)',
                NEW.id, TG_OP, NEW.execution_status;
        END IF;
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- BEFORE so a violating write is rejected before it lands (the AFTER audit trigger
-- from #375 still captures legal writes). Name sorts before 'trg_live_strategies_audit_*'
-- but BEFORE/AFTER ordering is independent of name across the two timing classes anyway.
DROP TRIGGER IF EXISTS trg_live_strategies_verification_guard ON live_strategies;
CREATE TRIGGER trg_live_strategies_verification_guard
    BEFORE INSERT OR UPDATE ON live_strategies
    FOR EACH ROW EXECUTE FUNCTION live_strategies_verification_guard_fn();

-- ─────────────────────────────────────────────────────────────────────────
-- 5. promote_live_strategy() — the single guarded promotion-write
-- ─────────────────────────────────────────────────────────────────────────
-- ALL promotion writes (auto-bump loop, PostMarketCheck scorer, manual ops) go
-- through this one function (PRD §7.5/7.6, memory #381). Properties:
--   * Mandatory scoping: refuses a NULL/empty id list (no unscoped wipe).
--   * pg_advisory_xact_lock single-writer: concurrent promotions serialize; a scarce
--     seat cannot be double-booked, and no promotion interleaves a 60s hot-reload.
--   * Row-count cap: refuses a tx that would touch more than p_max_rows rows.
--   * Per-row verify gate: a row is only promoted (role='live', is_enabled=true) when
--     its winner is edge_validated AND its own execution_status='execution_verified'.
--     Ineligible rows are skipped (returned promoted=false + reason), never forced.
--   * Audited: each UPDATE is captured by the existing #375 AFTER audit trigger.
--   * Staggered: the per-row loop enables one seat at a time; the p_max_rows cap bounds
--     the batch so the executor's hot-reload never mass-resubscribes (which hangs it).
-- Lock key 1163218053 (0x45554C85) — a stable constant so every caller contends the same lock.
CREATE OR REPLACE FUNCTION promote_live_strategy(
    p_target_ids INTEGER[],
    p_winner_id  UUID    DEFAULT NULL,
    p_max_rows   INTEGER DEFAULT 5,
    p_actor      TEXT    DEFAULT NULL
) RETURNS TABLE(id INTEGER, promoted BOOLEAN, reason TEXT) AS $$
DECLARE
    n_targets INTEGER;
    hard_cap  CONSTANT INTEGER := 10;   -- absolute ceiling (mirrors MASS_DISABLE_THRESHOLD)
    eff_cap   INTEGER;
    rec       RECORD;
    w_edge    VARCHAR;
BEGIN
    -- Mandatory scoping — refuse an unscoped call outright (the 43-row-incident class).
    IF p_target_ids IS NULL OR cardinality(p_target_ids) = 0 THEN
        RAISE EXCEPTION 'promote_live_strategy: refused — target id list is required (no unscoped promotion)';
    END IF;

    eff_cap := LEAST(COALESCE(p_max_rows, 5), hard_cap);
    IF eff_cap < 1 THEN
        RAISE EXCEPTION 'promote_live_strategy: refused — p_max_rows must be >= 1 (got %)', p_max_rows;
    END IF;

    -- Single-writer advisory lock (xact-scoped → auto-released on COMMIT/ROLLBACK).
    PERFORM pg_advisory_xact_lock(1163218053);   -- 1163218053 = 0x45554C85 (keep in lockstep with the test harness)

    -- Row-count cap: count the scoped target set BEFORE any write; refuse if oversized.
    SELECT COUNT(*) INTO n_targets
      FROM live_strategies ls
     WHERE ls.id = ANY(p_target_ids)
       AND (p_winner_id IS NULL OR ls.winner_id = p_winner_id);
    IF n_targets > eff_cap THEN
        RAISE EXCEPTION 'promote_live_strategy: refused — % rows in scope exceeds cap of % (target=%, winner=%)',
            n_targets, eff_cap, cardinality(p_target_ids), p_winner_id;
    END IF;

    -- Per-row, staggered: promote only verified+validated rows; skip (don't force) the rest.
    FOR rec IN
        SELECT ls.id AS ls_id, ls.winner_id, ls.execution_status
          FROM live_strategies ls
         WHERE ls.id = ANY(p_target_ids)
           AND (p_winner_id IS NULL OR ls.winner_id = p_winner_id)
         ORDER BY ls.id
    LOOP
        SELECT edge_status INTO w_edge FROM winners WHERE winners.id = rec.winner_id;

        IF rec.execution_status <> 'execution_verified' THEN
            id := rec.ls_id; promoted := FALSE;
            reason := format('skipped: execution_status=%s (need execution_verified)', rec.execution_status);
            RETURN NEXT;
        ELSIF w_edge IS DISTINCT FROM 'edge_validated' THEN
            id := rec.ls_id; promoted := FALSE;
            reason := format('skipped: winner edge_status=%s (need edge_validated)', COALESCE(w_edge, '<none>'));
            RETURN NEXT;
        ELSE
            -- Re-assert eligibility INSIDE the UPDATE predicate (atomic, TOCTOU-safe):
            -- a concurrent winner-demotion or re-verify between the cursor read and here
            -- must not let a now-ineligible row through. If the row no longer qualifies,
            -- the UPDATE matches 0 rows and we report it skipped rather than forcing it.
            UPDATE live_strategies
               SET role = 'live', is_enabled = TRUE, updated_at = NOW()
             WHERE live_strategies.id = rec.ls_id
               AND live_strategies.execution_status = 'execution_verified'
               AND EXISTS (SELECT 1 FROM winners w
                            WHERE w.id = live_strategies.winner_id
                              AND w.edge_status = 'edge_validated');
            IF FOUND THEN
                id := rec.ls_id; promoted := TRUE;
                reason := COALESCE('promoted by ' || NULLIF(p_actor, ''), 'promoted');
            ELSE
                id := rec.ls_id; promoted := FALSE;
                reason := 'skipped: eligibility changed concurrently (re-check failed at write time)';
            END IF;
            RETURN NEXT;
        END IF;
    END LOOP;

    RETURN;
END;
$$ LANGUAGE plpgsql;

-- ─────────────────────────────────────────────────────────────────────────
-- 6. Verify — self-check the migration installed correctly
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    n_win_cols   INT;
    n_ls_cols    INT;
    n_trig       INT;
    n_fn         INT;
    n_cfg        INT;
    n_orphan_dde INT;
BEGIN
    SELECT COUNT(*) INTO n_win_cols FROM information_schema.columns
     WHERE table_name='winners' AND table_schema='public'
       AND column_name IN ('edge_status','edge_validated_at','oos_trade_count','oos_expectancy','oos_ci_low','discovery_data_end');
    IF n_win_cols <> 6 THEN
        RAISE EXCEPTION '#485 migration FAILED — expected 6 winners columns, found %', n_win_cols;
    END IF;

    SELECT COUNT(*) INTO n_ls_cols FROM information_schema.columns
     WHERE table_name='live_strategies' AND table_schema='public'
       AND column_name IN ('execution_status','execution_verified_at','t0_count','t1_count','t2_count','matched_trades','regime_buckets_covered','pnl_gap','fail_reason');
    IF n_ls_cols <> 9 THEN
        RAISE EXCEPTION '#485 migration FAILED — expected 9 live_strategies columns, found %', n_ls_cols;
    END IF;

    SELECT COUNT(*) INTO n_trig FROM pg_trigger
     WHERE tgrelid='live_strategies'::regclass AND tgname='trg_live_strategies_verification_guard';
    IF n_trig <> 1 THEN
        RAISE EXCEPTION '#485 migration FAILED — verification guard trigger not installed (found %)', n_trig;
    END IF;

    SELECT COUNT(*) INTO n_fn FROM pg_proc WHERE proname IN ('live_strategies_verification_guard_fn','promote_live_strategy');
    IF n_fn < 2 THEN
        RAISE EXCEPTION '#485 migration FAILED — expected guard + promote functions, found %', n_fn;
    END IF;

    SELECT COUNT(*) INTO n_cfg FROM ft_pipeline_config WHERE id = TRUE;
    IF n_cfg <> 1 THEN
        RAISE EXCEPTION '#485 migration FAILED — ft_pipeline_config single row missing (found %)', n_cfg;
    END IF;

    -- discovery_data_end must be fully backfilled (no NULLs left for existing winners).
    SELECT COUNT(*) INTO n_orphan_dde FROM winners WHERE discovery_data_end IS NULL;
    IF n_orphan_dde > 0 THEN
        RAISE EXCEPTION '#485 migration FAILED — % winners left with NULL discovery_data_end', n_orphan_dde;
    END IF;

    RAISE NOTICE '#485 migration OK — 6 winners cols, 9 live_strategies cols, guard trigger, 2 fns, config seeded (invariant_enforced=FALSE), discovery_data_end backfilled';
END $$;

COMMIT;
