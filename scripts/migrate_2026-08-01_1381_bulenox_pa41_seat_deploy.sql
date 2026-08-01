-- ════════════════════════════════════════════════════════════════════════════
-- migrate_2026-08-01_1381_bulenox_pa41_seat_deploy.sql
-- Issue #1381 — funded PA seat BX-M103090070163 (SimCT-Bulenox-1) had no
-- enabled strategy. The copy path was already wired and waiting; nothing
-- upstream generated signals, so the account produced zero trading days,
-- zero payout progress, and zero consistency history.
--
-- This deploys ONE strategy onto that seat through the sanctioned #1238
-- provenance-preserving path — grant_bench_execution_verdict() followed by
-- promote_live_strategy(). It writes no policy and installs no function; it
-- is a scoped, idempotent, fail-loud production deploy with pre- and
-- post-conditions asserted in the same transaction.
--
-- ── Selection (NOT hand-picked) ────────────────────────────────────────────
-- The copier tab that masters this account is bound to MYM SEP26, so the
-- candidate set is "MYM winners carrying a bench execution_verified verdict".
-- Prod holds exactly three (live_strategies 432/433/434, all
-- MYM|standard|stop_breakout|wide). grant_bench_execution_verdict() refuses a
-- source verdict without a complete session window, and 433/434 both carry
-- session_start/session_end = NULL. The gate therefore selects a single
-- survivor:
--
--   winner  3ddf6b16-ecc1-4bb0-8a21-9031802d7516  "Dark Warrior-26d5"
--   orb / MYM.v.0, edge_validated 2026-06-28, sl_ticks 50 >= MYM floor 10
--   bench verdict on live_strategies 432 (seat 51), verified 2026-07-28,
--   11 matched trades, pnl_gap +$16.19, session 09:30-16:00
--   fresh 30d: net +$797.10, PF 1.12, max_drawdown $468.44 (1 lot)
--
-- ── Sizing ─────────────────────────────────────────────────────────────────
-- contract_size is pinned to 1 by grant_bench_execution_verdict() itself
-- ("scaling is a post-clean-week manual step"). daily_loss_limit 500 /
-- max_drawdown 2500 match the sibling Bulenox $50k PA seat (live_strategies
-- 596 on SimCT-Bulenox-2, granted for #1226) and Bulenox's $2,500 trailing
-- drawdown on a $50k account. The candidate's fresh 1-lot max drawdown of
-- $468 sits inside both.
--
-- ── Known limitation, recorded rather than papered over ────────────────────
-- #1226's selection constraint 3 asks for daily profit reliably >=
-- payout_min_day_profit ($100 for bulenox). At the 1 contract the grant path
-- forces, no MYM candidate clears that — MYM is $0.50/point, so this winner's
-- tp_ticks=100 is a ~$50 target. The 1-lot clean week is the precondition for
-- scaling, and scaling is what reaches $100 days. An idle funded account
-- clears $0/day, which is strictly worse. Same posture as the #1226 deploy.
--
-- ── Idempotence ────────────────────────────────────────────────────────────
-- Re-running after a successful apply is a no-op with a NOTICE. Re-running
-- against a seat some OTHER process has since filled raises, rather than
-- silently competing for the seat.
-- ════════════════════════════════════════════════════════════════════════════

\set ON_ERROR_STOP on

BEGIN;

DO $$
DECLARE
    c_winner_id   CONSTANT UUID    := '3ddf6b16-ecc1-4bb0-8a21-9031802d7516';
    c_seat_id     CONSTANT INTEGER := 32;      -- sim_accounts.id = SimCT-Bulenox-1
    c_pfa_id      CONSTANT INTEGER := 41;      -- prop_farm_accounts.id = BX-M103090070163
    c_contracts   CONSTANT NUMERIC := 1;
    c_dll         CONSTANT NUMERIC := 500;
    c_max_dd      CONSTANT NUMERIC := 2500;
    c_actor       CONSTANT TEXT    := 'dora:fixissue-1381';
    c_reason      CONSTANT TEXT    :=
        'Issue #1381: funded PA BX-M103090070163 (pfa 41 / SimCT-Bulenox-1) had zero enabled '
        || 'strategies while its copier tab (MYM SEP26) sat armed. Only MYM bench verdict with a '
        || 'complete session window (live_strategies 432, seat 51, verified 2026-07-28, 11 matched, '
        || 'pnl_gap +$16.19). 1 lot, DLL 500 / trail 2500 matching the sibling #1226 Bulenox PA seat.';

    v_existing_id      INTEGER;
    v_existing_enabled BOOLEAN;
    v_existing_role    TEXT;
    v_existing_status  TEXT;
    v_other_enabled    INTEGER;
    v_new_id           INTEGER;
    v_granted          BOOLEAN;
    v_detail           TEXT;
    v_promoted         BOOLEAN;
    v_promote_reason   TEXT;
    v_seat_name        TEXT;
    v_pfa_status       TEXT;
    v_pfa_seat         INTEGER;
    v_grant_events     INTEGER;
BEGIN
    -- ── Preconditions ──────────────────────────────────────────────────────
    -- Seat identity. A drifted sim_accounts row means this script is aimed at
    -- the wrong seat; refuse rather than deploy onto a stranger's account.
    SELECT sa.name INTO v_seat_name FROM sim_accounts sa WHERE sa.id = c_seat_id;
    IF v_seat_name IS DISTINCT FROM 'SimCT-Bulenox-1' THEN
        RAISE EXCEPTION '#1381 deploy refused — sim_accounts.id=% is % (expected SimCT-Bulenox-1)',
            c_seat_id, COALESCE(v_seat_name, '<missing>');
    END IF;

    -- Account identity + posture. This deploy is only correct for the funded
    -- PA row named in the issue.
    SELECT pfa.status, pfa.sim_account_id INTO v_pfa_status, v_pfa_seat
      FROM prop_farm_accounts pfa
     WHERE pfa.id = c_pfa_id AND pfa.account_name = 'BX-M103090070163';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#1381 deploy refused — prop_farm_accounts.id=% is not BX-M103090070163', c_pfa_id;
    END IF;
    IF v_pfa_seat IS DISTINCT FROM c_seat_id THEN
        RAISE EXCEPTION '#1381 deploy refused — pfa % maps to sim_account % (expected %)',
            c_pfa_id, COALESCE(v_pfa_seat, -1), c_seat_id;
    END IF;
    IF v_pfa_status IS DISTINCT FROM 'pa_active' THEN
        RAISE EXCEPTION '#1381 deploy refused — pfa % status is % (expected pa_active); a blown/closed/eval account is not this deploy''s target',
            c_pfa_id, v_pfa_status;
    END IF;

    -- ── Idempotence / seat-occupancy ───────────────────────────────────────
    SELECT ls.id, ls.is_enabled, ls.role, ls.execution_status
      INTO v_existing_id, v_existing_enabled, v_existing_role, v_existing_status
      FROM live_strategies ls
     WHERE ls.sim_account_id = c_seat_id AND ls.winner_id = c_winner_id;

    IF FOUND AND v_existing_enabled THEN
        RAISE NOTICE '#1381 deploy: already applied — live_strategies.id=% is enabled (role=%, execution_status=%). No-op.',
            v_existing_id, v_existing_role, v_existing_status;
        RETURN;
    END IF;

    -- Someone else's strategy on our seat is NOT something to quietly displace.
    SELECT COUNT(*) INTO v_other_enabled
      FROM live_strategies ls
     WHERE ls.sim_account_id = c_seat_id AND ls.is_enabled = TRUE;
    IF v_other_enabled > 0 THEN
        RAISE EXCEPTION '#1381 deploy refused — seat % already has % enabled strategy(ies) that this script did not place. Reconcile by hand.',
            c_seat_id, v_other_enabled;
    END IF;

    IF FOUND AND NOT v_existing_enabled THEN
        RAISE EXCEPTION '#1381 deploy refused — a disabled row for this winner+seat already exists (live_strategies.id=%, role=%, execution_status=%). grant_bench_execution_verdict() does not transition existing rows; resolve it by hand.',
            v_existing_id, v_existing_role, v_existing_status;
    END IF;

    -- ── Grant: fresh disabled execution_verified row with bench provenance ──
    SELECT g.live_strategy_id, g.granted, g.detail
      INTO v_new_id, v_granted, v_detail
      FROM grant_bench_execution_verdict(
               c_winner_id, c_seat_id, c_contracts, c_dll, c_max_dd, c_actor, c_reason
           ) AS g;
    IF NOT COALESCE(v_granted, FALSE) THEN
        RAISE EXCEPTION '#1381 deploy failed — grant_bench_execution_verdict returned granted=false (%)',
            COALESCE(v_detail, '<no detail>');
    END IF;
    RAISE NOTICE '#1381 grant OK — live_strategies.id=%: %', v_new_id, v_detail;

    -- ── Promote: the ONLY sanctioned enable path ───────────────────────────
    SELECT p.promoted, p.reason
      INTO v_promoted, v_promote_reason
      FROM promote_live_strategy(ARRAY[v_new_id], c_winner_id, 1, c_actor) AS p;
    IF NOT COALESCE(v_promoted, FALSE) THEN
        RAISE EXCEPTION '#1381 deploy failed — promote_live_strategy did not enable live_strategies.id=% (%)',
            v_new_id, COALESCE(v_promote_reason, '<no reason>');
    END IF;
    RAISE NOTICE '#1381 promote OK — live_strategies.id=%: %', v_new_id, v_promote_reason;

    -- ── Postconditions ─────────────────────────────────────────────────────
    -- Exactly one enabled strategy on the seat, and it is the one we placed.
    SELECT COUNT(*) INTO v_other_enabled
      FROM live_strategies ls WHERE ls.sim_account_id = c_seat_id AND ls.is_enabled = TRUE;
    IF v_other_enabled <> 1 THEN
        RAISE EXCEPTION '#1381 post-assert FAILED — seat % has % enabled strategies (expected exactly 1)',
            c_seat_id, v_other_enabled;
    END IF;

    -- #1226 AC1 + AC3: verified tier, and a working system-side breaker on both axes.
    PERFORM 1 FROM live_strategies ls
      WHERE ls.id = v_new_id
        AND ls.is_enabled = TRUE
        AND ls.role = 'live'
        AND ls.execution_status = 'execution_verified'
        AND ls.inherited_status = 'granted_from_bench'
        AND ls.contract_size = c_contracts
        AND ls.daily_loss_limit IS NOT NULL AND ls.daily_loss_limit > 0
        AND ls.max_drawdown     IS NOT NULL AND ls.max_drawdown     > 0
        AND ls.session_start    IS NOT NULL AND ls.session_end      IS NOT NULL;
    IF NOT FOUND THEN
        RAISE EXCEPTION '#1381 post-assert FAILED — live_strategies.id=% does not match the expected deployed shape', v_new_id;
    END IF;

    -- The grant must have left an audit trail; a silent grant is not a grant.
    SELECT COUNT(*) INTO v_grant_events
      FROM verification_grant_events vge WHERE vge.target_live_strategy_id = v_new_id;
    IF v_grant_events <> 1 THEN
        RAISE EXCEPTION '#1381 post-assert FAILED — expected exactly 1 verification_grant_events row for live_strategies.id=%, found %',
            v_new_id, v_grant_events;
    END IF;

    RAISE NOTICE '#1381 deploy COMPLETE — seat % (%) now runs live_strategies.id=% for pfa % (%)',
        c_seat_id, v_seat_name, v_new_id, c_pfa_id, v_pfa_status;
END $$;

COMMIT;
