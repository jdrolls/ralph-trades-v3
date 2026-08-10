-- ════════════════════════════════════════════════════════════════════════════
-- migrate_2026-08-10_1557_bench_seat_account_role_invariant.sql
--
-- Issue #1557 — "live_strategies 407 is role='bench' on a copy_master account
-- that feeds a live Tradeify eval." Filed by #1555 / PR #1556, which made the
-- situation SAFE (reconcile now withholds a seat it cannot confirm is on a
-- bench account) but deliberately left the mislabeling for a decision.
--
-- ── THE DECISION (issue #1557 AC1) ─────────────────────────────────────────
-- Option 1 of the three the issue offered: RE-LABEL live_strategies 407 to
-- role='live'. Not option 2 ("keep it bench, make copy_master a first-class
-- bench-ish category"), not option 3 ("enroll a purpose-built row"). Reasons,
-- each probed live on ralph-live 2026-08-10 before this file was written:
--
--   1. It IS a live seat. Row 407 is the ONLY enabled row on sim_accounts 24
--      (SimCT-Tradeify-1, role='copy_master'), which is the copy master bound
--      to prop_farm_accounts TDFYSL50820595056 — an ACTIVE tradeify eval on
--      MNQ.v.0. A row that is the sole signal source for a real prop-firm
--      follower is a live seat by definition, whatever the column says.
--
--   2. Every sibling agrees. The five other copy_master accounts carrying an
--      enabled row — 26 SimCT-Apex-1, 32/34 SimCT-Bulenox-1/2, 37 SimCT-Apex-2,
--      72 SimCT-Tradeify-3 — each carry exactly ONE enabled row, and every one
--      of them is role='live' with zero enabled bench rows. Account 24 is the
--      lone outlier in the fleet.
--
--   3. role='bench' is a FAIL-OPEN here, not a cosmetic error. The money-path
--      guards key on role='live' AND is_enabled:
--        * live_strategies_verification_guard_fn's cross-product invariant
--          (`IF NEW.role = 'live' AND NEW.is_enabled` — requires an
--          edge_validated winner) never adjudicates this seat;
--        * the #1226 real-seat breaker guard adjudicates role changes but reads
--          role='live' as the money signal;
--        * conversely the BENCH machinery — execution_verify's promotion
--          cohort, refresh_bench reconcile, the evidence-velocity lane ledger,
--          forward-test — all treat it as a bench lane it is not. That is how
--          `refresh_bench reconcile` came to queue the copy master's only
--          enabled strategy for disable (the #1555 finding).
--      One wrong label simultaneously exempts the row from the checks that
--      should cover it and enrols it in the ones that should not.
--
--   4. Option 2 would make the mislabeling permanent. "Treat copy_master as a
--      first-class bench category" means teaching every role='bench' consumer
--      about a bench that is not a bench. Option 3 (retire 407, enroll a fresh
--      row) would disable the eval's only signal source to fix a varchar, and
--      the copier binding is per sim-master + instrument (gotcha #113) — it
--      does not care which live_strategies row feeds it, so a new row buys
--      nothing and costs an interruption.
--
-- ── WHY THE FLIP CANNOT INTERRUPT THE EVAL (issue #1557 AC3) ───────────────
-- Probed, not assumed:
--   * executor.py:1673-1674 loads a seat when
--       `ls.role <> 'live' OR ls.execution_status IN ('execution_verified',
--        'grandfathered')`.
--     407 is execution_status='execution_verified' (since 2026-08-04), so it
--     satisfies the role='live' branch as well as the role<>'live' one. The
--     seat stays loaded across the relabel.
--   * role IS part of the reload fingerprint (executor.py:2073/2148), so the
--     flip costs exactly one strategy reload/resubscribe — applied with the
--     row flat (open live_positions = 0) and the market closed.
--   * The FT verification guard's cross-product invariant runs only when
--     ft_pipeline_config.invariant_enforced is TRUE. It is FALSE (operator,
--     2026-08-07, to break the #1474 rescore crash loop), so the UPDATE lands.
--     The precheck below REFUSES to run if that is no longer true and the
--     winner is still not edge_validated, rather than letting the guard abort
--     the migration with a less specific message.
--   * The #1226 real-seat breaker guard treats a role change as a relevant
--     write. 407 carries daily_loss_limit=2000 and max_drawdown=2000, so it
--     passes that guard whenever it is installed.
--   * Identity is (winner_id, sim_account_id, session window) — none of which
--     this migration touches — so neither the #520/#641 identity pin nor the
--     #530 evidence epoch fires, and execution_status is untouched so the
--     transition-legality branch is not entered.
--   * Both partial unique indexes are scoped `WHERE role='bench' AND is_enabled`
--     (uq_ev_enabled_bench_account / uq_ev_enabled_bench_winner), so the flip
--     only VACATES slots. uniq_live_strategies_winner_seat is unaffected
--     (winner and seat unchanged), and the canary isolation CHECK passes
--     because executor_revision='stable'.
--
-- ── WHAT THE RELABEL CHANGES ON PURPOSE ───────────────────────────────────
-- After this migration the seat leaves execution_verify's promotion cohort
-- (`ls.role='bench'`) and joins the role='live' fleet monitor — which is the
-- correct treatment for a deployed money-path seat, and is why the mislabel
-- mattered. It also joins the set of live+enabled seats whose winner is not
-- currently edge_validated (Ultra Hawk-9e7f is edge_status='edge_rejected',
-- exactly like 3 of the 6 sibling money-path live seats under the suspect
-- #1474 rescore). That is coverage this seat should always have had; re-arming
-- ft_pipeline_config.invariant_enforced is #1474's gate-triage decision, and
-- this row must be counted in it rather than hidden from it.
--
-- ── PART 3: THE INVARIANT (issue #1557 AC4) ───────────────────────────────
-- The schema already enforces two thirds of a triangle:
--   * prop_farm_accounts_block_bench_master — a REAL prop account may never be
--     attached to a sim master whose role='bench';
--   * sim_accounts_block_role_change — a sim account may never be relabelled TO
--     bench while a real prop account references it.
-- The missing third leg is the one #1557 fell through: a live_strategies row
-- labelled role='bench' may never sit on a sim account that is not role='bench'.
-- Part 3 adds it as a BEFORE trigger on live_strategies, so it fires at the
-- moment the row is created — not months later during an unrelated
-- investigation. An application-level check would not have caught 407: the
-- live_strategies_audit trail shows bench rows arriving on copy_master accounts
-- from several writers, and only a table-level guard covers every one.
--
-- ── SCOPE: the writes that can CREATE the condition, not every write ───────
-- Ten DISABLED role='bench' rows already sit on non-bench accounts (193, 227,
-- 247-250, 278, 341, 364, 731). They are inert — a disabled row emits no
-- signal and `availableAccounts` can never hand one out — and adjudicating
-- every write to them would wedge routine bookkeeping on rows nobody can fix
-- retroactively. So the guard fires on INSERT, and on the UPDATEs that could
-- create or activate the condition: a role change, a seat change, or a
-- disabled->enabled flip. Part 2 refuses to install if any OTHER ENABLED
-- offender exists, and reports the disabled legacy set as a NOTICE rather than
-- silently tolerating it.
--
-- ── Idempotence ───────────────────────────────────────────────────────────
-- CREATE OR REPLACE + DROP/CREATE TRIGGER, and a relabel whose predicate
-- self-excludes once satisfied. Re-running is a no-op with NOTICEs.
-- ════════════════════════════════════════════════════════════════════════════

\set ON_ERROR_STOP on

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 1 — relabel the seat BEFORE the guard exists (the guard would otherwise
-- have nothing to say about it, but the ordering keeps the file readable as
-- "repair the world, then close the door").
-- ─────────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    c_ls_id     CONSTANT INTEGER := 407;
    c_seat_id   CONSTANT INTEGER := 24;                                     -- sim_accounts.id = SimCT-Tradeify-1
    c_winner    CONSTANT UUID    := '4464da8c-dd6c-43c0-ac4f-255ea107de00'; -- Ultra Hawk-9e7f
    c_follower  CONSTANT TEXT    := 'TDFYSL50820595056';                    -- the live tradeify eval

    v_seat_name    TEXT;
    v_seat_role    TEXT;
    v_role         TEXT;
    v_enabled      BOOLEAN;
    v_seat_of_ls   INTEGER;
    v_winner_of_ls UUID;
    v_exec_status  TEXT;
    v_dll          NUMERIC;
    v_mdd          NUMERIC;
    v_open_pos     INTEGER;
    v_pfa_status   TEXT;
    v_enforced     BOOLEAN;
    v_edge         TEXT;
    v_updated      INTEGER;
BEGIN
    -- Identity: refuse to touch a stranger's row if any id has drifted.
    SELECT sa.name, sa.role INTO v_seat_name, v_seat_role
      FROM sim_accounts sa WHERE sa.id = c_seat_id;
    IF v_seat_name IS DISTINCT FROM 'SimCT-Tradeify-1' THEN
        RAISE EXCEPTION '#1557 relabel refused — sim_accounts.id=% is % (expected SimCT-Tradeify-1)',
            c_seat_id, COALESCE(v_seat_name, '<missing>');
    END IF;
    IF v_seat_role IS DISTINCT FROM 'copy_master' THEN
        RAISE EXCEPTION '#1557 relabel refused — sim_accounts.id=% has role=% (expected copy_master; the whole premise is that this is a copy master, not a bench account)',
            c_seat_id, COALESCE(v_seat_role, '<null>');
    END IF;

    SELECT ls.role, ls.is_enabled, ls.sim_account_id, ls.winner_id,
           ls.execution_status, ls.daily_loss_limit, ls.max_drawdown
      INTO v_role, v_enabled, v_seat_of_ls, v_winner_of_ls,
           v_exec_status, v_dll, v_mdd
      FROM live_strategies ls WHERE ls.id = c_ls_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION '#1557 relabel refused — live_strategies.id=% does not exist', c_ls_id;
    END IF;
    IF v_seat_of_ls IS DISTINCT FROM c_seat_id THEN
        RAISE EXCEPTION '#1557 relabel refused — live_strategies.id=% is on seat % (expected %)',
            c_ls_id, v_seat_of_ls, c_seat_id;
    END IF;
    IF v_winner_of_ls IS DISTINCT FROM c_winner THEN
        RAISE EXCEPTION '#1557 relabel refused — live_strategies.id=% carries winner % (expected %)',
            c_ls_id, v_winner_of_ls, c_winner;
    END IF;

    IF v_role = 'live' THEN
        RAISE NOTICE '#1557 relabel: live_strategies.id=% is already role=live — no-op.', c_ls_id;
    ELSE
        IF v_role IS DISTINCT FROM 'bench' THEN
            RAISE EXCEPTION '#1557 relabel refused — live_strategies.id=% has role=% (expected bench or live)',
                c_ls_id, COALESCE(v_role, '<null>');
        END IF;

        -- The follower this seat feeds must still be a non-terminal prop
        -- account: relabelling a seat whose eval already ended is pointless and
        -- suggests the world moved on since the issue was filed.
        SELECT pfa.status INTO v_pfa_status
          FROM prop_farm_accounts pfa
         WHERE pfa.sim_account_id = c_seat_id AND pfa.account_name = c_follower;
        IF v_pfa_status IS DISTINCT FROM 'eval' THEN
            RAISE EXCEPTION '#1557 relabel refused — prop_farm_accounts % on seat % has status % (expected eval)',
                c_follower, c_seat_id, COALESCE(v_pfa_status, '<missing>');
        END IF;

        -- Both system-side breakers must already be armed. This seat is on a
        -- real prop account, so the #1226 guard adjudicates a role change; a
        -- disarmed seat must be armed by #1226's path, not smuggled through
        -- here.
        IF v_dll IS NULL OR v_dll <= 0 OR v_mdd IS NULL OR v_mdd <= 0 THEN
            RAISE EXCEPTION '#1557 relabel refused — live_strategies.id=% has daily_loss_limit=% max_drawdown=%; arm both breakers (#1226) before labelling it a live seat',
                c_ls_id, COALESCE(v_dll::text, 'NULL'), COALESCE(v_mdd::text, 'NULL');
        END IF;

        -- Changing the role changes the executor's reload fingerprint. Do it
        -- while the seat is flat, never under an open trade.
        SELECT COUNT(*) INTO v_open_pos
          FROM live_positions lp WHERE lp.live_strategy_id = c_ls_id AND lp.closed_at IS NULL;
        IF v_open_pos > 0 THEN
            RAISE EXCEPTION '#1557 relabel refused — live_strategies.id=% holds % open live_positions row(s); relabel while flat.',
                c_ls_id, v_open_pos;
        END IF;

        -- If the FT invariant has been re-armed since this migration was
        -- written, a live+enabled row needs an edge_validated winner. Say so
        -- precisely instead of letting the guard abort with its own message.
        SELECT invariant_enforced INTO v_enforced FROM ft_pipeline_config WHERE id = TRUE;
        IF COALESCE(v_enforced, TRUE) THEN
            SELECT edge_status INTO v_edge FROM winners WHERE id = c_winner;
            IF v_edge IS DISTINCT FROM 'edge_validated' THEN
                RAISE EXCEPTION '#1557 relabel refused — ft_pipeline_config.invariant_enforced is ON and winner % has edge_status=%, so live+enabled is illegal for live_strategies.id=%. This seat is already trading a live tradeify eval under a bench label; resolve the #1474 rescore/gate triage (or validate this winner) and re-run. Do NOT work around it by leaving the row mislabelled.',
                    c_winner, COALESCE(v_edge, '<no winner row>'), c_ls_id;
            END IF;
        END IF;

        UPDATE live_strategies
           SET role = 'live', updated_at = NOW()
         WHERE id = c_ls_id AND role = 'bench';
        GET DIAGNOSTICS v_updated = ROW_COUNT;
        IF v_updated <> 1 THEN
            RAISE EXCEPTION '#1557 relabel FAILED — expected to relabel exactly 1 row, updated %', v_updated;
        END IF;
        RAISE NOTICE '#1557 relabel: live_strategies.id=% bench -> live (seat % %, follower %, execution_status=%)',
            c_ls_id, c_seat_id, v_seat_name, c_follower, v_exec_status;
    END IF;
END $$;

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 2 — no OTHER ENABLED bench row may be left on a non-bench account.
-- Installing the guard over a live offender would only hide it until its next
-- role/seat/enable write.
-- ─────────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    v_offenders TEXT;
    v_legacy    TEXT;
BEGIN
    SELECT string_agg(format('ls=%s seat=%s(%s role=%s)', ls.id, sa.id, sa.name, sa.role),
                      '; ' ORDER BY ls.id)
      INTO v_offenders
      FROM live_strategies ls
      JOIN sim_accounts sa ON sa.id = ls.sim_account_id
     WHERE ls.role = 'bench' AND ls.is_enabled
       AND sa.role IS DISTINCT FROM 'bench';

    IF v_offenders IS NOT NULL THEN
        RAISE EXCEPTION '#1557 refused — enabled role=bench row(s) still sit on non-bench sim accounts: %. Each one is a bench-labelled signal source on a copy master or test seat; relabel or disable them before installing the guard.',
            v_offenders;
    END IF;

    -- Record the inert legacy set rather than papering over it: these are
    -- DISABLED, so they emit no signal and availableAccounts can never hand one
    -- out, but they are exactly the shape the guard now forbids going forward.
    SELECT string_agg(format('%s(seat %s %s)', ls.id, sa.id, sa.name), ', ' ORDER BY ls.id)
      INTO v_legacy
      FROM live_strategies ls
      JOIN sim_accounts sa ON sa.id = ls.sim_account_id
     WHERE ls.role = 'bench' AND NOT ls.is_enabled
       AND sa.role IS DISTINCT FROM 'bench';
    RAISE NOTICE '#1557 precheck: no ENABLED bench row on a non-bench account. Inert disabled legacy rows (kept, cannot be re-enabled after this migration): %',
        COALESCE(v_legacy, '<none>');
END $$;

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 3 — the guard. The missing third leg of the bench-isolation triangle.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION live_strategies_bench_seat_account_guard_fn()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_relevant  BOOLEAN;
    v_seat_role TEXT;
    v_seat_name TEXT;
BEGIN
    -- Only bench-labelled rows are in scope. A role='live'/'test' row on any
    -- account is somebody else's invariant (see the FT verification guard and
    -- the #1226 real-seat breaker guard).
    IF NEW.role IS DISTINCT FROM 'bench' THEN
        RETURN NEW;
    END IF;

    -- Adjudicate only the writes that can CREATE or ACTIVATE the condition.
    -- Routine bookkeeping (daily_pnl, current_position, updated_at, verdict
    -- columns) on a pre-existing row passes through untouched, so this guard is
    -- never in the per-tick path and can never wedge a row nobody can fix
    -- retroactively.
    IF TG_OP = 'INSERT' THEN
        v_relevant := TRUE;
    ELSE
        v_relevant := (OLD.role           IS DISTINCT FROM NEW.role)
                   OR (OLD.sim_account_id IS DISTINCT FROM NEW.sim_account_id)
                   OR (COALESCE(NEW.is_enabled, FALSE) AND NOT COALESCE(OLD.is_enabled, FALSE));
    END IF;
    IF NOT v_relevant THEN
        RETURN NEW;
    END IF;

    SELECT sa.role, sa.name INTO v_seat_role, v_seat_name
      FROM sim_accounts sa WHERE sa.id = NEW.sim_account_id;

    -- Fail closed: an unresolvable seat is not a proven bench seat.
    IF v_seat_role IS DISTINCT FROM 'bench' THEN
        RAISE EXCEPTION 'bench_seat_on_non_bench_account: refusing to place role=bench live_strategies.id=% on sim_account_id=% (% role=%) — a bench-labelled seat on a non-bench account is invisible to the money-path guards (which key on role=live) while being enrolled in the bench machinery that can disable it (execution_verify cohort, refresh_bench reconcile, the evidence-velocity lane ledger). That is how #1557''s copy master came to have its only enabled strategy queued for disable. Use a role=bench sim account, or label the row for what it is. (#1557)',
            COALESCE(NEW.id, -1), NEW.sim_account_id,
            COALESCE(v_seat_name, '<unknown seat>'), COALESCE(v_seat_role, '<no sim_accounts row>')
            USING ERRCODE = 'check_violation';
    END IF;

    RETURN NEW;
END;
$$;

COMMENT ON FUNCTION live_strategies_bench_seat_account_guard_fn() IS
    '#1557: a role=bench live_strategies row may only sit on a sim_accounts row whose role=bench. Third leg of the bench-isolation triangle alongside block_real_account_on_bench_master and block_role_change_when_linked_to_real_account. Fires on INSERT and on role/seat/enable-transition UPDATEs only.';

DROP TRIGGER IF EXISTS trg_live_strategies_bench_seat_account ON live_strategies;
CREATE TRIGGER trg_live_strategies_bench_seat_account
    BEFORE INSERT OR UPDATE ON live_strategies
    FOR EACH ROW EXECUTE FUNCTION live_strategies_bench_seat_account_guard_fn();

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 4 — post-conditions, including a live negative test. A guard nobody
-- proved bites is not a guard. Every probe below rolls itself back.
-- ─────────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    v_role      TEXT;
    v_enabled   BOOLEAN;
    v_exec      TEXT;
    v_offenders INTEGER;
    v_bit       BOOLEAN := FALSE;
BEGIN
    SELECT role, is_enabled, execution_status INTO v_role, v_enabled, v_exec
      FROM live_strategies WHERE id = 407;
    IF v_role IS DISTINCT FROM 'live' THEN
        RAISE EXCEPTION '#1557 post-assert FAILED — live_strategies 407 is role=% (expected live)',
            COALESCE(v_role, 'NULL');
    END IF;
    IF NOT COALESCE(v_enabled, FALSE) THEN
        RAISE EXCEPTION '#1557 post-assert FAILED — live_strategies 407 is no longer enabled; the tradeify eval lost its signal source';
    END IF;
    -- The executor loads a role=live seat only when it is execution_verified or
    -- grandfathered (executor.py:1673). Assert the seat still satisfies that
    -- predicate, i.e. the relabel did not silently take it off the fleet.
    IF v_exec NOT IN ('execution_verified', 'grandfathered') THEN
        RAISE EXCEPTION '#1557 post-assert FAILED — live_strategies 407 is role=live with execution_status=%, which executor.py:1673 excludes from the fleet; the relabel would CUT the eval''s signal.',
            COALESCE(v_exec, 'NULL');
    END IF;

    SELECT COUNT(*) INTO v_offenders
      FROM live_strategies ls
      JOIN sim_accounts sa ON sa.id = ls.sim_account_id
     WHERE ls.role = 'bench' AND ls.is_enabled AND sa.role IS DISTINCT FROM 'bench';
    IF v_offenders <> 0 THEN
        RAISE EXCEPTION '#1557 post-assert FAILED — % enabled bench row(s) still on non-bench accounts', v_offenders;
    END IF;

    -- Negative test against the real table: putting 407 back to bench must
    -- RAISE. The sub-block's handler rolls the attempted write back.
    BEGIN
        UPDATE live_strategies SET role = 'bench' WHERE id = 407;
        v_bit := FALSE;
    EXCEPTION WHEN check_violation THEN
        v_bit := TRUE;
    END;
    IF NOT v_bit THEN
        RAISE EXCEPTION '#1557 post-assert FAILED — the guard did NOT block relabelling 407 back to bench on the copy master';
    END IF;

    -- ...and it must stay out of the executor's way: a bookkeeping-only write
    -- on the same money-path row must still pass.
    UPDATE live_strategies SET updated_at = NOW() WHERE id = 407;

    RAISE NOTICE '#1557 COMPLETE — 407 relabelled bench->live on SimCT-Tradeify-1 (execution_status=%), guard installed and proven to bite.', v_exec;
END $$;

COMMIT;
