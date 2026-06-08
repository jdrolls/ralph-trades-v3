-- Issue #530 — [FT-pipeline] winner swap during verifying→execution_verified bypasses the
-- identity pin (manual-DML provenance). Follow-up from #520 / PR #529 review
-- (silent-failure-hunter MED + Forge H1 MED, non-blocking, pre-cutover hardening).
--
-- #520 closed the two identity-swap paths the gf_continuation pin (#492) didn't reach:
--   (a) LEAVING grandfathered with a changed identity, and
--   (b) STAYING execution_verified across an identity change.
-- Both are RAISEs keyed on the OLD execution_status (grandfathered / execution_verified).
--
-- RESIDUAL #530: a winner_id/sim_account_id swap during a `verifying → execution_verified`
-- write escapes BOTH #520 branches — branch (a) needs OLD=grandfathered, branch (b) needs
-- OLD=execution_verified; here OLD=verifying. The transition is legal and the cross-product
-- invariant only re-checks the NEW winner is edge_validated, not that the accruing verdict was
-- EARNED by it. Net: a seat could land execution_verified carrying a verdict accrued for a
-- different strategy.
--
-- WHY A TRANSITION-KEYED RAISE CANNOT CLOSE THIS (and evidence-reset can):
--   The realistic exploit is TWO writes, because the only verified-tier writer
--   (execution_verify.py _persist) writes status/counts and NEVER identity (grep-verified on
--   PR #529):
--     W#1 (manual psql): UPDATE winner_id=W2 WHERE id=X  — row STAYS verifying, evidence still
--                        present, accrued for the OLD winner W1.
--     W#2 (scorer):      verifying→execution_verified, winner UNCHANGED — inherits W1's evidence.
--   The identity move (W#1) and the →execution_verified transition (W#2) are in SEPARATE writes,
--   so no rule keyed on "an identity change that lands execution_verified" ever fires (W#2 has
--   no identity change; W#1 doesn't land verified). The ONLY moment we can invalidate the stale
--   verdict is the identity-change write itself (W#1). So: on ANY identity change, ZERO the
--   accrued verdict evidence — making an inherited verdict structurally impossible regardless of
--   transition path, and correctly forcing fresh re-accrual on the blessed
--   execution_verified→verifying re-verify walk (#520-4) too. (A single-write manual fabrication
--   that sets winner_id+execution_status='execution_verified'+execution_verified_at in one
--   statement is still rejected — this block NULLs execution_verified_at, tripping the #492
--   `live_strategies_verified_at_chk` CHECK — so that variant aborts loudly as well.)
--
-- DO NOT broaden the #520 pin to RAISE on `verifying→` (the issue's explicit warning): #520-4
-- intentionally ALLOWS execution_verified→verifying WITH a winner change (the blessed re-verify
-- cycle). This migration does NOT touch the #520 RAISE branches — it only adds a NEW.* mutation
-- on identity change, leaving every #520/#492 guard term byte-for-byte intact.
--
-- WHAT THIS DOES (additive, idempotent, self-verifying):
--   CREATE OR REPLACE the verification guard trigger fn with ONE added block (the rest of the
--   function is byte-for-byte the #520 definition): inside the enforced gate (so flag-off stays a
--   pure pass-through), on an UPDATE that CHANGES winner_id or sim_account_id, reset the per-seat
--   verdict evidence (t0/t1/t2 counts, matched_trades, regime_buckets_covered, pnl_gap,
--   execution_verified_at) so the re-pointed seat must re-accrue from scratch.
--
-- SAFETY POSTURE (why this is safe to apply to the running fleet):
--   * Gated behind invariant_enforced (default FALSE) exactly like #485/#492/#520 — with the flag
--     off this entire migration changes ZERO behavior on the live fleet (pure pass-through).
--   * Zero legitimate blast radius even with the flag ON: NO code path UPDATEs winner_id /
--     sim_account_id on an existing live_strategies row (refresh_bench enroll/re-enroll uses
--     INSERT ... ON CONFLICT (winner_id, sim_account_id) so a matched row keeps its identity; the
--     scorer writes status/counts only; promote_live_strategy() flips role/is_enabled only;
--     begin_grandfather_verification() keeps identity unchanged). The only writes this block
--     touches are the anomalous/manual identity swaps the issue is about — and the blessed
--     execution_verified→verifying re-verify, for which zeroing the evidence is the correct
--     fresh-start behavior.
--
-- Idempotent — CREATE OR REPLACE FUNCTION + DROP/CREATE TRIGGER are safe to re-run.
-- Self-verifying (final DO block RAISEs if the rule is not installed). Structural-only (no row
-- writes in the migration — behavioural assertions live in the ephemeral-postgres harness,
-- scripts/__tests__/migrate_ft_verification_pipeline.test.sh).
--
-- NOT auto-applied by the PR that lands it. Apply on dora deliberately (after #520), then refresh
-- scripts/__tests__/fixtures/dora_schema_snapshot.txt (column-level fixture is unaffected — this
-- is a pure CREATE OR REPLACE FUNCTION — but re-snapshot per convention):
--   cat scripts/migrate_2026-06-07_ft_verdict_evidence_reset.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -"

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- Verification guard rewrite — adds the #530 verdict-evidence reset to the #520 guard.
-- Everything except the new "Verdict-evidence reset (#530)" block is the #520 definition
-- (which itself is the #492 definition plus the #520 identity-pin block).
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

    -- ── Verdict-evidence reset (#530): an accrued verdict is strategy-specific. ──
    -- The #520 RAISEs above only fire when the identity-change write itself LANDS or LEAVES a
    -- verified tier. The residual #530 path is a TWO-write exploit: a manual identity swap while
    -- the row STAYS verifying (caught by neither #520 branch — OLD is verifying), followed by the
    -- legitimate scorer's verifying→execution_verified write (which changes no identity), which
    -- would INHERIT the evidence accrued for the OLD winner. No transition-keyed RAISE can catch
    -- that (the identity move and the →verified transition are separate writes). So on ANY
    -- identity change, ZERO the per-seat verdict evidence here — making an inherited verdict
    -- structurally impossible regardless of transition path, and forcing fresh re-accrual on the
    -- blessed execution_verified→verifying re-verify walk (#520-4) too. A single-write manual
    -- fabrication (winner swap + execution_status='execution_verified' + execution_verified_at in
    -- one statement) is also defeated: NULLing execution_verified_at here trips the #492
    -- live_strategies_verified_at_chk CHECK, aborting the write loudly. (Inside the enforced gate
    -- → flag-off remains a pure pass-through.)
    IF TG_OP = 'UPDATE'
       AND (NEW.winner_id IS DISTINCT FROM OLD.winner_id
            OR NEW.sim_account_id IS DISTINCT FROM OLD.sim_account_id) THEN
        NEW.t0_count               := 0;
        NEW.t1_count               := 0;
        NEW.t2_count               := 0;
        NEW.matched_trades         := 0;
        NEW.regime_buckets_covered := 0;
        NEW.pnl_gap                := NULL;
        NEW.execution_verified_at  := NULL;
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
-- Verify — self-check the #530 evidence-reset is installed (source-level, no row writes).
-- ─────────────────────────────────────────────────────────────────────────
-- Structural-only, mirroring #520/#492's self-verify: asserts the live function body carries the
-- evidence-reset block AND still carries both #520 identity-pin branches (so the CREATE OR REPLACE
-- did not silently drop a prior guard term — the composite-guard-drift class). We do NOT run a
-- behavioural row probe here — minting a live_strategies row inside the migration is fragile
-- against schema NOT NULLs on prod and could abort the apply. The behavioural assertions (reset
-- fires on identity change / legit scorer path preserved / blessed re-verify zeroed / flag-off
-- pass-through) live in scripts/__tests__/migrate_ft_verification_pipeline.test.sh.
DO $$
DECLARE
    src TEXT;
BEGIN
    SELECT pg_get_functiondef('live_strategies_verification_guard_fn()'::regprocedure) INTO src;
    IF src NOT LIKE '%Verdict-evidence reset (#530)%' THEN
        RAISE EXCEPTION '#530 hardening FAILED — verification guard fn missing the verdict-evidence-reset block';
    END IF;
    IF src NOT LIKE '%NEW.matched_trades         := 0%' OR src NOT LIKE '%NEW.execution_verified_at  := NULL%' THEN
        RAISE EXCEPTION '#530 hardening FAILED — evidence-reset present but missing one of its column resets';
    END IF;
    -- Guard-drift check: the #520 identity pin (both branches) must still be intact.
    IF src NOT LIKE '%FT-pipeline identity pin (#520)%'
       OR src NOT LIKE '%leaving grandfathered%' OR src NOT LIKE '%staying execution_verified%' THEN
        RAISE EXCEPTION '#530 hardening FAILED — #520 identity-pin branch was dropped by the CREATE OR REPLACE (guard drift)';
    END IF;
    RAISE NOTICE '#530 hardening OK — verification guard zeroes per-seat verdict evidence on any winner_id/sim_account_id change (#520 pins intact)';
END $$;

COMMIT;
