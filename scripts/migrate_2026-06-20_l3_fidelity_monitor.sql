-- ============================================================================
-- #725 [pipeline-levels][P4] L3 post-promotion fidelity monitor + auto-demote
-- ============================================================================
-- AC-7. Adds the DB surface for a monitor that re-runs the SAME T0/T1/P&L
-- execution-fidelity math (scripts/execution_verify.py) on LIVE fills for L3
-- seats (role='live' AND is_enabled), and auto-demotes a breached canary back
-- to L2 (re-verify) or quarantined.
--
-- WHAT THIS MIGRATION ADDS
--   1. ft_pipeline_config: 3 columns — l3_monitor_autodemote_enabled (DEFAULT
--      FALSE = observe-only), l3_fleet_match_rate_sla, l2_gate_tighten_multiplier
--      (DEFAULT 1.0 = no-op). All defaults make this migration a behavioural
--      no-op on the running fleet until a deliberate cutover (mirrors #485).
--   2. live_strategies: l3_demoted_at, l3_demote_reason (diagnostics).
--   3. l3_fidelity_events: append-only audit (one row per monitor decision).
--   4. demote_live_strategy(): the money-path auto-demote fn. MIRRORS
--      promote_live_strategy() — same advisory lock 1163218053, mandatory
--      scoping, atomic guarded UPDATE, durable audit row in the SAME txn.
--      #83 guard: refuses to demote a seat with an OPEN live_positions row.
--
-- SAFETY POSTURE
--   * Auto-demote is OBSERVE-ONLY by default (the Python monitor only CALLS this
--     fn when l3_monitor_autodemote_enabled=TRUE or --enable-autodemote). This
--     migration creating the fn does NOT itself demote anything.
--   * The demote transition (live->bench, verified->quarantined/verifying,
--     enabled->disabled) is an explicitly-ALLOWED edge in
--     live_strategies_verification_guard_fn (the guard permits demotion / re-verify
--     / quarantine edges), and the guard is gated behind invariant_enforced=FALSE
--     anyway → this fn is safe under both flag states.
--   * Lock key 1163218053 (0x45554C85) — the SAME single-writer key the executor
--     takes before INSERT INTO live_positions (executor.py:6998), promote_live_strategy,
--     and begin_grandfather_verification. Sharing it is what makes the open-position
--     check + demote atomic against a concurrent position open (#521 TOCTOU).
-- ============================================================================

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. ft_pipeline_config — monitor flags (all defaults = behavioural no-op)
-- ─────────────────────────────────────────────────────────────────────────
ALTER TABLE ft_pipeline_config
    ADD COLUMN IF NOT EXISTS l3_monitor_autodemote_enabled BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE ft_pipeline_config
    ADD COLUMN IF NOT EXISTS l3_fleet_match_rate_sla NUMERIC NOT NULL DEFAULT 0.50;
ALTER TABLE ft_pipeline_config
    ADD COLUMN IF NOT EXISTS l2_gate_tighten_multiplier NUMERIC NOT NULL DEFAULT 1.0;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. live_strategies — demotion diagnostics
-- ─────────────────────────────────────────────────────────────────────────
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS l3_demoted_at   TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS l3_demote_reason TEXT;

-- ─────────────────────────────────────────────────────────────────────────
-- 3. l3_fidelity_events — append-only monitor audit
-- ─────────────────────────────────────────────────────────────────────────
-- One row per monitor decision per seat per run. action is a closed set; the
-- CHECK is additive — extend the IN-list here if a new action verb is added
-- (the SQL-artifact-with-enum-shaped-column gotcha: probe pg_constraint, keep
-- the producer's value set inside the constraint).
CREATE TABLE IF NOT EXISTS l3_fidelity_events (
    id                BIGSERIAL PRIMARY KEY,
    ts                TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
    -- NULL for fleet-level events (action='sla_breach'); a seat id for per-seat events.
    live_strategy_id  INTEGER,
    winner_id         UUID,
    verdict           VARCHAR NOT NULL,
    action            VARCHAR NOT NULL
        CHECK (action IN ('observed','demoted','deferred_open_position','skipped','healthy','sla_breach','config_error')),
    t0_count          INTEGER,
    t1_count          INTEGER,
    t2_count          INTEGER,
    matched_trades    INTEGER,
    coverage          NUMERIC,
    reason            TEXT
);
CREATE INDEX IF NOT EXISTS idx_l3_fidelity_events_seat_ts
    ON l3_fidelity_events (live_strategy_id, ts DESC);

-- ─────────────────────────────────────────────────────────────────────────
-- 4. demote_live_strategy() — the money-path auto-demote fn
-- ─────────────────────────────────────────────────────────────────────────
-- Mirrors promote_live_strategy(): mandatory scoping, single-writer advisory
-- lock, atomic guarded UPDATE re-asserting eligibility at write time, durable
-- audit row in the SAME txn. Demotes ONE seat per call (the monitor loops).
--
-- p_target_status is the execution_status the demoted (now role='bench') seat
-- lands in:
--   'quarantined'  — T0 fatal divergence. Terminal until manual/upstream re-eval
--                    (does NOT re-enter the L2 verify cohort).
--   'verifying'    — T1-rate breach (exec_failed-class). Re-enters the L2 cohort
--                    (execution_verify selects role='bench' pending/verifying) →
--                    "re-verify on a TTL": accumulates FRESH evidence (we reset
--                    execution_evidence_reset_at) before it can re-pass L2.
--   'exec_failed'  — allowed too, if a caller wants a non-re-verifying failure.
--
-- #83: NEVER demote (disable) a seat with an OPEN live_positions row — the
-- executor would stop monitoring it and the position orphans. Under the shared
-- lock we re-check open positions and DEFER (audit only) if any exist.
CREATE OR REPLACE FUNCTION demote_live_strategy(
    p_id            INTEGER,
    p_target_status TEXT,
    p_verdict       TEXT    DEFAULT NULL,
    p_reason        TEXT    DEFAULT NULL,
    p_t0            INTEGER DEFAULT NULL,
    p_t1            INTEGER DEFAULT NULL,
    p_t2            INTEGER DEFAULT NULL,
    p_matched       INTEGER DEFAULT NULL,
    p_coverage      NUMERIC DEFAULT NULL,
    p_actor         TEXT    DEFAULT NULL
) RETURNS TABLE(id INTEGER, demoted BOOLEAN, reason TEXT) AS $$
DECLARE
    v_winner   UUID;
    v_open     INTEGER;
    v_full_reason TEXT;
BEGIN
    -- Mandatory scoping — refuse a null/garbage target (the unscoped-write class).
    IF p_id IS NULL THEN
        RAISE EXCEPTION 'demote_live_strategy: refused — p_id is required';
    END IF;
    IF p_target_status IS NULL OR p_target_status NOT IN ('quarantined','verifying','exec_failed') THEN
        RAISE EXCEPTION 'demote_live_strategy: refused — p_target_status must be one of quarantined|verifying|exec_failed (got %)', p_target_status;
    END IF;

    v_full_reason := COALESCE(p_reason, 'l3_monitor breach')
                     || COALESCE(' by ' || NULLIF(p_actor, ''), '');

    -- Single-writer advisory lock (xact-scoped). SAME key as the executor's
    -- live_positions INSERT + promote + grandfather walk → the open-position
    -- check below and the demote UPDATE are atomic against a concurrent open.
    PERFORM pg_advisory_xact_lock(1163218053);   -- 0x45554C85 (lockstep with all FT callers)

    SELECT winner_id INTO v_winner FROM live_strategies WHERE live_strategies.id = p_id;

    -- #83: refuse to demote a seat that currently holds an OPEN position.
    SELECT COUNT(*) INTO v_open
      FROM live_positions lp
     WHERE lp.live_strategy_id = p_id
       AND lp.closed_at IS NULL;

    IF v_open > 0 THEN
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count, t2_count, matched_trades, coverage, reason)
        VALUES (p_id, v_winner, COALESCE(p_verdict, p_target_status), 'deferred_open_position',
                p_t0, p_t1, p_t2, p_matched, p_coverage,
                format('deferred: %s open position(s) — not disabling (#83 orphan guard); %s', v_open, v_full_reason));
        id := p_id; demoted := FALSE;
        reason := format('deferred: %s open position(s) — demote skipped to avoid orphaning', v_open);
        RETURN NEXT;
        RETURN;
    END IF;

    -- Atomic guarded demote: re-assert role='live' at write time so a row that
    -- was already demoted / never-live between the monitor read and here is a
    -- 0-row UPDATE (reported skipped), never a forced write. Reset the evidence
    -- epoch so a re-verify ('verifying' target) accumulates FRESH live evidence.
    UPDATE live_strategies
       SET role = 'bench',
           is_enabled = FALSE,
           execution_status = p_target_status,
           execution_evidence_reset_at = NOW(),
           l3_demoted_at = NOW(),
           l3_demote_reason = v_full_reason,
           updated_at = NOW()
     WHERE live_strategies.id = p_id
       AND live_strategies.role = 'live'
       -- #83 defense-in-depth (Forge): re-assert "no open position" INSIDE the UPDATE
       -- predicate, matching the canonical sibling begin_grandfather_verification(). The
       -- pre-check above already DEFERS an open-position seat under the shared lock, so this
       -- is belt-and-suspenders — but it makes the UPDATE itself refuse to disable a seat
       -- that holds an open position, identical to the established #521/#83 guard pattern.
       AND NOT EXISTS (
             SELECT 1 FROM live_positions lp
              WHERE lp.live_strategy_id = p_id
                AND lp.closed_at IS NULL
           );

    IF FOUND THEN
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count, t2_count, matched_trades, coverage, reason)
        VALUES (p_id, v_winner, COALESCE(p_verdict, p_target_status), 'demoted',
                p_t0, p_t1, p_t2, p_matched, p_coverage,
                format('demoted to %s: %s', p_target_status, v_full_reason));
        id := p_id; demoted := TRUE;
        reason := format('demoted to %s', p_target_status);
        RETURN NEXT;
    ELSE
        -- Concurrently-already-demoted / non-live seat: durable audit row so the
        -- "one row per monitor decision" posture holds for this branch too (Forge LOW).
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count, t2_count, matched_trades, coverage, reason)
        VALUES (p_id, v_winner, COALESCE(p_verdict, p_target_status), 'skipped',
                p_t0, p_t1, p_t2, p_matched, p_coverage,
                format('skipped: seat not role=live (or open position) at write time; %s', v_full_reason));
        id := p_id; demoted := FALSE;
        reason := 'skipped: seat not role=live at write time (changed concurrently)';
        RETURN NEXT;
    END IF;
    RETURN;
END;
$$ LANGUAGE plpgsql;

-- ─────────────────────────────────────────────────────────────────────────
-- 5. Verify — STRUCTURAL self-check (no business-row writes). RAISEs on bad install.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    n_cfg_cols  INTEGER;
    n_ls_cols   INTEGER;
    has_table   BOOLEAN;
    has_check   BOOLEAN;
    fn_src      TEXT;
BEGIN
    SELECT COUNT(*) INTO n_cfg_cols FROM information_schema.columns
     WHERE table_name='ft_pipeline_config'
       AND column_name IN ('l3_monitor_autodemote_enabled','l3_fleet_match_rate_sla','l2_gate_tighten_multiplier');
    IF n_cfg_cols <> 3 THEN
        RAISE EXCEPTION '#725 migration FAILED — expected 3 ft_pipeline_config monitor columns, found %', n_cfg_cols;
    END IF;

    SELECT COUNT(*) INTO n_ls_cols FROM information_schema.columns
     WHERE table_name='live_strategies' AND column_name IN ('l3_demoted_at','l3_demote_reason');
    IF n_ls_cols <> 2 THEN
        RAISE EXCEPTION '#725 migration FAILED — expected 2 live_strategies demotion columns, found %', n_ls_cols;
    END IF;

    SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_name='l3_fidelity_events') INTO has_table;
    IF NOT has_table THEN
        RAISE EXCEPTION '#725 migration FAILED — l3_fidelity_events table missing';
    END IF;

    SELECT EXISTS(
        SELECT 1 FROM pg_constraint
         WHERE conrelid='l3_fidelity_events'::regclass AND contype='c'
           AND pg_get_constraintdef(oid) LIKE '%deferred_open_position%'
    ) INTO has_check;
    IF NOT has_check THEN
        RAISE EXCEPTION '#725 migration FAILED — l3_fidelity_events action CHECK constraint missing/incomplete';
    END IF;

    SELECT pg_get_functiondef('demote_live_strategy(integer,text,text,text,integer,integer,integer,integer,numeric,text)'::regprocedure)
      INTO fn_src;
    IF fn_src NOT LIKE '%pg_advisory_xact_lock(1163218053)%' THEN
        RAISE EXCEPTION '#725 migration FAILED — demote_live_strategy missing shared advisory lock 1163218053';
    END IF;
    IF fn_src NOT LIKE '%closed_at IS NULL%' THEN
        RAISE EXCEPTION '#725 migration FAILED — demote_live_strategy missing #83 open-position guard';
    END IF;

    RAISE NOTICE '#725 migration OK — 3 cfg cols, 2 ls cols, l3_fidelity_events + CHECK, demote_live_strategy (locked + open-position guard)';
END $$;

COMMIT;
