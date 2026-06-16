-- Issue #641 — [FT-pipeline][P3-A] Session-aware verification guard (#595 cutover).
-- Sibling of #492 (grandfather pin) / #520 (identity pin) / #530 (verdict-evidence epoch),
-- on a NEW identity axis: the trading SESSION window.
--
-- THE HOLE:
--   The #520/#530 guards key the verified-tier identity on (winner_id, sim_account_id) only.
--   But a verdict is also SESSION-specific — the slippage / legality / tight-stop / gap deploy
--   gates (#599) are all measured per session window, so a verdict earned on the OLD window does
--   NOT carry to a NEW one. A nightly re-score that flips a seat's best_session (→ its
--   session_start / session_end / trading_days) is a NEW promotion candidate, NOT a silent
--   re-point of an existing verdict. With session OUTSIDE the guard's identity, an UPDATE that
--   changes only the session window has no winner/sim change → the #520 pin never fires and the
--   #530 epoch never advances → a verdict earned on the OLD window would silently bless a NEW,
--   un-slippage-gated window. Session is an unverified identity axis the guard does not cover.
--
-- THE FIX — make the a-priori verified-tier identity (winner + sim + SESSION):
--   The guard already has THREE identity-sensitive blocks, all keyed on (winner_id, sim_account_id):
--     1. the #530 verdict-evidence epoch (stamps execution_evidence_reset_at on identity change),
--     2. the #520 identity pin (RAISEs when a verified-tier row changes identity), and
--     3. the gf_continuation predicate (a grandfathered continuation requires UNCHANGED identity).
--   This migration computes the a-priori identity-change ONCE into a single boolean
--   v_identity_changed = (winner_id OR sim_account_id OR session_start OR session_end OR
--   trading_days changed) and threads that SAME boolean through all three blocks. So a session
--   change now (a) stamps a fresh evidence epoch (the scorer re-accrues from the change forward,
--   exactly as #530 does for a winner swap), (b) is REJECTED for a verified-tier seat that tries
--   to keep its verdict across the change, and (c) breaks a grandfathered continuation. The
--   identity is the A-PRIORI set (winner + sim + session), not a post-gate subset — the cross-vendor
--   Forge HIGH class flagged on #492/#520. Using ONE boolean keeps a single source of truth so the
--   three blocks cannot drift apart.
--
--   No nightly path silently re-points a verified seat's session: refresh_bench enroll writes the
--   DEFAULT trading_days on INSERT ... ON CONFLICT (winner_id, sim_account_id) and never writes
--   session_start/session_end, scoped WHERE role <> 'live'; promote_live_strategy() flips
--   role/is_enabled only; the #630 picker reads winners.best_session for ELIGIBILITY only. So today
--   NO code path changes an existing seat's session window — this guard is a no-op on the live
--   fleet (every enabled seat has session_start/session_end NULL + trading_days
--   'Mon,Tue,Wed,Thu,Fri') and a DURABLE backstop for the P3 cutover that WILL wire best_session
--   onto a seat: that cutover must drop the seat OUT of the verified tier and re-verify, which the
--   #520 RAISE branches now enforce on the session axis too.
--
-- ADDITIVE / NO COLUMN ADD: session_start (time), session_end (time), trading_days (varchar)
--   ALREADY EXIST on live_strategies (added in the #598/#599 session-window era; confirmed on dora
--   in OBSERVE). This migration adds NO column — it is a pure CREATE OR REPLACE of the guard fn.
--   It DOES assert those three columns exist (the trigger references them; plpgsql is late-bound,
--   so a missing column would only surface at trigger-fire time — the assert fails loudly instead).
--
-- FLAG-GATED (zero live behavior change until cutover): the #520-style RAISE branches stay INSIDE
--   the `IF NOT enforced` gate, so with invariant_enforced=false (the current prod value) they are
--   pure pass-through. The #530 evidence-epoch set stays BEFORE the gate (flag-independent, exactly
--   as #530 ships it — the scorer runs regardless of the flag) but, like #530's winner/sim epoch,
--   fires ONLY on a session change, which no application code performs on an existing row today, so
--   it is a no-op on the live fleet now.
--
-- GUARD-DRIFT SAFE: this changes ONLY the three identity conditions from the inline
--   winner/sim test to the v_identity_changed boolean (a strict WIDENING — every winner/sim term
--   is preserved, session is added) and updates the three message strings to name the session
--   axis. The #520 RAISE messages keep the literal 'identity pin (#520)' / 'leaving grandfathered'
--   / 'staying execution_verified' substrings and the cross-product message keeps
--   'UNCHANGED winner_id' so existing harness assertions still match. No transition-legality,
--   TTL, cfg_missing, edge_validated, or advisory-lock logic is touched.
--
-- Idempotent (CREATE OR REPLACE FUNCTION + DROP/CREATE TRIGGER). Self-verifying (final DO block
-- RAISEs if the session pin or any prior guard term is not installed — structural, no row writes;
-- behavioural assertions live in scripts/__tests__/migrate_ft_verification_pipeline.test.sh).
--
-- NOT auto-applied by the PR that lands it. Apply on dora deliberately (after #530). No
-- schema-snapshot refresh needed (pure CREATE OR REPLACE FUNCTION; no column change):
--   cat scripts/migrate_2026-06-16_session_aware_verification_guard.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -"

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

    -- ── Cross-product invariant (INSERT + UPDATE) ──
    IF NEW.role = 'live' AND NEW.is_enabled = TRUE THEN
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

-- Trigger definition unchanged (re-assert idempotently in case of fresh installs).
DROP TRIGGER IF EXISTS trg_live_strategies_verification_guard ON live_strategies;
CREATE TRIGGER trg_live_strategies_verification_guard
    BEFORE INSERT OR UPDATE ON live_strategies
    FOR EACH ROW EXECUTE FUNCTION live_strategies_verification_guard_fn();

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Verify — self-check the #641 session pin is installed (source-level, no row writes).
-- ─────────────────────────────────────────────────────────────────────────
-- Structural-only, mirroring #530/#520/#492's self-verify: asserts the three session columns the
-- guard references EXIST (plpgsql is late-bound, so a missing column would only surface at
-- trigger-fire time — fail loudly here instead), the live function body carries the a-priori
-- identity boolean keyed on all three session columns, AND still carries every prior guard term
-- (#530 epoch, both #520 identity-pin branches, the cross-product UNCHANGED-identity message) — so
-- the CREATE OR REPLACE did not silently drop a guard term (the composite-guard-drift class). We do
-- NOT run a behavioural row probe here — minting a live_strategies row inside the migration is
-- fragile against schema NOT NULLs on prod and could abort the apply. The behavioural assertions
-- (session change → epoch stamped + verified-tier RAISE + gf_continuation broken; flag-off
-- pass-through; legit winner-unchanged scorer path preserved) live in the ephemeral-postgres
-- harness scripts/__tests__/migrate_ft_verification_pipeline.test.sh.
DO $$
DECLARE
    src TEXT;
    n_col INT;
BEGIN
    -- The three session-identity columns the guard now references MUST exist.
    SELECT COUNT(*) INTO n_col FROM information_schema.columns
     WHERE table_name='live_strategies' AND table_schema='public'
       AND column_name IN ('session_start', 'session_end', 'trading_days');
    IF n_col <> 3 THEN
        RAISE EXCEPTION '#641 session-aware guard FAILED — live_strategies missing one of session_start/session_end/trading_days (found % of 3); the guard references all three', n_col;
    END IF;

    SELECT pg_get_functiondef('live_strategies_verification_guard_fn()'::regprocedure) INTO src;

    -- #641: the a-priori identity boolean must key on all three session columns.
    IF src NOT LIKE '%v_identity_changed%' THEN
        RAISE EXCEPTION '#641 session-aware guard FAILED — verification guard fn missing the v_identity_changed a-priori identity boolean';
    END IF;
    IF src NOT LIKE '%NEW.session_start  IS DISTINCT FROM OLD.session_start%'
       OR src NOT LIKE '%NEW.session_end    IS DISTINCT FROM OLD.session_end%'
       OR src NOT LIKE '%NEW.trading_days   IS DISTINCT FROM OLD.trading_days%' THEN
        RAISE EXCEPTION '#641 session-aware guard FAILED — a-priori identity does not include all three session columns (session_start/session_end/trading_days)';
    END IF;
    IF src NOT LIKE '%session-aware #641%' THEN
        RAISE EXCEPTION '#641 session-aware guard FAILED — identity-pin RAISE messages not extended to the session axis';
    END IF;

    -- Guard-drift check: every prior guard term must still be intact after the CREATE OR REPLACE.
    IF src NOT LIKE '%Verdict-evidence epoch (#530%'
       OR src NOT LIKE '%NEW.execution_evidence_reset_at := NOW()%' THEN
        RAISE EXCEPTION '#641 session-aware guard FAILED — #530 verdict-evidence-epoch block was dropped (guard drift)';
    END IF;
    IF src NOT LIKE '%identity pin (#520)%'
       OR src NOT LIKE '%leaving grandfathered%' OR src NOT LIKE '%staying execution_verified%' THEN
        RAISE EXCEPTION '#641 session-aware guard FAILED — #520 identity-pin branch was dropped (guard drift)';
    END IF;
    IF src NOT LIKE '%UNCHANGED winner_id%' THEN
        RAISE EXCEPTION '#641 session-aware guard FAILED — gf_continuation UNCHANGED-identity message was dropped (guard drift)';
    END IF;
    IF src NOT LIKE '%illegal execution_status transition%' THEN
        RAISE EXCEPTION '#641 session-aware guard FAILED — transition-legality guard was dropped (guard drift)';
    END IF;
    RAISE NOTICE '#641 session-aware guard OK — a-priori verified-tier identity is winner+sim+session; epoch/#520-pin/gf_continuation all key on v_identity_changed (prior guard terms intact)';
END $$;

COMMIT;
