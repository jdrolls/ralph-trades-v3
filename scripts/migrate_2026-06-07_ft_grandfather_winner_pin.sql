-- Issue #520 — [FT-pipeline] grandfathered→execution_verified path doesn't pin winner identity
-- Follow-up from #492 / PR #519 Forge re-audit (MED, non-blocking, pre-cutover hardening).
--
-- #492 closed the CRITICAL leak where a `grandfathered` CONTINUATION (a row that STAYS
-- grandfathered while live+enabled) could swap winner_id to an unvalidated winner — the
-- gf_continuation branch now pins winner_id/sim_account_id for that in-place case.
--
-- Forge noted two LOWER-severity identity-swap paths that the gf_continuation pin does NOT
-- reach (they are #485 design properties, not #492 regressions):
--   (a) LEAVING grandfathered: a grandfathered seat can transition grandfathered →
--       execution_verified (a legal transition) and, in that same write, be associated with a
--       DIFFERENT already-`edge_validated` winner. The verified branch only re-checks the NEW
--       winner is edge_validated — NOT that it is the SAME strategy the seat was grandfathered
--       with — so the grandfather identity pin is bypassed on the way out.
--   (b) FOLLOW-ON write: an already-`execution_verified` live seat can swap to a different
--       (also edge_validated) winner while STAYING execution_verified — inheriting a verdict
--       earned by another strategy.
--
-- Worst case in both is reusing a seat's verification for another *validated* winner (NOT an
-- unvalidated strategy — that still cannot go live), so neither reaches the money-path bar.
-- But both weaken the "this seat verified *this* strategy" guarantee. This migration closes
-- both by making a verification verdict strategy-specific at the DB level.
--
-- WHAT THIS DOES (additive, idempotent, self-verifying):
--   CREATE OR REPLACE the verification guard trigger fn with ONE added rule (the rest of the
--   function is byte-for-byte the #492 definition): on an UPDATE that CHANGES winner_id or
--   sim_account_id, the row may NOT carry a verified-tier verdict across that identity change —
--     * leaving grandfathered (OLD grandfathered → NEW not grandfathered) with a changed
--       identity is REJECTED, and
--     * staying execution_verified across an identity change is REJECTED.
--   An identity change must instead drop the row OUT of the verified tier (to
--   verifying/pending/exec_failed/quarantined) so the new strategy is re-verified from scratch.
--
-- SAFETY POSTURE (why this is safe to apply to the running fleet):
--   * Gated behind invariant_enforced (default FALSE) exactly like #485/#492 — with the flag
--     off this entire migration changes ZERO behavior on the live fleet (pure pass-through).
--   * Zero legitimate blast radius even with the flag ON: NO code path UPDATEs winner_id /
--     sim_account_id on an existing live_strategies row. refresh_bench enroll/re-enroll uses
--     `INSERT ... ON CONFLICT (winner_id, sim_account_id) DO UPDATE SET is_enabled, role,
--     updated_at` — the conflict key is (winner_id, sim_account_id), so a matched row keeps its
--     identity; the scorer (execution_verify.py _persist) only writes status/counts; promote_
--     live_strategy() only flips role/is_enabled. The only writes this rule rejects are the
--     anomalous/manual identity swaps the issue is about.
--   * begin_grandfather_verification() (the blessed gf→verifying walk) keeps winner_id/
--     sim_account_id unchanged, so the legitimate forced-verification path is unaffected.
--   * The in-place gf_continuation pin (#492) is untouched and still owns the
--     stay-grandfathered case; this rule owns the transition-OUT and the stay-verified cases.
--
-- Idempotent — CREATE OR REPLACE FUNCTION + DROP/CREATE TRIGGER are safe to re-run.
-- Self-verifying (final DO block RAISEs if the rule is not installed).
--
-- NOT auto-applied by the PR that lands it. Apply on dora deliberately (after #492), then
-- refresh scripts/__tests__/fixtures/dora_schema_snapshot.txt:
--   cat scripts/migrate_2026-06-07_ft_grandfather_winner_pin.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -"

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- Verification guard rewrite — adds the #520 identity pin to the #492 guard.
-- Everything except the new "Identity pin (#520)" block is the #492 definition.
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

    -- ── Identity pin (#520): a verification verdict is strategy-specific. ──
    -- gf_continuation (in the cross-product block below) already forbids a winner/seat change
    -- while a row STAYS grandfathered. This closes the two remaining identity-swap paths the
    -- #492 Forge re-audit flagged (MED): (a) a grandfathered seat transitioning OUT (e.g.
    -- grandfathered→execution_verified) with a changed identity — the verified branch only
    -- re-checks the NEW winner is edge_validated, not that it is the SAME strategy the seat was
    -- grandfathered with; and (b) the follow-on write where an already-execution_verified seat
    -- swaps to a different (also edge_validated) winner while STAYING execution_verified,
    -- inheriting a verdict earned by another strategy. In both cases the identity must not move
    -- while carrying a verified-tier verdict: an identity change must drop the row OUT of the
    -- verified tier (to verifying/pending/exec_failed/quarantined) so the new strategy is
    -- re-verified from scratch. (Placed after the enforced gate, so flag-off = pass-through.)
    IF TG_OP = 'UPDATE'
       AND (NEW.winner_id IS DISTINCT FROM OLD.winner_id
            OR NEW.sim_account_id IS DISTINCT FROM OLD.sim_account_id) THEN
        IF OLD.execution_status = 'grandfathered'
           AND NEW.execution_status IS DISTINCT FROM 'grandfathered' THEN
            RAISE EXCEPTION
                'FT-pipeline identity pin (#520): a grandfathered seat may not change winner_id/sim_account_id while leaving grandfathered (live_strategies.id=%): verification is strategy-specific. Walk it onto verifying with the SAME winner (begin_grandfather_verification), or enroll a fresh seat for the new winner.',
                NEW.id;
        END IF;
        IF OLD.execution_status = 'execution_verified'
           AND NEW.execution_status = 'execution_verified' THEN
            RAISE EXCEPTION
                'FT-pipeline identity pin (#520): an execution_verified seat may not change winner_id/sim_account_id while staying execution_verified (live_strategies.id=%): a winner/seat change must first re-enter verifying so the new strategy is re-verified.',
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
-- Verify — self-check the #520 identity pin is installed (source-level, no row writes).
-- ─────────────────────────────────────────────────────────────────────────
-- Structural-only, mirroring #492's self-verify: asserts the live function body carries the
-- identity-pin rule (both the grandfather-exit RAISE and the stay-verified RAISE). We do NOT
-- run a behavioural INSERT probe here — minting a live_strategies row inside the migration is
-- fragile against schema NOT NULLs on prod and could abort the apply. The behavioural
-- assertions (rule fires / legit paths still pass / flag-off pass-through) live in
-- scripts/__tests__/migrate_ft_verification_pipeline.test.sh against an ephemeral postgres:16.
DO $$
DECLARE
    src TEXT;
BEGIN
    SELECT pg_get_functiondef('live_strategies_verification_guard_fn()'::regprocedure) INTO src;
    IF src NOT LIKE '%FT-pipeline identity pin (#520)%' THEN
        RAISE EXCEPTION '#520 hardening FAILED — verification guard fn missing the identity-pin rule';
    END IF;
    IF src NOT LIKE '%leaving grandfathered%' OR src NOT LIKE '%staying execution_verified%' THEN
        RAISE EXCEPTION '#520 hardening FAILED — identity pin present but missing one of its two branches (grandfather-exit / stay-verified)';
    END IF;
    RAISE NOTICE '#520 hardening OK — verification guard pins winner_id/sim_account_id across verified-tier transitions (grandfather exit + stay-verified)';
END $$;

COMMIT;
