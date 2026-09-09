-- ════════════════════════════════════════════════════════════════════════════
-- migrate_2026-09-09_1778_execution_slot_collision_guard.sql
--
-- Issue #1778 — "[Post-Market 2026-09-08] F_BUG_ACCOUNT_COLLISION: Strategies
-- 1105/1204 SI". The 2026-09-08 post-market audit found two ENABLED
-- live_strategies rows routing to the same (broker account, instrument base)
-- execution slot:
--
--     live_strategies 1105  role='live'  execution_verified  SI.v.0  seat 41
--     live_strategies 1204  role='bench' verifying           SI.v.0  seat 41
--     (sim_accounts 41 = SimRalph-24, role='bench'; a third enabled row, 321,
--      RTY.v.0, shares the account on a DIFFERENT base — legal, see below.)
--
-- ── HOW IT HAPPENED (the automated pipeline did this with zero operator input)
--   1. 2026-08-25: refresh_bench enrolled Hyper Tiger-4306 as role='bench' on
--      seat 41 (findFreeBenchSeat reported it free).
--   2. It verified; STEP 6 promoted it IN PLACE to role='live' — keeping its
--      seat, as promotion has always done.
--   3. 2026-09-01: the next refresh_bench enrollment scanned for a free seat.
--      findFreeBenchSeat defined "occupied" as `role='bench' AND is_enabled`,
--      so seat 41 — hosting an ENABLED ROLE='LIVE' row — looked FREE. It
--      enrolled Lightning Defender-c013 (sid 1204) onto 1105's seat.
--
-- ── WHY IT MATTERS
-- The executor's own guards document what a shared slot costs:
--   * exit-fill attribution is "safe ONLY while no two enabled seats share the
--     same broker_account_name + base instrument" (#708;
--     _compute_exit_attribution_collisions) — on collision it defers booking
--     and pages;
--   * closeposition/flatten is keyed on (account, instrument), NOT the owning
--     strategy (#906) — an account-wide flatten would cross-close a sibling;
--   * broker-side netting means one seat's bracket can fill against the other
--     seat's position while both rows' current_position disagree.
-- The detector side (#569 guard, refined by #1400 to mirror executor
-- contract-size semantics) correctly flagged the pair; nothing on the WRITE
-- side prevented it. This is the third recurrence of the #569 class.
--
-- ── THE INVARIANT (matches the detector exactly)
-- Each enabled live_strategies row owns exactly one execution slot:
-- (sim_account_id, execution base), where the base mirrors
-- strategy_execution_base() / executor hydration:
--   * root = instrument_id up to the first '.', upper-cased, compact NT
--     month/year suffix stripped ('SI.v.0' → 'SI', 'MYMU6' → 'MYM');
--   * contract_size hydrates as float(size or 1.0): 0/0.0 are FALSY and
--     execute as one full contract, only NULL falls back to 1.0;
--   * MINI_INSTRUMENT_MAP (keyed on the raw instrument_id) applies ONLY when
--     contract_size < 1.0, and only when int(round(size*10)) is positive —
--     with CPython's banker's rounding on a float64 product (ES→MES, NQ→MNQ,
--     YM→MYM, RTY→M2K, GC→MGC, CL→MCL);
--   * a row with no positive dispatch quantity (int(contract_size) <= 0 on a
--     non-mapped instrument, or a rounded micro quantity of zero) owns NO slot
--     and cannot collide.
-- Two enabled rows may share an ACCOUNT on different bases (the fleet has
-- several such pairs; the #708/#906 guards key on account+base) — same account
-- AND same base is the collision.
--
-- ── WHY A TRIGGER, NOT AN INDEX
-- uq_ev_enabled_bench_account already forbids bench+bench on one seat, but a
-- partial unique index cannot express "same effective base" (it would need the
-- winners join plus contract-size semantics), and it went blind the moment the
-- first occupant's role flipped to 'live'. Same lesson as #1557: "an
-- application-level check would not have caught it; only a table-level guard
-- covers every one." The refresh_bench seat picker and its enrollment re-check
-- are fixed in the same PR; this trigger is the backstop for EVERY writer
-- (API enable, verdict grant, evidence-velocity allocator, future flows).
--
-- ── PART ORDER: repair the world, then close the door (#1557 pattern)
-- Part 1 installs the base-resolution helper.
-- Part 2 identity-pins and executes the operational repair: sid 1204 and its
--        forward_test_bench enrollment 1040 move from seat 41 to the free
--        bench seat 2 (SimRalph-2), preserving 1204's verification evidence
--        (counts live on the strategy row, not the seat). 1105 keeps its seat.
-- Part 3 refuses to install the guard if any OTHER enabled (seat, base)
--        collision remains fleet-wide.
-- Part 4 installs the guard trigger.
-- Part 5 proves it bites — and stays out of the executor's way.
--
-- ── Operational preconditions (operator-held, not checkable in SQL)
--   * Run with the market CLOSED (session ends 16:00 ET). The seat change
--     alters the executor reload fingerprint for sid 1204; the flat check below
--     refuses an open position, and the post-close window guarantees the
--     executor reloads the row on its new seat before the next session.
--   * The executor picks up the new seat on its next restart/reload — no
--     manual action required beyond the running deploy of this revision.
--
-- ── Idempotence
-- The repair self-excludes once 1204/FTB 1040 sit on seat 2 (a half-moved
-- pair is an ERROR, not a no-op); CREATE OR REPLACE + DROP/CREATE TRIGGER.
-- Re-running is a no-op with NOTICEs.
-- ════════════════════════════════════════════════════════════════════════════

\set ON_ERROR_STOP on

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 1 — execution-base resolution, shared by the precheck (Part 3) and the
-- guard (Part 4). IMMUTABLE so the planner can use it in comparisons.
-- ════════════════════════════════════════════════════════════════════════════
DO $$ BEGIN
  -- The Part 2 probe-lease precheck reads the bounded canary lease table the
  -- #1100 campaign guards are built on; fail closed if it is missing rather
  -- than skipping a safety check silently.
  IF to_regclass('public.copy_path_canary_leases') IS NULL THEN
    RAISE EXCEPTION '#1778 requires the existing bounded canary lease migration (copy_path_canary_leases missing)';
  END IF;
END $$;

CREATE OR REPLACE FUNCTION live_strategies_execution_base(
    p_instrument_id   TEXT,
    p_contract_size   NUMERIC
) RETURNS TEXT
LANGUAGE plpgsql
IMMUTABLE
AS $fn$
DECLARE
    v_size       NUMERIC;
    v_micro      TEXT;
    v_execution  TEXT;
    v_x          FLOAT8;
    v_fl         FLOAT8;
    v_frac       FLOAT8;
    v_qty        FLOAT8;
    v_root       TEXT;
BEGIN
    IF p_instrument_id IS NULL OR btrim(p_instrument_id) = '' THEN
        RETURN NULL;
    END IF;

    v_size := COALESCE(p_contract_size, 1.0);
    -- NaN or infinite size owns no slot (mirrors the detector's isfinite gate).
    IF v_size IS NULL OR v_size <> v_size OR v_size IN ('Infinity'::numeric, '-Infinity'::numeric) THEN
        RETURN NULL;
    END IF;
    -- The detector (and the executor it mirrors) hydrate float(size or 1.0):
    -- 0 and 0.0 are FALSY and execute as one full contract. Only NULL falls
    -- back via COALESCE above; an explicit zero must take the same path.
    IF v_size = 0 THEN
        v_size := 1.0;
    END IF;

    -- MINI_INSTRUMENT_MAP (engine/src/config.py), keyed on the RAW
    -- winners.instrument_id exactly as the detector does (no trim, no case
    -- fold): fractional contract_size translates onto the micro ONLY for a
    -- mapped instrument, ONLY below 1.0, and ONLY when
    -- int(round(size * 10)) is positive.
    v_execution := p_instrument_id;
    IF v_size < 1.0 THEN
        v_micro := CASE p_instrument_id
            WHEN 'ES.v.0'  THEN 'MES.v.0'
            WHEN 'NQ.v.0'  THEN 'MNQ.v.0'
            WHEN 'YM.v.0'  THEN 'MYM.v.0'
            WHEN 'RTY.v.0' THEN 'M2K.v.0'
            WHEN 'GC.v.0'  THEN 'MGC.v.0'
            WHEN 'CL.v.0'  THEN 'MCL.v.0'
            ELSE NULL
        END;
        IF v_micro IS NOT NULL THEN
            -- Python int(round(size * 10)): the product is IEEE-754 double
            -- (CPython float), and round() is banker's rounding — round(0.5)=0,
            -- round(1.5)=2, round(2.5)=2 (locked by
            -- engine/tests/test_post_market_audit_acct_collision.py). Postgres
            -- ROUND(numeric) is half-away-from-zero, so reproduce the semantics
            -- in float8 explicitly.
            v_x    := v_size::float8 * 10.0::float8;
            v_fl   := floor(v_x);
            v_frac := v_x - v_fl;
            IF v_frac < 0.5 THEN
                v_qty := v_fl;
            ELSIF v_frac > 0.5 THEN
                v_qty := v_fl + 1.0;
            ELSE
                v_qty := v_fl + (MOD(v_fl::int, 2));  -- tie -> nearest even
            END IF;
            IF v_qty IS NULL OR v_qty <= 0 THEN
                RETURN NULL;  -- zero rounded micro quantity owns no slot
            END IF;
            v_execution := v_micro;
        ELSE
            -- Unmapped instrument: a positive int(size) dispatch is required
            -- (int(0.5) = 0 -> no slot; int(1.5) = 1 -> full-size slot).
            IF FLOOR(v_size) < 1 THEN
                RETURN NULL;
            END IF;
        END IF;
    ELSE
        IF FLOOR(v_size) < 1 THEN
            RETURN NULL;
        END IF;
    END IF;

    -- Root-normalize the execution instrument exactly as
    -- _instrument_contract_root: strip whitespace, take the FIRST WHITESPACE
    -- TOKEN (a spaced NT contract like 'YM 09-26' roots to 'YM'), then the
    -- part before '.', upper-cased, and drop a compact NT month/year suffix
    -- (MYMU6 -> MYM). winners.instrument_id is a Ralph ID in practice, so the
    -- whitespace and suffix handling are no-ops there; keeping them makes the
    -- boundary exact, not approximately equal.
    v_root := UPPER(SPLIT_PART(
        SPLIT_PART(btrim(regexp_replace(v_execution, '[[:space:]]+', ' ', 'g')), ' ', 1),
        '.', 1));
    v_root := COALESCE(regexp_replace(v_root, '[FGHJKMNQUVXZ][0-9]{1,2}$', ''), '');
    IF v_root = '' THEN
        RETURN NULL;
    END IF;
    RETURN v_root;
END;
$fn$;

COMMENT ON FUNCTION live_strategies_execution_base(TEXT, NUMERIC) IS
    '#1778: the broker instrument root a strategy actually executes (executor/MINI_INSTRUMENT_MAP semantics). NULL = owns no execution slot.';

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 2 — the repair: move sid 1204 (+ its forward_test_bench enrollment 1040)
-- off 1105's seat, identity-pinned. Self-excludes once moved (idempotent).
-- ════════════════════════════════════════════════════════════════════════════
DO $$
DECLARE
    -- Identity pins — refuse to touch a stranger's row if any id has drifted.
    c_collided_sid    CONSTANT INTEGER := 1204;
    c_collided_winner CONSTANT UUID    := '6d8e9acb-281b-41bf-88a6-749ece1df07e'; -- Lightning Defender-c013
    c_collided_ftb    CONSTANT INTEGER := 1040;
    c_holder_sid      CONSTANT INTEGER := 1105;
    c_holder_winner   CONSTANT UUID    := '3c6fc807-db61-435b-b733-05a2e0345d49'; -- Hyper Tiger-4306
    c_old_seat        CONSTANT INTEGER := 41;                                     -- SimRalph-24
    c_new_seat        CONSTANT INTEGER := 2;                                      -- SimRalph-2

    v_name        TEXT;
    v_seat_role   TEXT;
    v_active      BOOLEAN;
    v_seat        INTEGER;
    v_ftb_seat    INTEGER;
    v_ftb_status  TEXT;
    v_winner      UUID;
    v_role        TEXT;
    v_enabled     BOOLEAN;
    v_exec        TEXT;
    v_instrument  TEXT;
    v_open_pos    INTEGER;
    v_probe_leases INTEGER;
    v_occupants   INTEGER;
    v_free        BOOLEAN;
    v_updated     INTEGER;
BEGIN
    -- Seat identities first: they are stable across idempotent re-runs.
    SELECT sa.name, sa.role INTO v_name, v_seat_role
      FROM sim_accounts sa WHERE sa.id = c_old_seat;
    IF v_name IS DISTINCT FROM 'SimRalph-24' OR v_seat_role IS DISTINCT FROM 'bench' THEN
        RAISE EXCEPTION '#1778 repair refused — sim_accounts.id=% is % (role=%), expected SimRalph-24/bench',
            c_old_seat, COALESCE(v_name, '<missing>'), COALESCE(v_seat_role, '<null>');
    END IF;

    SELECT sa.name, sa.role, sa.is_active INTO v_name, v_seat_role, v_active
      FROM sim_accounts sa WHERE sa.id = c_new_seat;
    IF v_name IS DISTINCT FROM 'SimRalph-2' OR v_seat_role IS DISTINCT FROM 'bench' OR NOT COALESCE(v_active, FALSE) THEN
        RAISE EXCEPTION '#1778 repair refused — target seat % is % (role=%, active=%), expected an active SimRalph-2/bench; pick another free bench seat and re-pin',
            c_new_seat, COALESCE(v_name, '<missing>'), COALESCE(v_seat_role, '<null>'), COALESCE(v_active::text, 'null');
    END IF;

    -- Idempotence: fully repaired → no-op. A HALF-moved pair (one row moved,
    -- the other left) is corruption this migration must not paper over.
    SELECT sim_account_id INTO v_seat FROM live_strategies WHERE id = c_collided_sid;
    SELECT sim_account_id, status INTO v_ftb_seat, v_ftb_status
      FROM forward_test_bench WHERE id = c_collided_ftb;
    IF v_seat = c_new_seat OR v_ftb_seat = c_new_seat THEN
        IF v_seat = c_new_seat AND v_ftb_seat = c_new_seat AND v_ftb_status = 'testing' THEN
            RAISE NOTICE '#1778 repair: sid % + FTB % already on seat % — nothing to do.',
                c_collided_sid, c_collided_ftb, c_new_seat;
            RETURN;
        END IF;
        RAISE EXCEPTION '#1778 repair refused — half-moved state: live_strategies.% seat=%, forward_test_bench.% seat=% status=%. Move BOTH rows to the same seat manually, then re-run.',
            c_collided_sid, v_seat, c_collided_ftb, v_ftb_seat, v_ftb_status;
    END IF;

    -- Row identity pins: the exact #1778 pair, nothing else.
    SELECT ls.winner_id, ls.sim_account_id, ls.role, ls.is_enabled, ls.execution_status, w.instrument_id
      INTO v_winner, v_seat, v_role, v_enabled, v_exec, v_instrument
      FROM live_strategies ls JOIN winners w ON w.id = ls.winner_id
     WHERE ls.id = c_collided_sid;
    IF NOT FOUND THEN
        RAISE EXCEPTION '#1778 repair refused — live_strategies.id=% does not exist', c_collided_sid;
    END IF;
    IF v_winner IS DISTINCT FROM c_collided_winner OR v_seat IS DISTINCT FROM c_old_seat
       OR v_role IS DISTINCT FROM 'bench' OR v_instrument IS DISTINCT FROM 'SI.v.0' THEN
        RAISE EXCEPTION '#1778 repair refused — live_strategies % drifted: winner=% seat=% role=% instrument=% (expected the #1778 bench SI row on seat %)',
            c_collided_sid, v_winner, v_seat, v_role, v_instrument, c_old_seat;
    END IF;

    SELECT ls.winner_id, ls.sim_account_id, ls.role, ls.is_enabled, ls.execution_status, w.instrument_id
      INTO v_winner, v_seat, v_role, v_enabled, v_exec, v_instrument
      FROM live_strategies ls JOIN winners w ON w.id = ls.winner_id
     WHERE ls.id = c_holder_sid;
    IF NOT FOUND OR v_winner IS DISTINCT FROM c_holder_winner OR v_seat IS DISTINCT FROM c_old_seat
       OR v_role IS DISTINCT FROM 'live' OR v_instrument IS DISTINCT FROM 'SI.v.0'
       OR v_exec IS DISTINCT FROM 'execution_verified' THEN
        RAISE EXCEPTION '#1778 repair refused — seat holder live_strategies % drifted: winner=% seat=% role=% instrument=% status=% (the premise is the verified live SI row on seat %)',
            c_holder_sid, v_winner, v_seat, v_role, v_instrument, v_exec, c_old_seat;
    END IF;

    -- The bench enrollment's FTB row must be the active one for this winner.
    SELECT winner_id, sim_account_id, status INTO v_winner, v_seat, v_ftb_status
      FROM forward_test_bench WHERE id = c_collided_ftb;
    IF NOT FOUND OR v_winner IS DISTINCT FROM c_collided_winner OR v_seat IS DISTINCT FROM c_old_seat
       OR v_ftb_status IS DISTINCT FROM 'testing' THEN
        RAISE EXCEPTION '#1778 repair refused — forward_test_bench % drifted: winner=% seat=% status=% (expected the active testing row for the collided winner on seat %)',
            c_collided_ftb, v_winner, v_seat, v_ftb_status, c_old_seat;
    END IF;

    -- Flat check: never move the reload fingerprint under an open trade — for
    -- EITHER row on the slot.
    SELECT COUNT(*) INTO v_open_pos
      FROM live_positions lp
     WHERE lp.closed_at IS NULL AND lp.live_strategy_id IN (c_collided_sid, c_holder_sid);
    IF v_open_pos > 0 THEN
        RAISE EXCEPTION '#1778 repair refused — sids %/% hold % open live_positions row(s); move the bench row while BOTH are flat (market closed).',
            c_collided_sid, c_holder_sid, v_open_pos;
    END IF;

    -- #1100 campaign-probe ownership on either SimRalph seat would make the
    -- seat-change UPDATE collide with guard_campaign_capacity_probe_assignment
    -- mid-transaction; refuse with a specific message instead.
    SELECT COUNT(*) INTO v_probe_leases
      FROM copy_path_canary_leases
     WHERE run_id LIKE 'capacity-probe:%' AND released_at IS NULL
       AND expires_at > clock_timestamp()
       AND account IN ('SimRalph-24', 'SimRalph-2');
    IF v_probe_leases > 0 THEN
        RAISE EXCEPTION '#1778 repair refused — % active capacity-probe lease(s) on SimRalph-24/SimRalph-2; wait for the probe to release the seat.',
            v_probe_leases;
    END IF;

    -- Target seat must STILL be free under the new, role-agnostic rule: no
    -- active FTB enrollment and no enabled live_strategies row of any role.
    SELECT NOT EXISTS (
        SELECT 1 FROM forward_test_bench
         WHERE sim_account_id = c_new_seat AND status IN ('testing','graduated')
    ) AND NOT EXISTS (
        SELECT 1 FROM live_strategies
         WHERE sim_account_id = c_new_seat AND is_enabled
    ) INTO v_free;
    IF NOT v_free THEN
        SELECT string_agg(ls.id::text, ', ') INTO v_occupants
          FROM live_strategies ls WHERE ls.sim_account_id = c_new_seat AND ls.is_enabled;
        RAISE EXCEPTION '#1778 repair refused — target seat % is no longer free (enabled rows: %); pick another free bench seat and re-pin this migration.',
            c_new_seat, COALESCE(v_occupants, '<active FTB row>');
    END IF;

    -- The move. Both rows inside the caller's transaction: the bench pipeline
    -- joins FTB and live_strategies on (sim_account_id, winner_id) — they must
    -- keep agreeing.
    UPDATE forward_test_bench
       SET sim_account_id = c_new_seat
     WHERE id = c_collided_ftb AND sim_account_id = c_old_seat;
    GET DIAGNOSTICS v_updated = ROW_COUNT;
    IF v_updated <> 1 THEN
        RAISE EXCEPTION '#1778 repair FAILED — expected to move exactly 1 forward_test_bench row, moved %', v_updated;
    END IF;

    UPDATE live_strategies
       SET sim_account_id = c_new_seat
     WHERE id = c_collided_sid AND sim_account_id = c_old_seat;
    GET DIAGNOSTICS v_updated = ROW_COUNT;
    IF v_updated <> 1 THEN
        RAISE EXCEPTION '#1778 repair FAILED — expected to move exactly 1 live_strategies row, moved %', v_updated;
    END IF;

    RAISE NOTICE '#1778 repair: sid % (Lightning Defender-c013, bench) + FTB % moved seat % SimRalph-24 -> seat % SimRalph-2; holder % (Hyper Tiger-4306, live) keeps its seat.',
        c_collided_sid, c_collided_ftb, c_old_seat, c_new_seat, c_holder_sid;
END $$;

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 3 — no OTHER enabled (seat, base) collision may remain fleet-wide.
-- Installing the guard over a live offender would only hide it until the next
-- enable/seat/size write.
-- ════════════════════════════════════════════════════════════════════════════
DO $$
DECLARE
    v_offenders TEXT;
    v_legacy    TEXT;
BEGIN
    SELECT string_agg(format('seat=%s base=%s sids={%s}', seat, base, sids), '; ' ORDER BY seat, base)
      INTO v_offenders
      FROM (
        SELECT ls.sim_account_id AS seat,
               live_strategies_execution_base(w.instrument_id, ls.contract_size) AS base,
               string_agg(ls.id::text, ',' ORDER BY ls.id) AS sids
          FROM live_strategies ls
          JOIN winners w ON w.id = ls.winner_id
         WHERE ls.is_enabled
           AND live_strategies_execution_base(w.instrument_id, ls.contract_size) IS NOT NULL
         GROUP BY ls.sim_account_id, live_strategies_execution_base(w.instrument_id, ls.contract_size)
        HAVING COUNT(*) > 1
      ) d;

    IF v_offenders IS NOT NULL THEN
        RAISE EXCEPTION '#1778 refused — enabled rows still share execution slots: %. Rebalance them (each seat+base maps to exactly one enabled strategy) before installing the guard.',
            v_offenders;
    END IF;

    -- Record the inert legacy set rather than papering over it: DISABLED rows
    -- emit no signal, own no slot, and are exactly the shape the guard now
    -- refuses to ENABLE.
    SELECT string_agg(format('seat=%s base=%s sids={%s}', seat, base, sids), '; ' ORDER BY seat, base)
      INTO v_legacy
      FROM (
        SELECT ls.sim_account_id AS seat,
               live_strategies_execution_base(w.instrument_id, ls.contract_size) AS base,
               string_agg(ls.id::text, ',' ORDER BY ls.id) AS sids
          FROM live_strategies ls
          JOIN winners w ON w.id = ls.winner_id
         WHERE NOT ls.is_enabled
           AND live_strategies_execution_base(w.instrument_id, ls.contract_size) IS NOT NULL
         GROUP BY ls.sim_account_id, live_strategies_execution_base(w.instrument_id, ls.contract_size)
        HAVING COUNT(*) > 1
      ) d;
    RAISE NOTICE '#1778 precheck: no ENABLED slot collisions remain. Inert disabled duplicates (kept; re-enabling one onto an occupied slot is now refused): %',
        COALESCE(v_legacy, '<none>');
END $$;

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 4 — the guard. Fires on INSERT and on the UPDATEs that can create,
-- resolve, or re-shape a slot claim: seat change, enable/disable, winner
-- change (instrument), contract-size change (effective base). Routine
-- bookkeeping (daily_pnl, current_position, updated_at, verdict columns) never
-- lists those columns, so the guard is never in the per-tick path. A role flip
-- (in-place STEP 6 promotion) does NOT fire it: the promoted row already owns
-- its slot.
-- ════════════════════════════════════════════════════════════════════════════
CREATE OR REPLACE FUNCTION live_strategies_execution_slot_guard_fn()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $fn$
DECLARE
    v_instrument TEXT;
    v_base       TEXT;
    v_others     TEXT;
BEGIN
    -- A disabled row owns no slot.
    IF NOT COALESCE(NEW.is_enabled, FALSE) THEN
        RETURN NEW;
    END IF;

    SELECT w.instrument_id INTO v_instrument
      FROM winners w WHERE w.id = NEW.winner_id;
    v_base := live_strategies_execution_base(v_instrument, NEW.contract_size);

    -- No dispatch slot → nothing to collide (mirrors strategy_execution_base).
    IF v_base IS NULL THEN
        RETURN NEW;
    END IF;

    -- Serialize per seat BEFORE the collision scan: a BEFORE-trigger SELECT
    -- alone runs in READ COMMITTED and two concurrent INSERTs could both see
    -- zero occupants and both commit. Row-locking the sim_accounts row (the
    -- same ordered-lock precedent as the #1100 campaign probe guard) makes the
    -- second writer wait, then re-read with a fresh statement snapshot and see
    -- the first committed row.
    PERFORM 1 FROM sim_accounts sa WHERE sa.id = NEW.sim_account_id FOR UPDATE;

    SELECT string_agg(ls.id::text, ', ' ORDER BY ls.id)
      INTO v_others
      FROM live_strategies ls
      JOIN winners w ON w.id = ls.winner_id
     WHERE ls.sim_account_id = NEW.sim_account_id
       AND ls.is_enabled
       -- Exclude THIS row by id, and exclude the row an INSERT ... ON CONFLICT
       -- (winner_id, sim_account_id) would resolve into (the upsert fires the
       -- BEFORE INSERT trigger before conflict resolution; that row becomes
       -- NEW, it is not a sibling). At most one row can match the second arm —
       -- uniq_live_strategies_winner_seat guarantees it.
       AND ls.id IS DISTINCT FROM NEW.id
       AND NOT (ls.winner_id = NEW.winner_id AND ls.sim_account_id = NEW.sim_account_id)
       AND live_strategies_execution_base(w.instrument_id, ls.contract_size) = v_base;

    IF v_others IS NOT NULL THEN
        RAISE EXCEPTION 'execution_slot_collision: refusing live_strategies.id=% on seat=% base=% — enabled sid(s) % already route there. Each (broker account, execution base) slot must map to exactly one enabled strategy, or exit-fill attribution (#708) defers and an account-wide flatten (#906) cross-closes a sibling. Re-seat this row (refresh_bench picks role-agnostically free seats now) or disable the duplicate. (#1778)',
            COALESCE(NEW.id, -1), NEW.sim_account_id, v_base, v_others
            USING ERRCODE = 'check_violation';
    END IF;

    RETURN NEW;
END;
$fn$;

COMMENT ON FUNCTION live_strategies_execution_slot_guard_fn() IS
    '#1778: an enabled live_strategies row may not share (sim_account_id, execution base) with another enabled row. DB-level backstop for the role-agnostic refresh_bench seat picker; mirrors the #569/#1400 post-market detector semantics. Fires on INSERT and on winner/seat/enable/contract-size UPDATEs only.';

DROP TRIGGER IF EXISTS trg_live_strategies_execution_slot ON live_strategies;
CREATE TRIGGER trg_live_strategies_execution_slot
    BEFORE INSERT OR UPDATE OF winner_id, sim_account_id, is_enabled, contract_size
    ON live_strategies
    FOR EACH ROW EXECUTE FUNCTION live_strategies_execution_slot_guard_fn();

-- ─────────────────────────────────────────────────────────────────────────────
-- Part 5 — post-conditions, including live negative tests. A guard nobody
-- proved bites is not a guard. Negative probes are UPDATE-based (an INSERT
-- probe would trip uq_ev_enabled_bench_winner / uniq_live_strategies_winner_seat
-- with a unique_violation this migration does not handle); every probe rolls
-- itself back, and a guard that FAILS to bite aborts the whole migration so no
-- half-state can commit.
-- ════════════════════════════════════════════════════════════════════════════
DO $$
DECLARE
    v_cnt    INTEGER;
    v_base   TEXT;
    v_bit    BOOLEAN;
BEGIN
    -- Repair landed exactly once, exactly where pinned.
    SELECT COUNT(*) INTO v_cnt
      FROM live_strategies ls
      JOIN winners w ON w.id = ls.winner_id
     WHERE ls.id = 1204 AND ls.sim_account_id = 2 AND ls.role = 'bench' AND ls.is_enabled
       AND live_strategies_execution_base(w.instrument_id, ls.contract_size) = 'SI';
    IF v_cnt <> 1 THEN
        RAISE EXCEPTION '#1778 post-assert FAILED — sid 1204 is not an enabled bench SI row on seat 2';
    END IF;
    SELECT COUNT(*) INTO v_cnt
      FROM live_strategies ls
      JOIN winners w ON w.id = ls.winner_id
     WHERE ls.id = 1105 AND ls.sim_account_id = 41 AND ls.role = 'live'
       AND ls.execution_status = 'execution_verified'
       AND live_strategies_execution_base(w.instrument_id, ls.contract_size) = 'SI';
    IF v_cnt <> 1 THEN
        RAISE EXCEPTION '#1778 post-assert FAILED — sid 1105 is not the verified live SI row on seat 41';
    END IF;
    SELECT COUNT(*) INTO v_cnt
      FROM forward_test_bench WHERE id = 1040 AND sim_account_id = 2 AND status = 'testing';
    IF v_cnt <> 1 THEN
        RAISE EXCEPTION '#1778 post-assert FAILED — FTB 1040 did not land on seat 2 as testing';
    END IF;

    -- Negative test 1 — the #1778 recurrence shape: moving the bench SI row
    -- BACK onto the live holder's seat must RAISE.
    BEGIN
        UPDATE live_strategies SET sim_account_id = 41 WHERE id = 1204;
        v_bit := FALSE;
    EXCEPTION WHEN check_violation THEN
        v_bit := TRUE;
    END;
    IF NOT v_bit THEN
        RAISE EXCEPTION '#1778 post-assert FAILED — the guard ACCEPTED a bench SI row onto seat 41 (the exact #1778 recurrence)';
    END IF;

    -- Negative test 2 — the reverse direction: moving the LIVE holder onto the
    -- bench occupant's seat must RAISE too (the invariant is role-agnostic).
    BEGIN
        UPDATE live_strategies SET sim_account_id = 2 WHERE id = 1105;
        v_bit := FALSE;
    EXCEPTION WHEN check_violation THEN
        v_bit := TRUE;
    END;
    IF NOT v_bit THEN
        RAISE EXCEPTION '#1778 post-assert FAILED — the guard ACCEPTED a live SI row onto occupied seat 2';
    END IF;

    -- Positive test — the contract-size column is adjudicated, and the base
    -- resolution is exactly the detector's: a falsy size (0) hydrates to a
    -- full contract (float(size or 1.0)), a sub-rounding fractional mapped
    -- size owns NO slot (YM @ 0.05 -> int(round(0.5)) = 0), and a mapped
    -- fractional size re-bases onto the micro (YM @ 0.15 -> MYM).
    SELECT live_strategies_execution_base('YM.v.0', 0) INTO v_base;
    IF v_base IS DISTINCT FROM 'YM' THEN
        RAISE EXCEPTION '#1778 post-assert FAILED — falsy-size hydration drifted: YM @0 resolved to % (expected YM)', v_base;
    END IF;
    SELECT live_strategies_execution_base('YM.v.0', 0.05) INTO v_base;
    IF v_base IS NOT NULL THEN
        RAISE EXCEPTION '#1778 post-assert FAILED — banker''s rounding drifted: YM @0.05 resolved to % (expected NULL: round(0.5)=0 owns no slot)', v_base;
    END IF;
    SELECT live_strategies_execution_base('YM.v.0', 0.15) INTO v_base;
    IF v_base IS DISTINCT FROM 'MYM' THEN
        RAISE EXCEPTION '#1778 post-assert FAILED — micro translation drifted: YM @0.15 resolved to % (expected MYM)', v_base;
    END IF;
    SELECT live_strategies_execution_base('SI.v.0', 0.5) INTO v_base;
    IF v_base IS NOT NULL THEN
        RAISE EXCEPTION '#1778 post-assert FAILED — base resolution drifted: SI @0.5 resolved to % (expected NULL: no dispatch slot)', v_base;
    END IF;
    SELECT live_strategies_execution_base('GC.v.0', 0.5) INTO v_base;
    IF v_base IS DISTINCT FROM 'MGC' THEN
        RAISE EXCEPTION '#1778 post-assert FAILED — base resolution drifted: GC @0.5 resolved to % (expected MGC)', v_base;
    END IF;
    SELECT live_strategies_execution_base(w.instrument_id, 1.5) INTO v_base
      FROM live_strategies ls JOIN winners w ON w.id = ls.winner_id WHERE ls.id = 1105;
    IF v_base IS DISTINCT FROM 'SI' THEN
        RAISE EXCEPTION '#1778 post-assert FAILED — base resolution drifted: SI @1.5 resolved to % (expected SI)', v_base;
    END IF;
    UPDATE live_strategies SET contract_size = contract_size WHERE id = 1105;

    -- Positive test — bookkeeping on both money rows still passes (the guard is
    -- not in the per-tick path).
    UPDATE live_strategies
       SET daily_pnl = daily_pnl, current_position = current_position, updated_at = now()
     WHERE id IN (1105, 1204);

    RAISE NOTICE '#1778 COMPLETE — repair applied, guard installed and proven to bite.';
END $$;

COMMIT;
