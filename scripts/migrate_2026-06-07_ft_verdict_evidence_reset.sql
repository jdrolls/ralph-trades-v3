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
-- write escapes BOTH #520 branches (branch (a) needs OLD=grandfathered, branch (b) needs
-- OLD=execution_verified; here OLD=verifying). Net: a seat could land execution_verified carrying
-- a verdict accrued for a different strategy.
--
-- WHY ZEROING THE STORED COLUMNS IS NOT ENOUGH (the PR #531 Forge cross-vendor catch):
--   The P2 scorer (scripts/execution_verify.py verify_seat) does NOT accrue from the stored
--   t0/t1/t2/matched columns — it RECOMPUTES the verdict every run from live_positions over a
--   ROLLING window (`lp.opened_at >= today - window_days`, default 10 days, keyed only to
--   live_strategy_id) and OVERWRITES the stored columns (_persist). So zeroing the columns on an
--   identity change is cosmetic: the next nightly run re-accrues a verdict for the NEW winner
--   from the OLD winner's fills (the seat's last ≤10 days of live_positions) and overwrites the
--   zeros. The SAME latent bug affects the blessed #520-4 re-verify (execution_verified→verifying
--   WITH a winner change): it too would re-accrue the new winner's verdict from the old winner's
--   fills.
--
-- THE FIX — a per-seat evidence EPOCH:
--   * New column live_strategies.execution_evidence_reset_at (nullable timestamp).
--   * This trigger sets it to NOW() on ANY winner_id/sim_account_id change (the only moment the
--     accrued live fills stop belonging to the seat's current strategy).
--   * The scorer scopes its window to GREATEST(window_start, execution_evidence_reset_at) — so
--     after a swap (whether the #530 two-write exploit OR the blessed #520-4 re-verify) only
--     fills AFTER the swap count, making an inherited verdict structurally impossible regardless
--     of transition path. (execution_verify.py change ships in the same PR.)
--
-- FLAG-INDEPENDENT ON PURPOSE: the scorer runs nightly regardless of ft_pipeline_config
-- .invariant_enforced (the flag only gates whether the EXECUTOR enforces the resulting verdict),
-- so the epoch must advance on every identity change, flag on or off — otherwise a pre-cutover
-- manual swap would let the scorer mint a mis-attributed verdict that survives into the cutover.
-- This block is therefore placed BEFORE the `IF NOT enforced THEN RETURN NEW` gate. It is NOT
-- enforcement (no RAISE, no fleet-behavior change) — it is data coordination the scorer depends
-- on, and it fires ONLY on an identity change, which no application code performs on an existing
-- row (refresh_bench enroll uses INSERT ... ON CONFLICT (winner_id, sim_account_id); the scorer
-- writes status/counts only; promote_live_strategy() flips role/is_enabled only;
-- begin_grandfather_verification() keeps identity unchanged). So its real-world blast radius is
-- exactly the anomalous/manual identity swaps the issue is about. The #520 identity-pin RAISEs
-- (enforcement) stay AFTER the gate, unchanged.
--
-- DO NOT broaden the #520 pin to RAISE on `verifying→` (the issue's explicit warning): #520-4
-- intentionally ALLOWS execution_verified→verifying WITH a winner change. This migration does NOT
-- touch the #520 RAISE branches — it only adds a column + a NEW.* timestamp set on identity
-- change, leaving every #520/#492 guard term byte-for-byte intact.
--
-- WHAT THIS DOES (additive, idempotent, self-verifying):
--   1. ADD COLUMN live_strategies.execution_evidence_reset_at (nullable timestamp).
--   2. CREATE OR REPLACE the verification guard fn = the #520 body + ONE added block that sets
--      execution_evidence_reset_at = NOW() on a winner_id/sim_account_id change (flag-independent).
--
-- Idempotent — ADD COLUMN IF NOT EXISTS + CREATE OR REPLACE FUNCTION + DROP/CREATE TRIGGER are
-- safe to re-run. Self-verifying (final DO block RAISEs if the column or the rule is not
-- installed). Structural-only (no row writes in the migration — behavioural assertions live in
-- scripts/__tests__/migrate_ft_verification_pipeline.test.sh and engine/tests/test_execution_verify.py).
--
-- NOT auto-applied by the PR that lands it. Apply on dora deliberately (after #520), then refresh
-- scripts/__tests__/fixtures/dora_schema_snapshot.txt (this DOES add a column):
--   cat scripts/migrate_2026-06-07_ft_verdict_evidence_reset.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -"

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. Per-seat evidence epoch — the lower bound the scorer's rolling window may not cross.
-- ─────────────────────────────────────────────────────────────────────────
ALTER TABLE live_strategies
    ADD COLUMN IF NOT EXISTS execution_evidence_reset_at TIMESTAMP WITHOUT TIME ZONE;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Verification guard rewrite — adds the #530 evidence-epoch set to the #520 guard.
-- Everything except the new "Verdict-evidence epoch (#530)" block is the #520 definition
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
    -- ── Verdict-evidence epoch (#530): an accrued verdict is strategy-specific. ──
    -- The scorer (execution_verify.py) RECOMPUTES each run from live_positions over a rolling
    -- window and OVERWRITES the stored counts, so zeroing the stored columns here would be
    -- cosmetic — the next run would re-accrue the NEW winner's verdict from the OLD winner's
    -- fills (the #530 two-write exploit AND the blessed #520-4 re-verify both hit this). Instead,
    -- stamp a per-seat epoch on ANY winner_id/sim_account_id change; the scorer floors its window
    -- at GREATEST(window_start, execution_evidence_reset_at), so only post-swap fills can count.
    -- Placed BEFORE the `IF NOT enforced` gate ON PURPOSE: the scorer runs regardless of the flag,
    -- so the epoch must advance whether or not enforcement is on. This is data coordination, not
    -- enforcement (no RAISE), and fires ONLY on an identity change — which no application code
    -- performs on an existing row — so it is a no-op on the live fleet today.
    IF TG_OP = 'UPDATE'
       AND (NEW.winner_id IS DISTINCT FROM OLD.winner_id
            OR NEW.sim_account_id IS DISTINCT FROM OLD.sim_account_id) THEN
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
-- 3. Verify — self-check the #530 evidence-epoch is installed (source-level, no row writes).
-- ─────────────────────────────────────────────────────────────────────────
-- Structural-only, mirroring #520/#492's self-verify: asserts the column exists, the live
-- function body carries the evidence-epoch set, AND still carries both #520 identity-pin branches
-- (so the CREATE OR REPLACE did not silently drop a prior guard term — the composite-guard-drift
-- class). We do NOT run a behavioural row probe here — minting a live_strategies row inside the
-- migration is fragile against schema NOT NULLs on prod and could abort the apply. The behavioural
-- assertions (epoch fires on identity change / not on a non-identity write / flag-independent /
-- scorer floors its window at the epoch) live in the ephemeral-postgres harness and
-- engine/tests/test_execution_verify.py.
DO $$
DECLARE
    src TEXT;
    n_col INT;
BEGIN
    SELECT COUNT(*) INTO n_col FROM information_schema.columns
     WHERE table_name='live_strategies' AND table_schema='public'
       AND column_name='execution_evidence_reset_at';
    IF n_col <> 1 THEN
        RAISE EXCEPTION '#530 hardening FAILED — live_strategies.execution_evidence_reset_at column missing (found %)', n_col;
    END IF;

    SELECT pg_get_functiondef('live_strategies_verification_guard_fn()'::regprocedure) INTO src;
    IF src NOT LIKE '%Verdict-evidence epoch (#530)%' THEN
        RAISE EXCEPTION '#530 hardening FAILED — verification guard fn missing the verdict-evidence-epoch block';
    END IF;
    IF src NOT LIKE '%NEW.execution_evidence_reset_at := NOW()%' THEN
        RAISE EXCEPTION '#530 hardening FAILED — epoch block present but missing the NOW() stamp';
    END IF;
    -- Guard-drift check: the #520 identity pin (both branches) must still be intact.
    IF src NOT LIKE '%FT-pipeline identity pin (#520)%'
       OR src NOT LIKE '%leaving grandfathered%' OR src NOT LIKE '%staying execution_verified%' THEN
        RAISE EXCEPTION '#530 hardening FAILED — #520 identity-pin branch was dropped by the CREATE OR REPLACE (guard drift)';
    END IF;
    RAISE NOTICE '#530 hardening OK — verification guard stamps execution_evidence_reset_at on any winner_id/sim_account_id change (flag-independent; #520 pins intact)';
END $$;

COMMIT;
