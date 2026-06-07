-- Issue #492 — [FT-pipeline P1] Pre-cutover hardening (deferred from #485 review)
-- Hardens the #485 split-table verification machine BEFORE the P5 cutover flips
-- ft_pipeline_config.invariant_enforced. None of this is reachable on the running
-- fleet today (the flag ships FALSE and the executor predicate is unchanged); this
-- migration makes illegal states harder to represent and closes the grandfather
-- re-enable hole the #485 5-reviewer gate flagged (Forge #3, type-design #1/#2/#3).
--
-- WHAT THIS DOES (all additive, idempotent, self-verifying):
--   1. Defensive backfills so the new CHECKs can be added without violating rows.
--   2. Schema-level invariant CHECKs (type-design #2/#3): make
--        execution_verified ⇒ execution_verified_at NOT NULL, and
--        exec_failed        ⇒ fail_reason NOT NULL
--      true at the column level — not only via the trigger.
--   3. live_strategies.winner_id → winners.id FK (type-design #1) — probes for
--      orphans first and RAISEs (never silently skips) so the split-table join is
--      structurally guaranteed.
--   4. ft_pipeline_config.grandfather_ttl_days — the grandfather exemption now EXPIRES.
--   5. Verification guard rewrite (Forge #3): the grandfathered exemption is honored
--      ONLY for a CONTINUATION of an already-live+enabled seat AND only while the TTL
--      is unexpired. A re-enable (is_enabled false→true) or an expired exemption is NO
--      longer a free pass — the seat must reach execution_verified (with edge_validated
--      winner) like any other. This closes the "toggled false→true re-enters live with
--      no verification, indefinitely" hole.
--   6. begin_grandfather_verification() — the forced-verification path: deliberately
--      walks named grandfathered seats onto the real verifying→execution_verified path
--      (takes them offline, gotcha #83-guarded, single-writer, scoped, capped).
--
-- SAFETY POSTURE (why this is safe to apply to the running fleet):
--   * The CHECKs + FK are column-level and ALWAYS active, but every currently-written
--     row already satisfies them (the P2 scorer sets execution_verified_at alongside
--     execution_verified, and fail_reason alongside exec_failed — execution_verify.py
--     _persist; §1 backfills any legacy NULLs defensively). The FK only binds if there
--     are zero orphan winner_ids (probed + RAISEd, never silently added NOT VALID).
--   * The grandfather TTL/re-enable changes live INSIDE the guard fn, which is still
--     gated behind invariant_enforced (default FALSE) — so with the flag off this whole
--     migration changes ZERO behavior on the live fleet (no outage), exactly like #485.
--   * The TTL is measured from grandfather_cutover_at (set at the deliberate cutover op),
--     defaults to 60 days, and only an EXPIRED or RE-ENABLED grandfathered seat is gated.
--     The 7 continuously-live grandfathered seats keep passing routine UPDATEs until the
--     operator either verifies them (begin_grandfather_verification → scorer) or the TTL
--     lapses — a deliberate, far-future, runbook-surfaced forcing function, never a
--     surprise same-day outage.
--
-- Idempotent — safe to re-run (ADD COLUMN IF NOT EXISTS / pg_constraint guard /
-- CREATE OR REPLACE). Self-verifying (final DO block RAISEs on bad install state).
--
-- NOT auto-applied by the PR that lands it. Apply on dora deliberately (after #485),
-- then refresh scripts/__tests__/fixtures/dora_schema_snapshot.txt:
--   cat scripts/migrate_2026-06-07_ft_p1_hardening.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -"

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. Defensive backfills — so §2's CHECKs can be added without a violating row.
-- ─────────────────────────────────────────────────────────────────────────
-- The P2 scorer (execution_verify.py _persist) always sets execution_verified_at
-- together with execution_status='execution_verified', and fail_reason together with
-- 'exec_failed'. These backfills only touch a row if a legacy/manual write left the
-- companion column NULL — a latent bug the CHECK is meant to make unrepresentable.
UPDATE live_strategies
   SET execution_verified_at = COALESCE(execution_verified_at, updated_at, NOW())
 WHERE execution_status = 'execution_verified'
   AND execution_verified_at IS NULL;

UPDATE live_strategies
   SET fail_reason = COALESCE(fail_reason, 'backfilled (#492): fail_reason was NULL pre-CHECK')
 WHERE execution_status = 'exec_failed'
   AND fail_reason IS NULL;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Schema-level invariant CHECKs (type-design #2/#3) — illegal states
--    unrepresentable at the column level, independent of the trigger.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
BEGIN
    -- conrelid-scoped guards (Forge #5): match on the constraint's OWNING relation, not the
    -- global conname, so a same-named constraint on another table can't make us skip the add.
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'live_strategies_verified_at_chk'
                      AND conrelid = 'live_strategies'::regclass) THEN
        ALTER TABLE live_strategies
            ADD CONSTRAINT live_strategies_verified_at_chk
            CHECK (execution_status <> 'execution_verified' OR execution_verified_at IS NOT NULL);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'live_strategies_fail_reason_chk'
                      AND conrelid = 'live_strategies'::regclass) THEN
        ALTER TABLE live_strategies
            ADD CONSTRAINT live_strategies_fail_reason_chk
            CHECK (execution_status <> 'exec_failed' OR fail_reason IS NOT NULL);
    END IF;
END $$;

-- ─────────────────────────────────────────────────────────────────────────
-- 3. live_strategies.winner_id → winners.id FK (type-design #1).
-- ─────────────────────────────────────────────────────────────────────────
-- The split-table model joins live_strategies.winner_id to winners.id on every
-- promote/invariant check. Make the join structurally sound. winner_id is nullable
-- (FK permits NULLs); only a non-NULL value that has no matching winner is an orphan,
-- which must be fixed by hand BEFORE the constraint — so we probe + RAISE rather than
-- add NOT VALID and silently let the orphan persist.
DO $$
DECLARE
    n_orphan INT;
    sample   TEXT;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'live_strategies_winner_id_fkey'
                      AND conrelid = 'live_strategies'::regclass) THEN
        SELECT COUNT(*),
               COALESCE(string_agg(DISTINCT ls.id::text, ',' ORDER BY ls.id::text), '')
          INTO n_orphan, sample
          FROM live_strategies ls
         WHERE ls.winner_id IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM winners w WHERE w.id = ls.winner_id);
        IF n_orphan > 0 THEN
            RAISE EXCEPTION
                '#492 FK refused — % live_strategies rows have an orphan winner_id (no matching winners.id). Fix these ids first: %',
                n_orphan, sample;
        END IF;
        ALTER TABLE live_strategies
            ADD CONSTRAINT live_strategies_winner_id_fkey
            FOREIGN KEY (winner_id) REFERENCES winners(id);
    END IF;
END $$;

-- ─────────────────────────────────────────────────────────────────────────
-- 4. ft_pipeline_config.grandfather_ttl_days — the exemption now expires.
-- ─────────────────────────────────────────────────────────────────────────
-- TTL is measured from grandfather_cutover_at (the deliberate cutover timestamp).
-- 60 days gives ample runway to verify the pre-existing live seats. A NULL/<=0 TTL
-- means "never expires" (back-compat escape hatch); a NULL grandfather_cutover_at
-- means the cutover hasn't happened yet, so the exemption is fully valid.
ALTER TABLE ft_pipeline_config
    ADD COLUMN IF NOT EXISTS grandfather_ttl_days INTEGER NOT NULL DEFAULT 60;

-- Bound the TTL (Forge #4): an unbounded value would overflow make_interval(days => N) and
-- could outage a routine continuation. 0..36500 (≈100 yrs); 0 = never-expire escape hatch.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'ft_pipeline_config_grandfather_ttl_days_chk'
                      AND conrelid = 'ft_pipeline_config'::regclass) THEN
        ALTER TABLE ft_pipeline_config
            ADD CONSTRAINT ft_pipeline_config_grandfather_ttl_days_chk
            CHECK (grandfather_ttl_days BETWEEN 0 AND 36500);
    END IF;
END $$;

-- ─────────────────────────────────────────────────────────────────────────
-- 5. Verification guard rewrite — grandfather exemption = CONTINUATION + unexpired.
-- ─────────────────────────────────────────────────────────────────────────
-- Same gating (invariant_enforced) and same verified/edge_validated path as #485;
-- the ONLY change is the grandfathered branch. The exemption is honored only when:
--   (a) this is a CONTINUATION — the seat was ALREADY role='live' AND is_enabled
--       (OLD), i.e. a routine UPDATE of a live grandfathered seat — NOT a re-enable
--       (is_enabled false→true), AND
--   (b) the exemption has NOT expired (cutover_at NULL, or now() within the TTL window,
--       or TTL <= 0 meaning never-expire).
-- A re-enable or an expired exemption falls through to the normal requirement:
-- execution_status='execution_verified' with an edge_validated winner. This closes the
-- "grandfathered row toggled is_enabled false→true re-enters live unverified" hole and
-- makes the exemption time-bounded (forces the seats onto the real path).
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
BEGIN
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
        RETURN NEW;          -- staged: flag off → pure pass-through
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
            -- (Forge #1) its identity must be UNCHANGED. Without pinning winner_id, a grandfathered
            -- continuation could swap to an unvalidated winner (a live seat trading an unverified
            -- strategy); the verified branch re-checks edge_status but the grandfather branch does
            -- not, so the seat's winner_id (and sim_account_id) must not move on a continuation.
            gf_continuation := (TG_OP = 'UPDATE'
                                AND OLD.role = 'live'
                                AND OLD.is_enabled = TRUE
                                AND OLD.execution_status = 'grandfathered'
                                AND NEW.winner_id      IS NOT DISTINCT FROM OLD.winner_id
                                AND NEW.sim_account_id IS NOT DISTINCT FROM OLD.sim_account_id);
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
                    'FT-pipeline invariant: grandfathered exemption is honored only as a CONTINUATION of an already-live+enabled seat with UNCHANGED winner_id/sim_account_id (live_strategies.id=%): a re-enable (is_enabled false->true), a fresh INSERT, or a winner/seat swap must reach execution_verified (edge_validated winner) first — run begin_grandfather_verification() to walk it onto the real path',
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
-- 6. begin_grandfather_verification() — the forced-verification path.
-- ─────────────────────────────────────────────────────────────────────────
-- Deliberately walks named grandfathered seats onto the real verifying→
-- execution_verified path. A live seat cannot itself be 'verifying' (the cross-
-- product invariant forbids live+enabled+verifying), so this function takes each
-- target OFFLINE (is_enabled=false) and flips execution_status grandfathered→verifying
-- in one guarded write; the P2 scorer then accrues evidence and (on a pass) transitions
-- it verifying→execution_verified, after which promote_live_strategy() re-enables it as
-- a properly verified seat. Same safety envelope as promote_live_strategy():
--   * Mandatory scoping (refuses NULL/empty id list — no unscoped sweep).
--   * Same pg_advisory_xact_lock single-writer key — serializes with promotions.
--   * Row-count cap (refuses an oversized batch).
--   * gotcha #83: refuses if ANY target has an OPEN live_positions row (closed_at IS NULL)
--     — never orphan a live position by disabling its seat.
--   * Only touches rows currently execution_status='grandfathered'; others are skipped.
CREATE OR REPLACE FUNCTION begin_grandfather_verification(
    p_target_ids INTEGER[],
    p_max_rows   INTEGER DEFAULT 10,
    p_actor      TEXT    DEFAULT NULL
) RETURNS TABLE(id INTEGER, started BOOLEAN, reason TEXT) AS $$
DECLARE
    n_targets INTEGER;
    n_open    INTEGER;
    open_ids  TEXT;
    hard_cap  CONSTANT INTEGER := 10;
    eff_cap   INTEGER;
    rec       RECORD;
BEGIN
    IF p_target_ids IS NULL OR cardinality(p_target_ids) = 0 THEN
        RAISE EXCEPTION 'begin_grandfather_verification: refused — target id list is required (no unscoped walk)';
    END IF;

    eff_cap := LEAST(COALESCE(p_max_rows, 10), hard_cap);
    IF eff_cap < 1 THEN
        RAISE EXCEPTION 'begin_grandfather_verification: refused — p_max_rows must be >= 1 (got %)', p_max_rows;
    END IF;

    PERFORM pg_advisory_xact_lock(1163218053);   -- same key as promote_live_strategy (serialize)

    -- gotcha #83: never disable a seat that has an OPEN position.
    SELECT COUNT(*), COALESCE(string_agg(DISTINCT ls.id::text, ',' ORDER BY ls.id::text), '')
      INTO n_open, open_ids
      FROM live_strategies ls
     WHERE ls.id = ANY(p_target_ids)
       AND ls.execution_status = 'grandfathered'
       AND EXISTS (SELECT 1 FROM live_positions lp
                    WHERE lp.live_strategy_id = ls.id AND lp.closed_at IS NULL);
    IF n_open > 0 THEN
        RAISE EXCEPTION
            'begin_grandfather_verification: refused — % target seat(s) have an OPEN live_positions row (gotcha #83): %',
            n_open, open_ids;
    END IF;

    SELECT COUNT(*) INTO n_targets
      FROM live_strategies ls
     WHERE ls.id = ANY(p_target_ids)
       AND ls.execution_status = 'grandfathered';
    IF n_targets > eff_cap THEN
        RAISE EXCEPTION 'begin_grandfather_verification: refused — % grandfathered rows in scope exceeds cap of %',
            n_targets, eff_cap;
    END IF;

    FOR rec IN
        SELECT ls.id AS ls_id, ls.execution_status
          FROM live_strategies ls
         WHERE ls.id = ANY(p_target_ids)
         ORDER BY ls.id
    LOOP
        IF rec.execution_status <> 'grandfathered' THEN
            id := rec.ls_id; started := FALSE;
            reason := format('skipped: execution_status=%s (only grandfathered seats are walked)', rec.execution_status);
            RETURN NEXT;
        ELSE
            -- Take offline + onto the verifying path (grandfathered→verifying is a legal
            -- transition; is_enabled=false so the cross-product invariant is not engaged).
            -- (Forge #2) RE-ASSERT the no-open-position guard INSIDE the UPDATE predicate: the
            -- batch-level check above is TOCTOU (a position can open between count and write, and
            -- the advisory lock does not serialize the position-open path). In READ COMMITTED the
            -- predicate re-reads at write time, so a newly-committed open position skips the row
            -- rather than stranding it disabled.
            UPDATE live_strategies
               SET is_enabled = FALSE, execution_status = 'verifying', updated_at = NOW()
             WHERE live_strategies.id = rec.ls_id
               AND live_strategies.execution_status = 'grandfathered'
               AND NOT EXISTS (SELECT 1 FROM live_positions lp
                                WHERE lp.live_strategy_id = live_strategies.id
                                  AND lp.closed_at IS NULL);
            IF FOUND THEN
                id := rec.ls_id; started := TRUE;
                reason := COALESCE('walked to verifying by ' || NULLIF(p_actor, ''), 'walked to verifying');
            ELSE
                id := rec.ls_id; started := FALSE;
                reason := 'skipped: state changed concurrently (no longer grandfathered, or a position opened, at write time)';
            END IF;
            RETURN NEXT;
        END IF;
    END LOOP;

    RETURN;
END;
$$ LANGUAGE plpgsql;

-- ─────────────────────────────────────────────────────────────────────────
-- 7. Verify — self-check the hardening installed correctly.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    n_chk     INT;
    n_fk      INT;
    n_ttl     INT;
    n_fn      INT;
BEGIN
    SELECT COUNT(*) INTO n_chk FROM pg_constraint
     WHERE conname IN ('live_strategies_verified_at_chk', 'live_strategies_fail_reason_chk')
       AND conrelid = 'live_strategies'::regclass;
    IF n_chk <> 2 THEN
        RAISE EXCEPTION '#492 hardening FAILED — expected 2 CHECK constraints, found %', n_chk;
    END IF;

    SELECT COUNT(*) INTO n_fk FROM pg_constraint
     WHERE conname = 'live_strategies_winner_id_fkey'
       AND conrelid = 'live_strategies'::regclass;
    IF n_fk <> 1 THEN
        RAISE EXCEPTION '#492 hardening FAILED — winner_id FK not installed (found %)', n_fk;
    END IF;

    SELECT COUNT(*) INTO n_ttl FROM information_schema.columns
     WHERE table_name='ft_pipeline_config' AND table_schema='public' AND column_name='grandfather_ttl_days';
    IF n_ttl <> 1 THEN
        RAISE EXCEPTION '#492 hardening FAILED — ft_pipeline_config.grandfather_ttl_days missing (found %)', n_ttl;
    END IF;

    SELECT COUNT(*) INTO n_fn FROM pg_proc WHERE proname = 'begin_grandfather_verification';
    IF n_fn <> 1 THEN
        RAISE EXCEPTION '#492 hardening FAILED — begin_grandfather_verification function missing (found %)', n_fn;
    END IF;

    RAISE NOTICE '#492 hardening OK — 2 CHECKs, winner_id FK, grandfather_ttl_days, begin_grandfather_verification(); guard rewritten (continuation+TTL grandfather)';
END $$;

COMMIT;
