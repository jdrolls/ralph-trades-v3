-- migrate_2026-07-31_money_seat_demote_guard.sql — #1377
--
-- Automation must never remove a strategy from a live-money account.
--
-- #1325 established that directive and implemented it in the winner_reeval CALLER
-- (_auto_disable_winner() splits money seats from sim seats). The primitive it calls,
-- demote_live_strategy(), was left able to disable anything. On 2026-07-30 20:08 the L3
-- fidelity monitor — a SECOND, independent caller (scripts/execution_verify.py) — used
-- that primitive to strip two seats off real prop accounts one second apart:
--
--     ls 407  SimCT-Tradeify-1  ORB MNQ         entry drift -19.00t
--     ls 596  SimCT-Bulenox-2   Stoch Pop MNQ   entry drift -10.36t
--
-- Bulenox was left with zero live seats. #1325's own design notes state the principle
-- this migration finally applies:
--
--     "mark_winner_assignment_ineligible() deliberately contains NO UPDATE live_strategies
--      — the primitive that blocks assignment is structurally INCAPABLE of removing a seat,
--      so a future caller can't reintroduce the bug by passing the wrong argument."
--
-- The guard therefore goes in the PRIMITIVE, not in each caller. Every current and future
-- caller inherits it.
--
-- SECOND DEFECT fixed here: #1325's money-seat status list never matched the schema.
--     MONEY_ACCOUNT_STATUSES = ("eval","funded","active","passed","pending_payout")
-- The real prop_farm_accounts_status_check values are
--     eval, eval_passed, pa_pending, pa_active, funded, blown, payout_received, closed
-- so only 'eval' and 'funded' ever matched. 'active'/'passed'/'pending_payout' are
-- near-misses for pa_active/eval_passed/payout_received and matched NOTHING; 'pa_pending'
-- was never listed. The only two pa_active rows in prod are both Bulenox PA accounts —
-- i.e. #1325 protected evals and never protected the funded accounts. The canonical list
-- now lives in money_account_statuses() below and is pinned to the CHECK constraint by
-- the verify block, so a newly added status cannot silently fall through as "not money".
--
-- Structure mirrors the established #83 open-position guard in the same function:
-- a pre-check that DEFERS with a durable audit row, plus defence-in-depth in the UPDATE
-- predicate so the write itself refuses.
--
-- Force-removal stays available to the operator via direct SQL. This changes the DEFAULT,
-- not the capability.

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. l3_fidelity_events.action is a CLOSED-SET CHECK. The new value must be
--    admitted BEFORE anything writes it (same trap as #1214 / #1325).
-- ─────────────────────────────────────────────────────────────────────────
ALTER TABLE l3_fidelity_events DROP CONSTRAINT IF EXISTS l3_fidelity_events_action_check;
ALTER TABLE l3_fidelity_events ADD CONSTRAINT l3_fidelity_events_action_check
    CHECK (action::text = ANY (ARRAY[
        'observed', 'demoted', 'deferred_open_position', 'skipped', 'healthy',
        'sla_breach', 'config_error', 'assignment_blocked',
        'deferred_money_seat'          -- #1377
    ]::text[]));

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Canonical money-account status list + seat classifier.
--
--    NON-TERMINAL (money): the account costs real money and is currently counting —
--    an eval burning its clock, an eval that passed and is awaiting activation, a
--    pending or active PA, a funded account, or one that has taken a payout and is
--    still trading. A seat on one of these is NEVER auto-removed.
--
--    TERMINAL: blown, closed. Nothing is being burned, so legacy cleanup still applies.
--
--    Kept as a function (not a constant in N call sites) so Python, the guard, and the
--    tests all read ONE definition.
-- ─────────────────────────────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION money_account_statuses() RETURNS TEXT[] AS $$
    SELECT ARRAY[
        'eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'payout_received'
    ]::TEXT[];
$$ LANGUAGE sql IMMUTABLE;

COMMENT ON FUNCTION money_account_statuses() IS
    '#1377: non-terminal prop_farm_accounts.status values. A live_strategies row whose '
    'sim_account maps to any of these is a MONEY SEAT and must never be auto-disabled. '
    'Terminal statuses (blown, closed) are deliberately excluded. Pinned to '
    'prop_farm_accounts_status_check by the migration verify block — adding a status to '
    'the CHECK without classifying it here fails the migration.';

-- Firm attribution goes through prop_farm_accounts.sim_account_id = live_strategies.sim_account_id
-- — NOT prop_farm_accounts.id, which is a different id space and would mis-attribute on a
-- coincidental collision (canonical chain, see firm_instrument_matrix._run_audit_cli).
--
-- A sim_account can carry MORE THAN ONE prop_farm_accounts row (an old blown account and the
-- current eval share it). ANY non-terminal row makes the seat a money seat — the safe direction,
-- since guessing wrong here strands a paid account, the exact failure this exists to stop.
CREATE OR REPLACE FUNCTION is_money_seat(p_id INTEGER) RETURNS BOOLEAN AS $$
    SELECT EXISTS (
        SELECT 1
          FROM live_strategies ls
          JOIN prop_farm_accounts pf ON pf.sim_account_id = ls.sim_account_id
         WHERE ls.id = p_id
           AND pf.status = ANY (money_account_statuses())
    );
$$ LANGUAGE sql STABLE;

COMMENT ON FUNCTION is_money_seat(INTEGER) IS
    '#1377: TRUE when this seat sits on a non-terminal (money) prop account. Consulted by '
    'demote_live_strategy() to refuse auto-removal. NULL-safe: an unknown seat id returns FALSE.';

-- ─────────────────────────────────────────────────────────────────────────
-- 3. demote_live_strategy() — money-seat guard added to the #83 structure.
--    Signature unchanged, so CREATE OR REPLACE is in-place and every existing
--    caller keeps working.
-- ─────────────────────────────────────────────────────────────────────────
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
    v_money    BOOLEAN;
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

    -- #1377: refuse to demote a seat on a live-money prop account. Checked under the SAME
    -- advisory lock as the open-position guard, so an account transitioning status
    -- concurrently cannot slip a demote through between the read and the write.
    --
    -- This is the operator directive from #1325, applied at the primitive so that a caller
    -- (the L3 monitor did exactly this on 2026-07-30) cannot bypass it by not knowing about it.
    -- The verdict is still RECORDED — only the removal is refused. The seat keeps trading and
    -- the operator decides whether to replace it.
    v_money := is_money_seat(p_id);

    IF v_money THEN
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count, t2_count, matched_trades, coverage, reason)
        VALUES (p_id, v_winner, COALESCE(p_verdict, p_target_status), 'deferred_money_seat',
                p_t0, p_t1, p_t2, p_matched, p_coverage,
                format('deferred: seat is on a live-money prop account — not disabling (#1377 operator directive); verdict recorded, seat left trading; %s', v_full_reason));
        id := p_id; demoted := FALSE;
        reason := 'deferred: live-money seat — automation may not remove a strategy from a paid account (#1377)';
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
           )
       -- #1377 defense-in-depth: same posture for the money-seat guard. The pre-check above
       -- already returned, so reaching here with a money seat is impossible today — this makes
       -- the UPDATE itself structurally incapable of disabling one, which is the property that
       -- survives a future edit to the branch above.
       AND NOT is_money_seat(p_id);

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
-- 4. Verify — STRUCTURAL checks plus a BEHAVIOURAL probe.
--
--    A presence-only check would pass against the very implementation being fixed, so the
--    probe below calls the real function on a real money seat and asserts it was NOT
--    demoted. The probe runs inside a plpgsql BEGIN/EXCEPTION block, which opens an
--    implicit subtransaction — raising 'rollback_probe' at the end discards every ROW the
--    probe wrote.
--
--    Precisely: table rows are rolled back; the l3_fidelity_events BIGSERIAL sequence is
--    NOT, because nextval() is non-transactional in PostgreSQL by design. The probe
--    therefore leaves a one-value gap in that sequence per migration apply and nothing
--    else. That is cosmetic — the column is a surrogate key with no ordering contract
--    beyond monotonicity, which a gap preserves.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    has_check    BOOLEAN;
    fn_src       TEXT;
    check_def    TEXT;
    v_all_statuses TEXT[];
    v_unclassified TEXT;
    v_seat       INTEGER;
    v_demoted    BOOLEAN;
    v_enabled_before BOOLEAN;
    v_enabled_after  BOOLEAN;
BEGIN
    -- 4a. The new action value is admitted by the CHECK.
    SELECT EXISTS(
        SELECT 1 FROM pg_constraint
         WHERE conrelid='l3_fidelity_events'::regclass AND contype='c'
           AND pg_get_constraintdef(oid) LIKE '%deferred_money_seat%'
    ) INTO has_check;
    IF NOT has_check THEN
        RAISE EXCEPTION '#1377 migration FAILED — l3_fidelity_events action CHECK missing deferred_money_seat';
    END IF;

    -- 4b. The guard is actually in the function body (both the pre-check and the
    --     defence-in-depth predicate), and the #83 guard was not lost in the rewrite.
    SELECT pg_get_functiondef('demote_live_strategy(integer,text,text,text,integer,integer,integer,integer,numeric,text)'::regprocedure)
      INTO fn_src;
    IF fn_src NOT LIKE '%pg_advisory_xact_lock(1163218053)%' THEN
        RAISE EXCEPTION '#1377 migration FAILED — demote_live_strategy lost the shared advisory lock 1163218053';
    END IF;
    IF fn_src NOT LIKE '%closed_at IS NULL%' THEN
        RAISE EXCEPTION '#1377 migration FAILED — demote_live_strategy lost the #83 open-position guard';
    END IF;
    IF fn_src NOT LIKE '%deferred_money_seat%' THEN
        RAISE EXCEPTION '#1377 migration FAILED — demote_live_strategy missing the money-seat pre-check';
    END IF;
    IF fn_src NOT LIKE '%AND NOT is_money_seat(p_id)%' THEN
        RAISE EXCEPTION '#1377 migration FAILED — demote_live_strategy missing the money-seat UPDATE predicate';
    END IF;

    -- 4c. EVERY prop_farm_accounts status is explicitly classified. This is the assertion
    --     that would have caught #1325's typo'd list: any CHECK value that is neither in
    --     money_account_statuses() nor a known terminal status fails the migration.
    SELECT pg_get_constraintdef(oid) INTO check_def
      FROM pg_constraint
     WHERE conrelid='prop_farm_accounts'::regclass
       AND conname='prop_farm_accounts_status_check';
    IF check_def IS NULL THEN
        RAISE EXCEPTION '#1377 migration FAILED — prop_farm_accounts_status_check not found';
    END IF;

    -- Extract EVERY quoted literal, not just ones matching a specific cast/charset. The
    -- earlier form matched only '<lower_snake>'::character varying, which had two vacuous-pass
    -- holes (cross-vendor audit, #1377): a CHECK rendered with a different cast (e.g. ::text)
    -- or a status containing a digit or hyphen extracts NOTHING, and string_agg over zero rows
    -- returns NULL — which the IS NOT NULL test below reads as "all classified". Matching any
    -- quoted literal over-extracts if anything, and over-extraction fails CLOSED (more values
    -- must be classified), which is the safe direction for a money gate.
    SELECT array_agg(DISTINCT m[1]) INTO v_all_statuses
      FROM regexp_matches(check_def, '''([^'']+)''', 'g') AS m;

    -- Fail closed on a parse that produced nothing (or implausibly little): a silent
    -- extraction failure must NOT be reported as a clean classification.
    IF v_all_statuses IS NULL OR COALESCE(array_length(v_all_statuses, 1), 0) < 2 THEN
        RAISE EXCEPTION
            '#1377 migration FAILED — could not parse status values out of prop_farm_accounts_status_check (extracted %). The constraint rendering changed; fix this parser rather than letting the check pass vacuously. Definition was: %',
            COALESCE(array_length(v_all_statuses, 1), 0), check_def;
    END IF;

    -- Anchor assertion: the two values this guard demonstrably depends on must be present.
    -- If a future rendering change garbles extraction into plausible-but-wrong tokens, this
    -- catches it where a pure count check would not.
    IF NOT ('eval' = ANY(v_all_statuses) AND 'pa_active' = ANY(v_all_statuses)) THEN
        RAISE EXCEPTION
            '#1377 migration FAILED — parsed status set is missing expected anchors eval/pa_active (got %). Parser is out of sync with the constraint.',
            v_all_statuses;
    END IF;

    SELECT string_agg(s, ', ') INTO v_unclassified
      FROM unnest(v_all_statuses) AS s
     WHERE s <> ALL (money_account_statuses())
       AND s <> ALL (ARRAY['blown','closed']::TEXT[]);

    IF v_unclassified IS NOT NULL THEN
        RAISE EXCEPTION
            '#1377 migration FAILED — prop_farm_accounts status value(s) not classified as money or terminal: %. Add them to money_account_statuses() (or to the terminal list here) before proceeding — an unclassified status silently reads as "not money" and strands a paid account.',
            v_unclassified;
    END IF;

    -- 4d. BEHAVIOURAL probe against a real money seat, fully rolled back.
    SELECT ls.id INTO v_seat
      FROM live_strategies ls
     WHERE ls.role = 'live' AND is_money_seat(ls.id)
       AND NOT EXISTS (SELECT 1 FROM live_positions lp
                        WHERE lp.live_strategy_id = ls.id AND lp.closed_at IS NULL)
     ORDER BY ls.id
     LIMIT 1;

    IF v_seat IS NULL THEN
        RAISE NOTICE '#1377 verify — no role=live money seat available to probe; structural checks passed';
    ELSE
        BEGIN
            SELECT is_enabled INTO v_enabled_before FROM live_strategies WHERE id = v_seat;

            SELECT d.demoted INTO v_demoted
              FROM demote_live_strategy(v_seat, 'verifying', 'exec_failed',
                                        '#1377 migration behavioural probe', NULL, NULL, NULL,
                                        NULL, NULL, 'migration_verify') AS d;

            SELECT is_enabled INTO v_enabled_after FROM live_strategies WHERE id = v_seat;

            IF v_demoted THEN
                RAISE EXCEPTION '#1377 GUARD FAILED — demote_live_strategy demoted money seat %', v_seat;
            END IF;
            IF v_enabled_after IS DISTINCT FROM v_enabled_before THEN
                RAISE EXCEPTION '#1377 GUARD FAILED — money seat % had is_enabled mutated (% -> %)',
                    v_seat, v_enabled_before, v_enabled_after;
            END IF;

            RAISE EXCEPTION 'rollback_probe';
        EXCEPTION WHEN OTHERS THEN
            IF SQLERRM <> 'rollback_probe' THEN
                RAISE;
            END IF;
            RAISE NOTICE '#1377 verify — behavioural probe PASSED on money seat % (refused, nothing mutated, probe rolled back)', v_seat;
        END;
    END IF;

    RAISE NOTICE '#1377 migration OK — money-seat guard live in demote_live_strategy (pre-check + UPDATE predicate), action CHECK extended, all prop_farm_accounts statuses classified';
END $$;

COMMIT;
