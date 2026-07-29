-- ═══════════════════════════════════════════════════════════════════════════
-- migrate_2026-07-29_winner_assignment_eligibility.sql  (#1325)
-- ═══════════════════════════════════════════════════════════════════════════
-- Separate "stop giving this strategy NEW accounts" from "rip it off the account
-- it is already on."
--
-- WHY THIS EXISTS
-- ---------------
-- On 2026-07-28 winner_reeval found hard degradation on the winner behind seat 731
-- and disabled it via demote_live_strategy(). The executor dropped the seat
-- (strategy_change_detected: removed=[731]) and Apex eval APEX2573690000058 has sat
-- with ZERO enabled seats since — a paid account burning its evaluation clock while
-- flat, with no signal that a replacement was needed.
--
-- Removing a live strategy from a funded/eval account is the MORE expensive action.
-- The account keeps costing money either way; a degraded strategy still trading is
-- recoverable, an idle paid account is pure burn.
--
-- OPERATOR DIRECTIVE (2026-07-29, issue #1325)
-- --------------------------------------------
--   "No, a hard degradation on a live money account should not auto-remove.
--    It should notify me and let me decide."
--
-- So hard degradation now: records the verdict, marks the winner INELIGIBLE FOR
-- ASSIGNMENT TO NEW ACCOUNTS, leaves the existing seat enabled and trading, and
-- notifies the operator. There is no auto-removal path on a money seat under any
-- threshold. Force-removal remains available as an explicit manual action — this
-- changes the DEFAULT, not the capability.
--
-- WHAT THIS ADDS
-- --------------
--   1. winners.assignment_eligible (+ reason, + timestamp) — the flag every
--      new-assignment path consults. DEFAULT TRUE, so applying this migration
--      changes NOTHING on its own; the flag only bites once winner_reeval sets it.
--   2. 'assignment_blocked' added to the l3_fidelity_events action CHECK — the
--      durable audit row for "degraded, seat KEPT, assignment blocked". Without
--      widening the closed set first, the write would fail the constraint.
--   3. mark_winner_assignment_ineligible() — the single writer. Idempotent, and
--      it deliberately does NOT touch live_strategies. That is the whole point:
--      the primitive that blocks assignment must be structurally incapable of
--      disabling a seat, so a future caller cannot re-introduce the #1325 bug by
--      passing the wrong argument.
--
-- Wrapped in BEGIN;/COMMIT; so a failed verify rolls the whole apply back.
-- ═══════════════════════════════════════════════════════════════════════════

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. The assignment-eligibility flag on winners.
-- ─────────────────────────────────────────────────────────────────────────
ALTER TABLE winners
    ADD COLUMN IF NOT EXISTS assignment_eligible          BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN IF NOT EXISTS assignment_ineligible_reason TEXT,
    ADD COLUMN IF NOT EXISTS assignment_ineligible_at     TIMESTAMPTZ;

COMMENT ON COLUMN winners.assignment_eligible IS
  'FALSE = do not assign this winner to any NEW account (#1325). Consulted by bench '
  'enrollment, bench->live promotion, auto-bump, and FindStrategy. Says NOTHING about '
  'seats the winner already occupies — a hard-degraded winner keeps trading where it '
  'already is until the operator decides otherwise. DEFAULT TRUE.';

COMMENT ON COLUMN winners.assignment_ineligible_reason IS
  'Why assignment_eligible went FALSE (degradation verdict text + actor). NULL while eligible.';

-- Partial index: the hot read is "eligible candidates", and the ineligible set is
-- expected to stay small, so index the exceptions.
CREATE INDEX IF NOT EXISTS idx_winners_assignment_ineligible
    ON winners (id) WHERE assignment_eligible = FALSE;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Widen the l3_fidelity_events action closed set.
-- ─────────────────────────────────────────────────────────────────────────
-- 'assignment_blocked' = "hard degradation observed, seat deliberately KEPT, winner
-- barred from new accounts." Distinct from 'demoted' (seat disabled) and from
-- 'deferred_open_position' (seat kept only because #83 blocked the write). The
-- distinction matters: 'deferred' means "we still intend to remove it", while
-- 'assignment_blocked' means "we intend to leave it".
ALTER TABLE l3_fidelity_events DROP CONSTRAINT IF EXISTS l3_fidelity_events_action_check;
ALTER TABLE l3_fidelity_events ADD CONSTRAINT l3_fidelity_events_action_check
    CHECK (action::text = ANY (ARRAY[
        'observed'::character varying::text,
        'demoted'::character varying::text,
        'deferred_open_position'::character varying::text,
        'skipped'::character varying::text,
        'healthy'::character varying::text,
        'sla_breach'::character varying::text,
        'config_error'::character varying::text,
        'assignment_blocked'::character varying::text
    ]));

-- ─────────────────────────────────────────────────────────────────────────
-- 3. mark_winner_assignment_ineligible() — the single writer.
-- ─────────────────────────────────────────────────────────────────────────
-- Returns (winner_id, newly_blocked, reason). newly_blocked=FALSE means the winner
-- was ALREADY ineligible (a repeat degradation verdict on a subsequent nightly run),
-- which callers use to avoid re-notifying the operator every single night.
--
-- Takes the SAME advisory lock as demote_live_strategy() so an eligibility write and
-- a seat write cannot interleave.
--
-- NOTE the absence of any UPDATE against live_strategies. That is deliberate and
-- load-bearing, not an oversight — see the header.
CREATE OR REPLACE FUNCTION mark_winner_assignment_ineligible(
    p_winner_id UUID,
    p_reason    TEXT,
    p_actor     TEXT DEFAULT NULL
) RETURNS TABLE(winner_id UUID, newly_blocked BOOLEAN, reason TEXT) AS $$
DECLARE
    v_was_eligible BOOLEAN;
    v_full_reason  TEXT;
    v_seats        INTEGER;
BEGIN
    IF p_winner_id IS NULL THEN
        RAISE EXCEPTION 'mark_winner_assignment_ineligible: refused — p_winner_id is required';
    END IF;

    v_full_reason := COALESCE(NULLIF(btrim(p_reason), ''), 'hard degradation')
                     || COALESCE(' by ' || NULLIF(p_actor, ''), '');

    PERFORM pg_advisory_xact_lock(1163218053);   -- same key as demote_live_strategy()

    SELECT w.assignment_eligible INTO v_was_eligible
      FROM winners w WHERE w.id = p_winner_id FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'mark_winner_assignment_ineligible: winner % not found', p_winner_id;
    END IF;

    UPDATE winners
       SET assignment_eligible          = FALSE,
           assignment_ineligible_reason = v_full_reason,
           assignment_ineligible_at     = COALESCE(assignment_ineligible_at, now())
     WHERE id = p_winner_id;

    -- Count the seats we are deliberately LEAVING ALONE, so the audit row records
    -- what was preserved rather than only what was blocked.
    SELECT COUNT(*) INTO v_seats
      FROM live_strategies ls
     WHERE ls.winner_id = p_winner_id AND ls.is_enabled = TRUE;

    IF COALESCE(v_was_eligible, TRUE) THEN
        INSERT INTO l3_fidelity_events (live_strategy_id, winner_id, verdict, action, reason)
        VALUES (NULL, p_winner_id, 'hard_degradation', 'assignment_blocked',
                format('assignment blocked (%s enabled seat(s) KEPT — no auto-removal on a money seat, #1325); %s',
                       v_seats, v_full_reason));
        winner_id := p_winner_id; newly_blocked := TRUE;
        reason := format('assignment blocked; %s seat(s) left enabled', v_seats);
        RETURN NEXT;
    ELSE
        winner_id := p_winner_id; newly_blocked := FALSE;
        reason := 'already ineligible (no re-notify)';
        RETURN NEXT;
    END IF;
    RETURN;
END;
$$ LANGUAGE plpgsql;

COMMENT ON FUNCTION mark_winner_assignment_ineligible(UUID, TEXT, TEXT) IS
  'Bar a winner from NEW account assignment (#1325) WITHOUT touching any seat it '
  'already occupies. newly_blocked=FALSE => already ineligible, skip re-notifying.';

-- ─────────────────────────────────────────────────────────────────────────
-- 4. Restore eligibility — the explicit operator path back.
-- ─────────────────────────────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION restore_winner_assignment_eligibility(
    p_winner_id UUID,
    p_actor     TEXT DEFAULT NULL
) RETURNS TABLE(winner_id UUID, restored BOOLEAN) AS $$
BEGIN
    IF p_winner_id IS NULL THEN
        RAISE EXCEPTION 'restore_winner_assignment_eligibility: refused — p_winner_id is required';
    END IF;
    PERFORM pg_advisory_xact_lock(1163218053);

    UPDATE winners
       SET assignment_eligible          = TRUE,
           assignment_ineligible_reason = NULL,
           assignment_ineligible_at     = NULL
     WHERE id = p_winner_id AND assignment_eligible = FALSE;

    IF FOUND THEN
        INSERT INTO l3_fidelity_events (live_strategy_id, winner_id, verdict, action, reason)
        VALUES (NULL, p_winner_id, 'operator_restore', 'observed',
                format('assignment eligibility RESTORED%s', COALESCE(' by ' || NULLIF(p_actor,''), '')));
        winner_id := p_winner_id; restored := TRUE;
    ELSE
        winner_id := p_winner_id; restored := FALSE;
    END IF;
    RETURN NEXT;
    RETURN;
END;
$$ LANGUAGE plpgsql;

-- ─────────────────────────────────────────────────────────────────────────
-- 5. Verify — STRUCTURAL + BEHAVIORAL. RAISEs on a bad install.
-- ─────────────────────────────────────────────────────────────────────────
-- Behavioral, not presence-only: the load-bearing property is "marks ineligible
-- AND LEAVES THE SEAT ENABLED". A presence check would pass on a function that
-- disabled the seat, which is exactly the bug being fixed.
DO $$
DECLARE
    n_col        INTEGER;
    v_win        UUID;
    v_seat_before BOOLEAN;
    v_seat_after  BOOLEAN;
    v_elig       BOOLEAN;
    v_blocked    BOOLEAN;
    v_again      BOOLEAN;
BEGIN
    SELECT COUNT(*) INTO n_col FROM information_schema.columns
     WHERE table_name = 'winners'
       AND column_name IN ('assignment_eligible','assignment_ineligible_reason','assignment_ineligible_at');
    IF n_col <> 3 THEN
        RAISE EXCEPTION 'verify: expected 3 winners assignment-eligibility columns, found %', n_col;
    END IF;

    -- The action literal must be accepted by the widened CHECK.
    BEGIN
        INSERT INTO l3_fidelity_events (live_strategy_id, winner_id, verdict, action, reason)
        VALUES (NULL, NULL, 'verify', 'assignment_blocked', 'migration self-test');
        DELETE FROM l3_fidelity_events WHERE reason = 'migration self-test';
    EXCEPTION WHEN check_violation THEN
        RAISE EXCEPTION 'verify: l3_fidelity_events CHECK still rejects action=assignment_blocked';
    END;

    -- BEHAVIOR: pick any winner that has an ENABLED seat and prove the seat survives.
    SELECT ls.winner_id INTO v_win
      FROM live_strategies ls
     WHERE ls.is_enabled = TRUE AND ls.winner_id IS NOT NULL
     LIMIT 1;

    IF v_win IS NOT NULL THEN
        SELECT bool_or(is_enabled) INTO v_seat_before
          FROM live_strategies WHERE winner_id = v_win;

        SELECT m.newly_blocked INTO v_blocked
          FROM mark_winner_assignment_ineligible(v_win, 'migration self-test', 'verify') m;

        SELECT bool_or(is_enabled) INTO v_seat_after
          FROM live_strategies WHERE winner_id = v_win;
        SELECT assignment_eligible INTO v_elig FROM winners WHERE id = v_win;

        IF v_elig IS NOT FALSE THEN
            RAISE EXCEPTION 'verify: winner % still assignment_eligible after marking', v_win;
        END IF;
        IF v_seat_before IS TRUE AND v_seat_after IS NOT TRUE THEN
            RAISE EXCEPTION
              'verify: marking ineligible DISABLED a seat on winner % — that is the #1325 bug', v_win;
        END IF;

        -- Idempotence: a second call must not re-notify.
        SELECT m.newly_blocked INTO v_again
          FROM mark_winner_assignment_ineligible(v_win, 'migration self-test', 'verify') m;
        IF v_again IS NOT FALSE THEN
            RAISE EXCEPTION 'verify: repeat mark reported newly_blocked=TRUE (would re-notify nightly)';
        END IF;

        -- Undo the self-test so the migration leaves no business-state change.
        PERFORM restore_winner_assignment_eligibility(v_win, 'verify');
        DELETE FROM l3_fidelity_events WHERE reason LIKE '%migration self-test%';
        IF (SELECT assignment_eligible FROM winners WHERE id = v_win) IS NOT TRUE THEN
            RAISE EXCEPTION 'verify: failed to restore winner % after self-test', v_win;
        END IF;
        RAISE NOTICE 'verify: behavioral self-test passed on winner % (seat preserved)', v_win;
    ELSE
        RAISE NOTICE 'verify: no enabled seat available to behavior-test (structural checks passed)';
    END IF;

    RAISE NOTICE 'verify: winner assignment-eligibility install OK';
END $$;

COMMIT;
