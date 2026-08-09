-- Issue #1496 — promotion-only live-strategy verification guard re-arm.
--
-- THE HOLE:
--   The cross-product invariant ran on every INSERT and UPDATE of an enabled live seat.
--   Routine housekeeping (for example risk_daily_reset daily_pnl updates) therefore re-
--   adjudicated the seat against its winner's CURRENT edge_status. A nightly rescore
--   that demoted a winner turned that unrelated bookkeeping write into a trigger exception,
--   crash-looping ralph-live (485 fatal restarts over ~9h on 2026-08-07).
--
-- THE FIX:
--   Keep every existing evidence, identity-pin, and transition-legality guard intact, but
--   run the cross-product invariant only for promotion-shaped writes: INSERT into live, a
--   role/is_enabled move into live, a verified-tier identity change, or an execution-status
--   transition. The guard can therefore prevent a promotion onto an unvalidated winner
--   without making routine executor bookkeeping depend on a winner's later rescore.
--
-- WHAT DELIBERATELY STAYS OPEN — read this before applying:
--   1. A seat whose winner is demoted AFTER it went live now keeps trading until something
--      demotes the SEAT. The guard no longer stops it, by design: a trigger can only object
--      by aborting the caller's transaction, and the caller here is the executor's risk
--      bookkeeping. Detection moves to ft_live_seats_unvalidated_winner below plus the L3
--      fidelity monitor.
--   2. SAME REDUCTION APPLIES TO THE GRANDFATHER TTL. Before this change an EXPIRED
--      grandfather exemption RAISEd on the next UPDATE of any kind; now it RAISEs only on a
--      promotion-shaped write. That is deliberate — a calendar expiry converting a routine
--      daily_pnl reset into a crash loop is the identical failure mode #1496 is about — but
--      it IS a protection this migration removes on the housekeeping path, so the view below
--      is widened to surface expired grandfather continuations too, NOT just demoted winners.
--      (No live exposure today: all 20 enabled seats are execution_verified, and
--      grandfather_cutover_at 2026-07-15 + ttl 60d does not lapse until 2026-09-13.)
--
-- THE RE-ARM IS PART OF THIS MIGRATION, ON PURPOSE:
--   ft_pipeline_config.invariant_enforced was forced OFF on 2026-08-07 12:55 UTC to break the
--   crash loop, and has been OFF since — the money-path guard is suspended. Re-arming it under
--   the OLD guard recreates the crash loop on the next demotion, so the guard fix and the
--   re-arm must land in ONE transaction. This migration does both. It is otherwise
--   structural-only: no live_strategies row is written or probed here.
--
-- PROVENANCE: the function body below is the #641 session-aware definition
--   (scripts/migrate_2026-06-16_session_aware_verification_guard.sql) verbatim, with exactly
--   one change — the new v_promotion boolean and the `IF v_promotion AND ...` gate on the
--   cross-product invariant. The #530 evidence epoch, the #520/#641 identity pin, the
--   transition-legality table, the grandfather continuation/TTL logic, the cfg_missing
--   fail-closed branch, and every RAISE message string are byte-identical to #641. Read that
--   file for the rationale behind each of those blocks; it is not restated here.
--
-- NOT auto-applied by the PR that lands it. Apply deliberately, and prefer a CLOSED market:
-- this migration writes ft_pipeline_config and (only if the trigger is somehow absent) would
-- take ACCESS EXCLUSIVE on live_strategies. No schema-snapshot refresh is needed for the
-- function (pure CREATE OR REPLACE), but the NEW VIEW does change the catalog — refresh the
-- snapshot after applying (scripts/systemd/ralph-schema-snapshot-refresh).
--   cat scripts/migrate_2026-08-09_1496_guard_promotion_only.sql \
--     | ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -f -"

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. Verification guard rewrite — extends the verified-tier identity to the session window.
-- Everything except the new a-priori-identity boolean and the three identity conditions/messages
-- is the #530 definition (which itself is #492 + the #520 identity-pin block + the #530 epoch).
-- ─────────────────────────────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION live_strategies_verification_guard_fn() RETURNS TRIGGER AS $$
DECLARE
    enforced     BOOLEAN;
    cutover_at   TIMESTAMP WITHOUT TIME ZONE;
    ttl_days     INTEGER;
    cfg_missing  BOOLEAN := FALSE;
    w_edge       VARCHAR;
    legal        BOOLEAN;
    gf_continuation BOOLEAN;
    gf_unexpired    BOOLEAN;
    v_identity_changed BOOLEAN := FALSE;   -- #641: a-priori verified-tier identity = winner + sim + SESSION window
    v_promotion  BOOLEAN := TRUE;   -- #1496: is this write a promotion, or housekeeping?
BEGIN
    -- ── A-priori verified-tier identity (#641): winner + sim + SESSION window. ──
    -- The #520 identity pin and the #530 evidence epoch keyed identity on (winner_id,
    -- sim_account_id) only. But the verified tier is ALSO session-specific: a verdict is earned
    -- under a SPECIFIC session window (the #599 slippage/legality/tight-stop/gap deploy gates are
    -- all per-session), so a nightly re-score that flips best_session — i.e. changes the seat's
    -- session_start / session_end / trading_days — is a NEW promotion candidate, not a silent
    -- re-point of an existing verdict. Compute the a-priori identity-change ONCE (UPDATE only; OLD
    -- is NULL on INSERT) so the epoch (#530), the identity pin (#520), and the grandfather
    -- continuation all key on the SAME identity — the a-priori set, NOT a post-gate subset (the
    -- cross-vendor Forge HIGH class on #492/#520). session_start/session_end/trading_days already
    -- exist on live_strategies; this migration adds NO column. IS DISTINCT FROM is NULL-safe
    -- (session_start/session_end are nullable; trading_days is NOT NULL but use the same operator).
    IF TG_OP = 'UPDATE' THEN
        v_identity_changed := (NEW.winner_id      IS DISTINCT FROM OLD.winner_id
                            OR NEW.sim_account_id IS DISTINCT FROM OLD.sim_account_id
                            OR NEW.session_start  IS DISTINCT FROM OLD.session_start
                            OR NEW.session_end    IS DISTINCT FROM OLD.session_end
                            OR NEW.trading_days   IS DISTINCT FROM OLD.trading_days);
    END IF;

    -- ── Verdict-evidence epoch (#530, extended #641 to the session window): ──
    -- The scorer (execution_verify.py) RECOMPUTES each run from live_positions over a rolling
    -- window and OVERWRITES the stored counts, so zeroing the stored columns here would be
    -- cosmetic — the next run would re-accrue the verdict from fills earned under the OLD identity
    -- (winner, seat, OR session window). Instead, stamp a per-seat epoch on ANY identity change;
    -- the scorer floors its window at GREATEST(window_start, execution_evidence_reset_at), so only
    -- post-change fills can count. Placed BEFORE the `IF NOT enforced` gate ON PURPOSE: the scorer
    -- runs regardless of the flag, so the epoch must advance whether or not enforcement is on. This
    -- is data coordination, not enforcement (no RAISE), and fires ONLY on an identity change —
    -- which no application code performs on an existing row — so it is a no-op on the live fleet today.
    IF TG_OP = 'UPDATE' AND v_identity_changed THEN
        NEW.execution_evidence_reset_at := NOW();
    END IF;

    SELECT invariant_enforced, grandfather_cutover_at, grandfather_ttl_days
      INTO enforced, cutover_at, ttl_days
      FROM ft_pipeline_config WHERE id = TRUE;
    IF NOT FOUND THEN
        -- Money-gate FAIL-CLOSED: a missing config row is abnormal; err toward ENFORCING.
        -- (Forge #3) We must NOT treat the grandfather exemption as "never-expire" here — that
        -- would let DELETE-ing the config row REVIVE an already-expired exemption (fail-OPEN for
        -- expired grandfather continuations). cfg_missing forces grandfather exemptions to be
        -- treated as EXPIRED below; the verified+edge_validated path is unaffected.
        RAISE WARNING 'FT-pipeline: ft_pipeline_config row missing — failing CLOSED (enforcing invariant, grandfather exemptions treated EXPIRED)';
        enforced := TRUE;
        cfg_missing := TRUE;
        cutover_at := NULL;
        ttl_days := 0;
    END IF;

    IF NOT enforced THEN
        RETURN NEW;          -- staged: flag off → pass-through (the epoch set above still applies)
    END IF;

    -- ── Identity pin (#520, extended #641 to the session window): a verdict is strategy-AND-session-specific. ──
    -- gf_continuation (in the cross-product block below) already forbids an identity change while a
    -- row STAYS grandfathered. This closes the two remaining identity-swap paths the #492 Forge
    -- re-audit flagged (MED): (a) a grandfathered seat transitioning OUT (e.g.
    -- grandfathered→execution_verified) with a changed identity — the verified branch only re-checks
    -- the NEW winner is edge_validated, not that it is the SAME strategy+session the seat was
    -- grandfathered with; and (b) the follow-on write where an already-execution_verified seat
    -- changes its identity (winner, seat, OR session window) while STAYING execution_verified,
    -- inheriting a verdict earned by another strategy/session. In both cases the identity must not
    -- move while carrying a verified-tier verdict: an identity change must drop the row OUT of the
    -- verified tier (to verifying/pending/exec_failed/quarantined) so the new strategy/session is
    -- re-verified from scratch. #641 adds the session window to v_identity_changed, so a best_session
    -- re-point is gated identically to a winner swap. (Placed after the enforced gate, so flag-off
    -- = pass-through.)
    IF TG_OP = 'UPDATE' AND v_identity_changed THEN
        IF OLD.execution_status = 'grandfathered'
           AND NEW.execution_status IS DISTINCT FROM 'grandfathered' THEN
            RAISE EXCEPTION
                'FT-pipeline identity pin (#520) [session-aware #641]: a grandfathered seat may not change winner_id/sim_account_id/session window while leaving grandfathered (live_strategies.id=%): verification is strategy-AND-session-specific. Walk it onto verifying with the SAME winner+session (begin_grandfather_verification), or enroll a fresh seat for the new winner/session.',
                NEW.id;
        END IF;
        IF OLD.execution_status = 'execution_verified'
           AND NEW.execution_status = 'execution_verified' THEN
            RAISE EXCEPTION
                'FT-pipeline identity pin (#520) [session-aware #641]: an execution_verified seat may not change winner_id/sim_account_id/session window while staying execution_verified (live_strategies.id=%): a winner/seat/session change must first re-enter verifying so the new strategy/session is re-verified.',
                NEW.id;
        END IF;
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

    -- ── #1496: promotion-shaped writes only. ────────────────────────────────
    -- A write is a PROMOTION when it puts a seat INTO (or moves it WITHIN) the live tier:
    --   * any INSERT of a live+enabled row,
    --   * an UPDATE where the row was NOT already live+enabled (role or is_enabled moved in),
    --   * an UPDATE that changes the verified-tier identity (winner / sim / session), or
    --   * an UPDATE that changes execution_status (a tier transition).
    -- Everything else is HOUSEKEEPING on a seat that is already live: daily_pnl resets,
    -- last_signal_at, cumulative counters. Those must NOT be adjudicated against the
    -- winner's CURRENT edge_status, because a nightly re-score that demotes a live winner
    -- would otherwise convert a scoring event into a total money-path outage — which is
    -- exactly what happened on 2026-08-07 (485 fatal ralph-live restarts over ~9h, issue
    -- #1496). The guard exists to stop a seat being PROMOTED onto an unvalidated winner;
    -- it was never meant to be a runtime assertion re-evaluated on every bookkeeping write.
    IF TG_OP = 'UPDATE' THEN
        v_promotion := (OLD.role IS DISTINCT FROM 'live'
                     OR OLD.is_enabled IS DISTINCT FROM TRUE
                     OR v_identity_changed
                     OR NEW.execution_status IS DISTINCT FROM OLD.execution_status);
    END IF;

    -- ── Cross-product invariant (promotion-shaped INSERT + UPDATE only, #1496) ──
    IF v_promotion AND NEW.role = 'live' AND NEW.is_enabled = TRUE THEN
        IF NEW.execution_status = 'grandfathered' THEN
            -- CONTINUATION check: only an UPDATE of a seat that was ALREADY live+enabled
            -- (not a re-enable, not a fresh INSERT) may ride the grandfather exemption — AND
            -- (Forge #1, extended #641) its identity must be UNCHANGED across winner_id,
            -- sim_account_id AND the session window. Without pinning these, a grandfathered
            -- continuation could swap to an unvalidated winner (a live seat trading an unverified
            -- strategy) or re-point onto a NEW, un-slippage-gated session window; the verified branch
            -- re-checks edge_status but the grandfather branch does not, so the seat's full identity
            -- must not move on a continuation. NOT v_identity_changed ⟺ winner + sim + session all
            -- unchanged (a strict widening of the prior winner+sim-only continuation pin).
            gf_continuation := (TG_OP = 'UPDATE'
                                AND OLD.role = 'live'
                                AND OLD.is_enabled = TRUE
                                AND OLD.execution_status = 'grandfathered'
                                AND NOT v_identity_changed);
            -- TTL check: unexpired when cutover not yet stamped, or TTL disabled (<=0), or still
            -- within the cutover_at + ttl window — but NEVER when the config row is missing
            -- (cfg_missing, Forge #3) so a deleted config can't un-expire a lapsed exemption.
            gf_unexpired := (NOT cfg_missing
                             AND (cutover_at IS NULL
                                  OR ttl_days IS NULL
                                  OR ttl_days <= 0
                                  OR NOW() <= cutover_at + make_interval(days => ttl_days)));
            IF gf_continuation AND gf_unexpired THEN
                NULL;   -- honored: routine UPDATE of an unexpired pre-existing live seat
            ELSIF NOT gf_continuation THEN
                RAISE EXCEPTION
                    'FT-pipeline invariant: grandfathered exemption is honored only as a CONTINUATION of an already-live+enabled seat with UNCHANGED winner_id/sim_account_id/session window (live_strategies.id=%): a re-enable (is_enabled false->true), a fresh INSERT, a winner/seat swap, or a session re-point must reach execution_verified (edge_validated winner) first — run begin_grandfather_verification() to walk it onto the real path',
                    NEW.id;
            ELSE
                RAISE EXCEPTION
                    'FT-pipeline invariant: grandfather exemption EXPIRED for live_strategies.id=% (cutover_at=% + ttl=% days). It must reach execution_verified (edge_validated winner) now — run begin_grandfather_verification() to walk it onto the real path',
                    NEW.id, cutover_at, ttl_days;
            END IF;
        ELSIF NEW.execution_status = 'execution_verified' THEN
            SELECT edge_status INTO w_edge FROM winners WHERE id = NEW.winner_id;
            IF w_edge IS DISTINCT FROM 'edge_validated' THEN
                RAISE EXCEPTION
                    'FT-pipeline invariant: live+enabled live_strategies.id=% requires its winner edge_validated (winner_id=% has edge_status=%)',
                    NEW.id, NEW.winner_id, COALESCE(w_edge, '<no winner row>');
            END IF;
        ELSE
            RAISE EXCEPTION
                'FT-pipeline invariant: live+enabled live_strategies.id=% requires execution_status=execution_verified (with an edge_validated winner); grandfathered is honored only as an unexpired continuation of a pre-existing seat (got execution_status=%)',
                NEW.id, NEW.execution_status;
        END IF;
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Trigger definition unchanged. CREATE only when ABSENT — an unconditional
-- DROP/CREATE takes ACCESS EXCLUSIVE on live_strategies, which would block the live
-- executor's risk bookkeeping for the length of the transaction. The trigger already
-- points at the function by name, so CREATE OR REPLACE FUNCTION above is sufficient to
-- swap the body; re-creating the trigger buys nothing on an installed database and is
-- kept only so a fresh install still ends up wired.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
         WHERE tgrelid = 'live_strategies'::regclass
           AND tgname  = 'trg_live_strategies_verification_guard'
           AND NOT tgisinternal
    ) THEN
        CREATE TRIGGER trg_live_strategies_verification_guard
            BEFORE INSERT OR UPDATE ON live_strategies
            FOR EACH ROW EXECUTE FUNCTION live_strategies_verification_guard_fn();
        RAISE NOTICE '#1496: verification-guard trigger was ABSENT — created it';
    END IF;
END $$;

-- Replacement observability for enforcement the guard no longer performs on housekeeping
-- writes. Deliberately NOT limited to demoted winners: it surfaces every enabled live seat
-- that would FAIL the cross-product invariant if it were re-adjudicated right now, which is
-- exactly the set the guard used to catch on any UPDATE. Three failing shapes:
--   * execution_verified with a winner that is not edge_validated (the #1496 demotion case),
--   * grandfathered past its TTL (the calendar case — see WHAT DELIBERATELY STAYS OPEN #2),
--   * any other execution_status while live+enabled (never legal for an enabled seat).
CREATE OR REPLACE VIEW ft_live_seats_unvalidated_winner AS
SELECT ls.id            AS live_strategy_id,
       ls.winner_id,
       ls.execution_status,
       w.name           AS winner_name,
       w.edge_status,
       w.edge_gate_version,
       w.edge_rescore_batch,
       w.oos_expectancy,
       w.oos_ci_low,
       w.oos_trade_count,
       CASE
         WHEN ls.execution_status = 'execution_verified' THEN 'winner_not_edge_validated'
         WHEN ls.execution_status = 'grandfathered'      THEN 'grandfather_exemption_expired'
         ELSE 'execution_status_not_verified'
       END AS failing_invariant
  FROM live_strategies ls
  JOIN winners w ON w.id = ls.winner_id
  -- LEFT, not CROSS: a missing ft_pipeline_config row must not empty the whole view.
  -- CROSS JOIN LATERAL would silently return zero rows for every seat — fail-OPEN
  -- observability, and the config row going missing is precisely when you want to look.
  LEFT JOIN LATERAL (
      SELECT cfg.grandfather_cutover_at, cfg.grandfather_ttl_days
        FROM ft_pipeline_config cfg WHERE cfg.id = TRUE
  ) c ON TRUE
 WHERE ls.role = 'live'
   AND ls.is_enabled = TRUE
   AND (
        (ls.execution_status = 'execution_verified'
         AND w.edge_status IS DISTINCT FROM 'edge_validated')
     OR (ls.execution_status = 'grandfathered'
         AND c.grandfather_cutover_at IS NOT NULL
         AND c.grandfather_ttl_days > 0
         AND NOW() > c.grandfather_cutover_at + make_interval(days => c.grandfather_ttl_days))
     OR ls.execution_status NOT IN ('execution_verified', 'grandfathered')
   );

-- #1496: must follow the CREATE OR REPLACE in this same transaction.
UPDATE ft_pipeline_config
   SET invariant_enforced = TRUE,
       updated_at = NOW(),
       notes = COALESCE(notes, '') || E'\n2026-08-09 issue #1496: RE-ARMED invariant_enforced=true, atomically with the promotion-only guard fix. The 2026-08-07 disarm was forced by the guard adjudicating routine housekeeping UPDATEs (risk_daily_reset) against the winner''s current edge_status; the guard now only adjudicates promotion-shaped writes, so a nightly demotion can no longer crash-loop ralph-live. Demoted-but-live seats are observable via ft_live_seats_unvalidated_winner.'
 WHERE id = TRUE;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Verify — source and observability assertions only; no live row writes.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    src TEXT;
    n_unvalidated BIGINT;
    v_enforced BOOLEAN;
BEGIN
    IF to_regprocedure('live_strategies_verification_guard_fn()') IS NULL THEN
        RAISE EXCEPTION '#1496 promotion-only guard FAILED — live_strategies_verification_guard_fn() is missing';
    END IF;
    SELECT pg_get_functiondef('live_strategies_verification_guard_fn()'::regprocedure) INTO src;
    IF src NOT LIKE '%v_promotion%' THEN
        RAISE EXCEPTION '#1496 promotion-only guard FAILED — function source is missing v_promotion';
    END IF;
    IF to_regclass('ft_live_seats_unvalidated_winner') IS NULL THEN
        RAISE EXCEPTION '#1496 promotion-only guard FAILED — ft_live_seats_unvalidated_winner view is missing';
    END IF;
    SELECT invariant_enforced INTO v_enforced FROM ft_pipeline_config WHERE id = TRUE;
    IF v_enforced IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION '#1496 promotion-only guard FAILED — ft_pipeline_config.invariant_enforced is not TRUE';
    END IF;
    SELECT COUNT(*) INTO n_unvalidated FROM ft_live_seats_unvalidated_winner;
    RAISE NOTICE '#1496 promotion-only guard OK — invariant re-armed; % enabled live seat(s) ride a non-validated winner (monitor via ft_live_seats_unvalidated_winner + L3 fidelity)', n_unvalidated;
END $$;

COMMIT;
