-- ════════════════════════════════════════════════════════════════════════════
-- migrate_2026-08-10_1226_real_seat_breaker_guard.sql
--
-- Issue #1226 acceptance criterion 3 — "daily_loss_limit and max_drawdown are
-- non-NULL; the 2026-07-01 audit found 5 of 10 live seats with no working
-- system-side breaker."
--
-- ── What is actually broken (probed live 2026-08-09/10 on ralph-live) ───────
-- The funded Bulenox seat this issue exists to protect is running RIGHT NOW
-- with its real-account drawdown breaker DISARMED:
--
--   live_strategies 913 · SimCT-Bulenox-2 (sim_accounts 34) -> BX-M103090050562
--   (prop_farm_accounts 24, pa_active, $67,203.98) · GC 15m "Thunder Titan-a24f"
--   is_enabled=t, role=live, execution_status=execution_verified,
--   daily_loss_limit=500, max_drawdown=NULL
--
-- engine/src/live/risk.py:417 computes
--     mdd_enabled = max_drawdown is not None and max_drawdown > 0
-- and risk.py:429-435 already SHOUTS about it. The production journal on
-- ralph-live carries the alarm for this exact seat:
--
--   Aug 07 13:31:11 ... ERROR src.live.risk: 🚨 real_account_max_drawdown_disabled:
--     strategy_id=913 — real seat has NULL/0 max_drawdown; real-account breaker
--     DISARMED. Set a max_drawdown for funded/eval seats.
--
-- ── Why an alarm was not enough, and why the guard goes on the TABLE ────────
-- live_strategies_audit row 48681 shows how 913 got there: a direct
-- `psql` INSERT with is_enabled=TRUE, role='live' and both breaker columns
-- left NULL (fail_reason records the operator override). It never went through
-- promote_live_strategy(), so a check added *inside* that function would not
-- have fired — and promote_live_strategy() has no breaker check either, so the
-- sanctioned path is equally open. The only place that covers every writer —
-- the promotion function, a grant, a hand-run UPDATE, a future script — is a
-- BEFORE trigger on live_strategies itself. That is what this migration adds.
--
-- ── Scope: "real seat" is the RUNTIME's definition, not a new one ───────────
-- The guard mirrors, verbatim, the discriminant the executor feeds to
-- RiskManager.can_trade(has_real_account=...) —
-- engine/src/live/executor.py:1595-1602:
--     EXISTS (SELECT 1 FROM prop_farm_accounts pfa_real
--              WHERE pfa_real.sim_account_id = sa.id
--                AND pfa_real.status IN ('eval','eval_passed','pa_pending',
--                                        'pa_active','funded','payout_received'))
-- so exactly the seats whose breaker the runtime considers load-bearing are the
-- seats this guard protects. Today that is 6 of the 125 enabled rows; the other
-- 119 are SimRalph bench/paper seats where NULL means "disabled" BY DESIGN
-- (#565 / PR #582) and must keep passing untouched.
--
-- ── Scope: only the writes that can DISARM a breaker ────────────────────────
-- A BEFORE UPDATE trigger that adjudicated every write would sit in the money
-- path of the executor's per-tick daily_pnl / current_position / updated_at
-- writes. It does not: the guard returns early unless the write is an INSERT of
-- an already-enabled row, a disabled->enabled transition, a role or seat change,
-- or a write that touches daily_loss_limit / max_drawdown themselves. Routine
-- executor bookkeeping on a compliant row never reaches the check.
--
-- ── Known residual, recorded rather than papered over ───────────────────────
-- The trigger is on live_strategies, so it cannot see a seat that becomes
-- "real" the other way round — an enabled paper row whose sim account LATER
-- gains a prop_farm_accounts row. That path is still covered at runtime by the
-- risk.py 🚨 real_account_max_drawdown_disabled alarm quoted above; closing it
-- structurally would mean a second guard on prop_farm_accounts, which is a
-- wider money-path blast radius than this issue justifies.
--
-- ── Value chosen for the repair ─────────────────────────────────────────────
-- max_drawdown 2500 = Bulenox's verified $2,500 trailing drawdown for a $50k
-- account (engine/src/core/firm_configs.py:160-189, whose comment cites this
-- very account BX-M103090050562), and the same value already carried by both
-- sibling Bulenox seats — live_strategies 803 (SimCT-Bulenox-1, #1381) and the
-- superseded 596 granted for this issue on 2026-07-23. It cannot trip on
-- contact: pfa 24 sits at balance 67,203.98 vs high_water_mark 67,213.22, i.e.
-- real_dd = -9.24, three orders of magnitude inside the new -2500 floor.
--
-- contract_size is deliberately NOT touched. AC4 asks that it respect the
-- account's drawdown floor and Bulenox's trailing rules, and at 2 lots it does:
-- 2 <= pa_max_contracts 6, and the winner's fresh-30d max drawdown of $3,712
-- sits inside the $17,104 of headroom to this account's LOCKED liquidation
-- floor ($50,100 — locked because balance long ago passed start+2500+100, per
-- firm_configs.py lock_drawdown_after=100). Re-sizing a live funded seat is an
-- operator trading decision, not a breaker repair.
--
-- ── Idempotence ────────────────────────────────────────────────────────────
-- CREATE OR REPLACE + DROP/CREATE TRIGGER, and a repair UPDATE whose predicate
-- self-excludes once satisfied. Re-running is a no-op with NOTICEs.
-- ════════════════════════════════════════════════════════════════════════════

\set ON_ERROR_STOP on

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 1 — repair the live violator BEFORE the guard exists.
-- ─────────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    c_ls_id       CONSTANT INTEGER := 913;
    c_seat_id     CONSTANT INTEGER := 34;      -- sim_accounts.id = SimCT-Bulenox-2
    c_pfa_id      CONSTANT INTEGER := 24;      -- prop_farm_accounts.id = BX-M103090050562
    c_max_dd      CONSTANT NUMERIC := 2500;    -- bulenox 50k trailing DD (firm_configs.py:164)

    v_seat_name   TEXT;
    v_pfa_name    TEXT;
    v_pfa_status  TEXT;
    v_pfa_size    INTEGER;
    v_enabled     BOOLEAN;
    v_role        TEXT;
    v_seat_of_ls  INTEGER;
    v_mdd         NUMERIC;
    v_dll         NUMERIC;
    v_open_pos    INTEGER;
    v_updated     INTEGER;
BEGIN
    -- Identity: refuse to touch a stranger's row if any of the ids have drifted.
    SELECT sa.name INTO v_seat_name FROM sim_accounts sa WHERE sa.id = c_seat_id;
    IF v_seat_name IS DISTINCT FROM 'SimCT-Bulenox-2' THEN
        RAISE EXCEPTION '#1226 repair refused — sim_accounts.id=% is % (expected SimCT-Bulenox-2)',
            c_seat_id, COALESCE(v_seat_name, '<missing>');
    END IF;

    SELECT pfa.account_name, pfa.status, pfa.account_size
      INTO v_pfa_name, v_pfa_status, v_pfa_size
      FROM prop_farm_accounts pfa
     WHERE pfa.id = c_pfa_id AND pfa.sim_account_id = c_seat_id;
    IF v_pfa_name IS DISTINCT FROM 'BX-M103090050562' THEN
        RAISE EXCEPTION '#1226 repair refused — prop_farm_accounts.id=% on seat % is % (expected BX-M103090050562)',
            c_pfa_id, c_seat_id, COALESCE(v_pfa_name, '<missing>');
    END IF;
    IF v_pfa_status IS DISTINCT FROM 'pa_active' THEN
        RAISE EXCEPTION '#1226 repair refused — pfa % status is % (expected pa_active)', c_pfa_id, v_pfa_status;
    END IF;
    IF v_pfa_size IS DISTINCT FROM 50000 THEN
        RAISE EXCEPTION '#1226 repair refused — pfa % account_size is % (expected 50000; the 2500 trailing DD is the 50k figure)',
            c_pfa_id, COALESCE(v_pfa_size, -1);
    END IF;

    SELECT ls.is_enabled, ls.role, ls.sim_account_id, ls.max_drawdown, ls.daily_loss_limit
      INTO v_enabled, v_role, v_seat_of_ls, v_mdd, v_dll
      FROM live_strategies ls WHERE ls.id = c_ls_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION '#1226 repair refused — live_strategies.id=% does not exist', c_ls_id;
    END IF;
    IF v_seat_of_ls IS DISTINCT FROM c_seat_id THEN
        RAISE EXCEPTION '#1226 repair refused — live_strategies.id=% is on seat % (expected %)',
            c_ls_id, v_seat_of_ls, c_seat_id;
    END IF;

    IF v_mdd IS NOT NULL AND v_mdd > 0 THEN
        RAISE NOTICE '#1226 repair: live_strategies.id=% already carries max_drawdown=% — no-op.', c_ls_id, v_mdd;
    ELSE
        -- Re-sizing/limit changes on a seat holding an open position would move the
        -- breaker under a live trade. Refuse rather than do that.
        SELECT COUNT(*) INTO v_open_pos
          FROM live_positions lp WHERE lp.live_strategy_id = c_ls_id AND lp.closed_at IS NULL;
        IF v_open_pos > 0 THEN
            RAISE EXCEPTION '#1226 repair refused — live_strategies.id=% holds % open live_positions row(s); arm the breaker while flat.',
                c_ls_id, v_open_pos;
        END IF;

        UPDATE live_strategies
           SET max_drawdown = c_max_dd, updated_at = NOW()
         WHERE id = c_ls_id
           AND (max_drawdown IS NULL OR max_drawdown <= 0);
        GET DIAGNOSTICS v_updated = ROW_COUNT;
        IF v_updated <> 1 THEN
            RAISE EXCEPTION '#1226 repair FAILED — expected to arm exactly 1 row, updated %', v_updated;
        END IF;
        RAISE NOTICE '#1226 repair: armed live_strategies.id=% with max_drawdown=% (was NULL/0; dll=%)',
            c_ls_id, c_max_dd, COALESCE(v_dll::text, 'NULL');
    END IF;
END $$;

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 2 — no OTHER enabled real seat may be left disarmed. Installing a guard
-- over an unrepaired money seat would only hide it until its next breaker write.
-- ─────────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    v_offenders TEXT;
BEGIN
    SELECT string_agg(
               format('ls=%s seat=%s dll=%s maxdd=%s',
                      ls.id, sa.name,
                      COALESCE(ls.daily_loss_limit::text, 'NULL'),
                      COALESCE(ls.max_drawdown::text, 'NULL')),
               '; ' ORDER BY ls.id)
      INTO v_offenders
      FROM live_strategies ls
      JOIN sim_accounts sa ON sa.id = ls.sim_account_id
     WHERE ls.is_enabled
       AND EXISTS (SELECT 1 FROM prop_farm_accounts pfa
                    WHERE pfa.sim_account_id = ls.sim_account_id
                      AND pfa.status IN ('eval','eval_passed','pa_pending',
                                         'pa_active','funded','payout_received'))
       AND (ls.daily_loss_limit IS NULL OR ls.daily_loss_limit <= 0
            OR ls.max_drawdown IS NULL OR ls.max_drawdown <= 0);

    IF v_offenders IS NOT NULL THEN
        RAISE EXCEPTION '#1226 refused — enabled real seat(s) still have no working breaker: %. Arm them (or disable the seat) before installing the guard.',
            v_offenders;
    END IF;
    RAISE NOTICE '#1226 precheck: every enabled real seat carries both breakers.';
END $$;

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 3 — the guard.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION live_strategies_real_seat_breaker_guard_fn()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_relevant  BOOLEAN;
    v_real_seat BOOLEAN;
    v_seat_name TEXT;
BEGIN
    -- A disabled row cannot trade, so it cannot need a breaker.
    IF NOT COALESCE(NEW.is_enabled, FALSE) THEN
        RETURN NEW;
    END IF;

    -- Adjudicate ONLY the writes that can arm/disarm or re-point a live seat.
    -- Everything else — the executor's daily_pnl / current_position / total_pnl /
    -- updated_at bookkeeping on an already-compliant row — passes through
    -- untouched, so this guard is never in the per-tick money path.
    IF TG_OP = 'INSERT' THEN
        v_relevant := TRUE;
    ELSE
        v_relevant := (OLD.is_enabled       IS DISTINCT FROM NEW.is_enabled)
                   OR (OLD.role             IS DISTINCT FROM NEW.role)
                   OR (OLD.sim_account_id   IS DISTINCT FROM NEW.sim_account_id)
                   OR (OLD.daily_loss_limit IS DISTINCT FROM NEW.daily_loss_limit)
                   OR (OLD.max_drawdown     IS DISTINCT FROM NEW.max_drawdown);
    END IF;
    IF NOT v_relevant THEN
        RETURN NEW;
    END IF;

    -- "Real seat" is the executor's own discriminant, copied from
    -- engine/src/live/executor.py:1595-1602 (has_real_prop_account). A bench /
    -- SimRalph seat has no such row → NULL breakers stay legal there (#565).
    SELECT EXISTS (
        SELECT 1 FROM prop_farm_accounts pfa
         WHERE pfa.sim_account_id = NEW.sim_account_id
           AND pfa.status IN ('eval','eval_passed','pa_pending',
                              'pa_active','funded','payout_received')
    ) INTO v_real_seat;
    IF NOT v_real_seat THEN
        RETURN NEW;
    END IF;

    SELECT sa.name INTO v_seat_name FROM sim_accounts sa WHERE sa.id = NEW.sim_account_id;

    IF NEW.max_drawdown IS NULL OR NEW.max_drawdown <= 0 THEN
        RAISE EXCEPTION 'real_seat_breaker_missing: refusing to enable live_strategies.id=% on real seat % (sim_account_id=%) with max_drawdown=% — risk.py treats NULL/0 as DISABLED, so the real-account drawdown breaker would be DISARMED on a funded/eval account. Set max_drawdown to the firm''s trailing drawdown (engine/src/core/firm_configs.py) before enabling. (#1226)',
            COALESCE(NEW.id, -1), COALESCE(v_seat_name, '<unknown>'), NEW.sim_account_id,
            COALESCE(NEW.max_drawdown::text, 'NULL')
            USING ERRCODE = 'check_violation';
    END IF;

    IF NEW.daily_loss_limit IS NULL OR NEW.daily_loss_limit <= 0 THEN
        RAISE EXCEPTION 'real_seat_breaker_missing: refusing to enable live_strategies.id=% on real seat % (sim_account_id=%) with daily_loss_limit=% — risk.py treats NULL/0 as DISABLED, so the seat would have no intraday floor (#829). Set a daily_loss_limit before enabling. (#1226)',
            COALESCE(NEW.id, -1), COALESCE(v_seat_name, '<unknown>'), NEW.sim_account_id,
            COALESCE(NEW.daily_loss_limit::text, 'NULL')
            USING ERRCODE = 'check_violation';
    END IF;

    RETURN NEW;
END;
$$;

COMMENT ON FUNCTION live_strategies_real_seat_breaker_guard_fn() IS
    '#1226: refuses to enable a live_strategies row on a real (prop-account-backed) seat unless both system-side breakers are armed. Mirrors executor.py has_real_prop_account and risk.py mdd_enabled/DLL semantics.';

DROP TRIGGER IF EXISTS trg_live_strategies_real_seat_breaker ON live_strategies;
CREATE TRIGGER trg_live_strategies_real_seat_breaker
    BEFORE INSERT OR UPDATE ON live_strategies
    FOR EACH ROW EXECUTE FUNCTION live_strategies_real_seat_breaker_guard_fn();

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 4 — post-conditions, including a live negative test. A guard nobody
-- proved bites is not a guard.
-- ─────────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    v_mdd       NUMERIC;
    v_disarmed  INTEGER;
    v_bit       BOOLEAN := FALSE;
BEGIN
    SELECT max_drawdown INTO v_mdd FROM live_strategies WHERE id = 913;
    IF v_mdd IS NULL OR v_mdd <= 0 THEN
        RAISE EXCEPTION '#1226 post-assert FAILED — live_strategies 913 still has max_drawdown=%',
            COALESCE(v_mdd::text, 'NULL');
    END IF;

    SELECT COUNT(*) INTO v_disarmed
      FROM live_strategies ls
     WHERE ls.is_enabled
       AND EXISTS (SELECT 1 FROM prop_farm_accounts pfa
                    WHERE pfa.sim_account_id = ls.sim_account_id
                      AND pfa.status IN ('eval','eval_passed','pa_pending',
                                         'pa_active','funded','payout_received'))
       AND (ls.daily_loss_limit IS NULL OR ls.daily_loss_limit <= 0
            OR ls.max_drawdown IS NULL OR ls.max_drawdown <= 0);
    IF v_disarmed <> 0 THEN
        RAISE EXCEPTION '#1226 post-assert FAILED — % enabled real seat(s) still disarmed', v_disarmed;
    END IF;

    -- Negative test against the real table: clearing the breaker on the funded
    -- seat must RAISE. The sub-block's exception handler rolls the attempted
    -- write back, so nothing here survives into the committed state.
    BEGIN
        UPDATE live_strategies SET max_drawdown = NULL WHERE id = 913;
        v_bit := FALSE;
    EXCEPTION WHEN check_violation THEN
        v_bit := TRUE;
    END;
    IF NOT v_bit THEN
        RAISE EXCEPTION '#1226 post-assert FAILED — the guard did NOT block clearing max_drawdown on funded seat 913';
    END IF;

    -- ...and it must stay out of the executor's way: a bookkeeping-only write on
    -- the same funded row must still pass.
    UPDATE live_strategies SET updated_at = NOW() WHERE id = 913;

    RAISE NOTICE '#1226 COMPLETE — funded seat 913 armed (max_drawdown=%), guard installed and proven to bite.', v_mdd;
END $$;

COMMIT;
