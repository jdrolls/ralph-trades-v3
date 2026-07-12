-- ============================================================================
-- #989 Inherited-bench execution-fidelity demotion write-back
-- ============================================================================
-- Adds demote_inherited_bench_strategy(), the missing write-back for inherited
-- role='bench' seats whose execution_status is execution_verified. It mirrors
-- the proven demote_live_strategy() safety structure: mandatory per-seat
-- scoping, shared single-writer advisory lock 1163218053, #83 open-position
-- guard, one atomic guarded UPDATE, and a durable l3_fidelity_events audit row
-- in the SAME transaction.
--
-- SAFETY POSTURE
--   * This migration is a behavioural no-op. Nothing calls the function with
--     write effect until scripts/archetype_verify.py INHERITANCE_ENABLED flips;
--     that master switch remains FALSE in #989 (mirrors #725 observe-only).
--   * The UPDATE re-asserts id, role='bench', and execution_verified eligibility
--     at write time. A second call after demotion is a 0-row idempotent no-op.
--   * The function never changes role or is_enabled. A seat sent to verifying
--     must stay enabled so it can accrue fresh execution-verification evidence.
--   * Lock key 1163218053 is shared with executor position opens, promotion,
--     grandfather verification, and demote_live_strategy. The pre-check plus
--     guarded UPDATE therefore cannot race a concurrent position open.
--   * Reuses l3_fidelity_events and its existing action verbs; no table or CHECK
--     constraint change is needed.
-- ============================================================================

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. demote_inherited_bench_strategy() — inherited bench write-back
-- ─────────────────────────────────────────────────────────────────────────
-- Demotes ONE specifically identified execution_verified bench seat per call.
-- 'quarantined' is the terminal T0-divergence target; 'verifying' resets the
-- evidence epoch and returns a P&L-gap-breached seat to the verification cohort.
CREATE OR REPLACE FUNCTION demote_inherited_bench_strategy(
    p_id            INTEGER,
    p_target_status TEXT,
    p_verdict       TEXT    DEFAULT NULL,
    p_reason        TEXT    DEFAULT NULL,
    p_t0            INTEGER DEFAULT NULL,
    p_pnl_gap       NUMERIC DEFAULT NULL,
    p_actor         TEXT    DEFAULT NULL
) RETURNS TABLE(id INTEGER, demoted BOOLEAN, reason TEXT) AS $$
DECLARE
    v_winner      UUID;
    v_open        INTEGER;
    v_full_reason TEXT;
BEGIN
    -- Mandatory scoping — refuse a null seat or unsupported transition target.
    IF p_id IS NULL THEN
        RAISE EXCEPTION 'demote_inherited_bench_strategy: refused — p_id is required';
    END IF;
    IF p_target_status IS NULL OR p_target_status NOT IN ('verifying','quarantined') THEN
        RAISE EXCEPTION 'demote_inherited_bench_strategy: refused — p_target_status must be one of verifying|quarantined (got %)', p_target_status;
    END IF;

    v_full_reason := COALESCE(p_reason, 'inherited bench fidelity divergence')
                     || format('; pnl_gap=%s', COALESCE(p_pnl_gap::TEXT, 'NULL'))
                     || COALESCE(' by ' || NULLIF(p_actor, ''), '');

    -- SAME xact-scoped single-writer lock as executor position opens and the
    -- canonical promote/demote functions. This closes the #83 TOCTOU window.
    PERFORM pg_advisory_xact_lock(1163218053);

    SELECT winner_id INTO v_winner
      FROM live_strategies
     WHERE live_strategies.id = p_id;

    -- #83: never change verification state while this seat has an open position.
    SELECT COUNT(*) INTO v_open
      FROM live_positions lp
     WHERE lp.live_strategy_id = p_id
       AND lp.closed_at IS NULL;

    IF v_open > 0 THEN
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count,
             t2_count, matched_trades, coverage, reason)
        VALUES
            (p_id, v_winner, COALESCE(p_verdict, p_target_status),
             'deferred_open_position', p_t0, NULL, NULL, NULL, NULL,
             format('deferred: %s open position(s) — verification-state change blocked (#83 orphan guard); %s',
                    v_open, v_full_reason));
        id := p_id;
        demoted := FALSE;
        reason := format('deferred: %s open position(s) — demote skipped to avoid orphaning', v_open);
        RETURN NEXT;
        RETURN;
    END IF;

    -- Atomic guarded write: every eligibility condition is re-asserted in this
    -- single UPDATE. execution_verified is the idempotence guard; role stays
    -- bench and is_enabled is intentionally untouched.
    UPDATE live_strategies
       SET execution_status = p_target_status,
           execution_evidence_reset_at = NOW(),
           l3_demoted_at = NOW(),
           l3_demote_reason = v_full_reason,
           updated_at = NOW()
     WHERE live_strategies.id = p_id
       AND live_strategies.role = 'bench'
       AND live_strategies.execution_status = 'execution_verified'
       AND NOT EXISTS (
             SELECT 1
               FROM live_positions lp
              WHERE lp.live_strategy_id = p_id
                AND lp.closed_at IS NULL
           );

    IF FOUND THEN
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count,
             t2_count, matched_trades, coverage, reason)
        VALUES
            (p_id, v_winner, COALESCE(p_verdict, p_target_status), 'demoted',
             p_t0, NULL, NULL, NULL, NULL,
             format('demoted inherited bench seat to %s: %s', p_target_status, v_full_reason));
        id := p_id;
        demoted := TRUE;
        reason := format('demoted to %s', p_target_status);
        RETURN NEXT;
    ELSE
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count,
             t2_count, matched_trades, coverage, reason)
        VALUES
            (p_id, v_winner, COALESCE(p_verdict, p_target_status), 'skipped',
             p_t0, NULL, NULL, NULL, NULL,
             format('skipped: seat not role=bench execution_verified (or open position) at write time; %s',
                    v_full_reason));
        id := p_id;
        demoted := FALSE;
        reason := 'skipped: seat not role=bench execution_verified at write time';
        RETURN NEXT;
    END IF;
    RETURN;
END;
$$ LANGUAGE plpgsql;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Verify — STRUCTURAL self-check (no business-row writes). RAISEs on bad install.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    fn_src TEXT;
BEGIN
    SELECT pg_get_functiondef('demote_inherited_bench_strategy(integer,text,text,text,integer,numeric,text)'::regprocedure)
      INTO fn_src;
    IF fn_src NOT LIKE '%pg_advisory_xact_lock(1163218053)%' THEN
        RAISE EXCEPTION '#989 migration FAILED — demote_inherited_bench_strategy missing shared advisory lock 1163218053';
    END IF;
    IF fn_src NOT LIKE '%closed_at IS NULL%' THEN
        RAISE EXCEPTION '#989 migration FAILED — demote_inherited_bench_strategy missing #83 open-position guard';
    END IF;
    IF fn_src NOT LIKE '%execution_status = ''execution_verified''%' THEN
        RAISE EXCEPTION '#989 migration FAILED — demote_inherited_bench_strategy missing execution_verified idempotence guard';
    END IF;

    RAISE NOTICE '#989 migration OK — demote_inherited_bench_strategy (scoped + locked + open-position + idempotence guards)';
END $$;

COMMIT;
