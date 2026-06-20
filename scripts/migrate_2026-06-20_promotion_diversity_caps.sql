-- ════════════════════════════════════════════════════════════════════════════
-- migrate_2026-06-20_promotion_diversity_caps.sql
-- Issue #724 ([pipeline-levels][P3]) — promotion-time diversity caps + hard-exclude,
-- enforced ATOMICALLY inside the guarded promote_live_strategy() write (PRD §4 req 5, §8).
--
-- WHY
-- ---
-- Score-ranked L2->L3 promotion re-concentrates the live book into a few
-- strategy_types / instruments (~73% orb+donchian). Diversity caps existed only on the
-- BENCH picker and as a toothless copy in the refresh_bench PROMOTE phase (it used the
-- bench-target as the denominator, so it never bound at the small live book). The guarded
-- chokepoint promote_live_strategy() — through which ALL promotion writes must go — had
-- NO caps, so manual ops / the scorer / any future caller bypassed them entirely. This is
-- the "GLOBAL backstop polices every consumer" rule: the cap belongs in the function.
--
-- WHAT
-- ----
--   1. promotion_cap_block_reason(ls_id) — ONE read-only source of cap truth, consumed by
--      BOTH the enforcer (promote_live_strategy) and the previews (ft_funnel, refresh_bench
--      --dry-run). Returns NULL when a candidate may promote, or a reason string when blocked.
--        * HARD-EXCLUDE: instruments.active=false. This is the SQL equivalent of the #698
--          matrix's is_payout_safe_excluded(): availability() resolves a globally-inactive
--          instrument to DISALLOWED for EVERY firm, and no per-firm DISALLOWED override
--          exists today (FIRM_OVERRIDES has only ALLOWED cells). A drift test
--          (engine/tests/test_firm_matrix_sql_equivalence.py) pins this equivalence and
--          fails loud the day a per-firm DISALLOWED is added (signal: materialize it in SQL).
--        * STRATEGY-TYPE cap: 25% of the RESULTING live cohort (reuse DIVERSITY_STRATEGY_TYPE_CAP_FRACTION).
--        * SINGLE-INSTRUMENT cap: 20% of the RESULTING live cohort (reuse DIVERSITY_INSTRUMENT_CAP_FRACTION).
--      Denominator is the LIVE cohort (N+1 after promotion), matching the issue's "% of live
--      seats" framing — NOT the bench target the old toothless TS caps used. Caps gate NEW
--      bench->live promotions only; a row already role='live' (a re-enable) is never blocked,
--      and existing over-concentration is grandfathered (never retroactively disabled).
--   2. promote_live_strategy() — CREATE OR REPLACE, byte-preserving the live body, inserting
--      ONE cap gate (after the edge_status check, before the UPDATE). Signature UNCHANGED (4
--      args) so the existing 4-arg caller resolves to the capped function (adding params would
--      create a 4-arg/6-arg overload and leave a capless path).
--
-- The 0.20/0.25 fractions live as defaults HERE (single SQL home), pinned in lockstep with
-- the refresh_bench.ts exports by a drift test. The §8 extras (single-instrument 10%,
-- root-family 20%, archetype coverage) and the auto-bump tenure/quota are TUNABLE follow-ups
-- (archetype columns are inert today: 0/266 populated) — surfaced, not forced (issue §8).
--
-- Idempotent (CREATE OR REPLACE). Self-verify is STRUCTURAL only (no row writes) and RAISEs
-- on absence so a bad install aborts the dora apply loudly.
-- ════════════════════════════════════════════════════════════════════════════

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. promotion_cap_block_reason() — single read-only source of cap truth.
-- ─────────────────────────────────────────────────────────────────────────
-- Returns NULL  => candidate may promote (passes hard-exclude + all caps).
-- Returns TEXT  => the blocker reason (hard_excluded / strategy_type_cap / instrument_cap).
-- Pure read (STABLE): the enforcer calls it under the advisory lock; the funnel/dry-run call
-- it as a preview. strategy_type + instrument live on winners (NOT live_strategies) — joined.
--
-- CONCURRENCY: the atomicity of the cohort-count read relies on promote_live_strategy() holding
-- pg_advisory_xact_lock BEFORE it calls this fn (so two concurrent promotions serialize and
-- cannot both squeeze past the same cap). The runtime uses the PostgreSQL default READ COMMITTED
-- isolation (postgres.js sets none explicitly), under which each statement here re-snapshots and
-- sees prior in-tx promotions in a batch. The lock — not the isolation level — is the guarantee;
-- do NOT call this as the gate from an UNLOCKED path expecting concurrency safety.
CREATE OR REPLACE FUNCTION promotion_cap_block_reason(
    p_live_strategy_id           INTEGER,
    p_instrument_cap_fraction    NUMERIC DEFAULT 0.20,   -- mirror DIVERSITY_INSTRUMENT_CAP_FRACTION
    p_strategy_type_cap_fraction NUMERIC DEFAULT 0.25    -- mirror DIVERSITY_STRATEGY_TYPE_CAP_FRACTION
) RETURNS TEXT AS $$
DECLARE
    v_role          TEXT;
    v_strategy_type TEXT;
    v_instrument_id TEXT;
    v_symbol        TEXT;
    v_active        BOOLEAN;
    v_inst_key      TEXT;       -- underlying symbol (preferred) or raw instrument_id fallback
    n_total         INTEGER;    -- current live-enabled cohort size
    n_type          INTEGER;    -- current live-enabled seats of this strategy_type
    n_inst          INTEGER;    -- current live-enabled seats of this instrument
    cap_type        INTEGER;
    cap_inst        INTEGER;
BEGIN
    -- Resolve the candidate. strategy_type_id + instrument_id are on winners; symbol+active on instruments.
    SELECT ls.role, w.strategy_type_id, w.instrument_id, i.symbol, i.active
      INTO v_role, v_strategy_type, v_instrument_id, v_symbol, v_active
      FROM live_strategies ls
      JOIN winners w        ON w.id = ls.winner_id
      LEFT JOIN instruments i ON i.id = w.instrument_id
     WHERE ls.id = p_live_strategy_id;

    IF NOT FOUND THEN
        RETURN 'cap_check: live_strategy not found';
    END IF;

    -- Caps gate NEW promotions only. An already-live row is a re-enable, not a new
    -- concentration — never cap-block it (defensive; today's only caller filters role='bench').
    IF v_role = 'live' THEN
        RETURN NULL;
    END IF;

    -- HARD-EXCLUDE — payout-unsafe instrument (#698 is_payout_safe_excluded ≡ instruments.active=false
    -- today; see header + drift test). `IS FALSE` deliberately excludes NULL (instrument absent
    -- from the table => UNKNOWN, which does NOT hard-exclude — matches the Python matrix's
    -- conservative is_payout_safe_excluded).
    IF v_active IS FALSE THEN
        RETURN format('hard_excluded: instrument %s is payout-unsafe (instruments.active=false)',
                      COALESCE(v_symbol, v_instrument_id));
    END IF;

    v_inst_key := COALESCE(v_symbol, v_instrument_id);

    -- Defensive: a candidate with no resolvable instrument (both symbol and instrument_id NULL)
    -- cannot be diversity-accounted and should never reach live — block rather than silently
    -- bypass the instrument cap (winners.instrument_id is nullable; not producible in practice
    -- for an edge_validated+execution_verified winner, but a money-path guard is cheap).
    IF v_inst_key IS NULL THEN
        RETURN 'cap_check: candidate has no resolvable instrument';
    END IF;

    -- Current live-enabled cohort composition.
    SELECT COUNT(*) INTO n_total
      FROM live_strategies ls
     WHERE ls.role = 'live' AND ls.is_enabled = TRUE;

    SELECT COUNT(*) INTO n_type
      FROM live_strategies ls JOIN winners w ON w.id = ls.winner_id
     WHERE ls.role = 'live' AND ls.is_enabled = TRUE
       AND w.strategy_type_id IS NOT DISTINCT FROM v_strategy_type;

    SELECT COUNT(*) INTO n_inst
      FROM live_strategies ls
      JOIN winners w        ON w.id = ls.winner_id
      LEFT JOIN instruments i ON i.id = w.instrument_id
     WHERE ls.role = 'live' AND ls.is_enabled = TRUE
       AND COALESCE(i.symbol, w.instrument_id) = v_inst_key;

    -- Cap counts vs the RESULTING cohort (N+1). max(1, ceil(frac*(N+1))) — a brand-new
    -- strategy_type/instrument (n=0) always passes the floor of 1, so diversification is
    -- always possible; only ADDING to an at/over-cap bucket is blocked.
    cap_type := GREATEST(1, CEIL(p_strategy_type_cap_fraction * (n_total + 1))::INTEGER);
    cap_inst := GREATEST(1, CEIL(p_instrument_cap_fraction    * (n_total + 1))::INTEGER);

    IF (n_type + 1) > cap_type THEN
        RETURN format('strategy_type_cap: %s would be %s/%s live (cap %s @ %s%%)',
                      COALESCE(v_strategy_type, '<null>'), n_type + 1, n_total + 1, cap_type,
                      round(p_strategy_type_cap_fraction * 100));
    END IF;

    IF (n_inst + 1) > cap_inst THEN
        RETURN format('instrument_cap: %s would be %s/%s live (cap %s @ %s%%)',
                      v_inst_key, n_inst + 1, n_total + 1, cap_inst,
                      round(p_instrument_cap_fraction * 100));
    END IF;

    RETURN NULL;  -- passes hard-exclude + all caps
END;
$$ LANGUAGE plpgsql STABLE;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. promote_live_strategy() — CREATE OR REPLACE with the diversity-cap gate.
-- ─────────────────────────────────────────────────────────────────────────
-- Body is byte-preserved from migrate_2026-06-06_ft_verification_pipeline.sql EXCEPT:
--   * DECLARE: + v_cap_reason TEXT;
--   * the ELSE branch now consults promotion_cap_block_reason() BEFORE the UPDATE — a blocked
--     row is skipped (promoted=false + reason), never forced. Everything else is identical.
-- Signature is UNCHANGED (4 args) so the existing 4-arg caller stays capped (no overload).
-- Lock key 1163218053 (0x45554C85) — unchanged, keeps all callers contending the same lock.
CREATE OR REPLACE FUNCTION promote_live_strategy(
    p_target_ids INTEGER[],
    p_winner_id  UUID    DEFAULT NULL,
    p_max_rows   INTEGER DEFAULT 5,
    p_actor      TEXT    DEFAULT NULL
) RETURNS TABLE(id INTEGER, promoted BOOLEAN, reason TEXT) AS $$
DECLARE
    n_targets INTEGER;
    hard_cap  CONSTANT INTEGER := 10;   -- absolute ceiling (mirrors MASS_DISABLE_THRESHOLD)
    eff_cap   INTEGER;
    rec       RECORD;
    w_edge    VARCHAR;
    v_cap_reason TEXT;   -- #724: diversity/hard-exclude block reason (NULL => may promote)
BEGIN
    -- Mandatory scoping — refuse an unscoped call outright (the 43-row-incident class).
    IF p_target_ids IS NULL OR cardinality(p_target_ids) = 0 THEN
        RAISE EXCEPTION 'promote_live_strategy: refused — target id list is required (no unscoped promotion)';
    END IF;

    eff_cap := LEAST(COALESCE(p_max_rows, 5), hard_cap);
    IF eff_cap < 1 THEN
        RAISE EXCEPTION 'promote_live_strategy: refused — p_max_rows must be >= 1 (got %)', p_max_rows;
    END IF;

    -- Single-writer advisory lock (xact-scoped → auto-released on COMMIT/ROLLBACK).
    PERFORM pg_advisory_xact_lock(1163218053);   -- 1163218053 = 0x45554C85 (keep in lockstep with the test harness)

    -- Row-count cap: count the scoped target set BEFORE any write; refuse if oversized.
    SELECT COUNT(*) INTO n_targets
      FROM live_strategies ls
     WHERE ls.id = ANY(p_target_ids)
       AND (p_winner_id IS NULL OR ls.winner_id = p_winner_id);
    IF n_targets > eff_cap THEN
        RAISE EXCEPTION 'promote_live_strategy: refused — % rows in scope exceeds cap of % (target=%, winner=%)',
            n_targets, eff_cap, cardinality(p_target_ids), p_winner_id;
    END IF;

    -- Per-row, staggered: promote only verified+validated rows; skip (don't force) the rest.
    FOR rec IN
        SELECT ls.id AS ls_id, ls.winner_id, ls.execution_status
          FROM live_strategies ls
         WHERE ls.id = ANY(p_target_ids)
           AND (p_winner_id IS NULL OR ls.winner_id = p_winner_id)
         ORDER BY ls.id
    LOOP
        SELECT edge_status INTO w_edge FROM winners WHERE winners.id = rec.winner_id;

        IF rec.execution_status <> 'execution_verified' THEN
            id := rec.ls_id; promoted := FALSE;
            reason := format('skipped: execution_status=%s (need execution_verified)', rec.execution_status);
            RETURN NEXT;
        ELSIF w_edge IS DISTINCT FROM 'edge_validated' THEN
            id := rec.ls_id; promoted := FALSE;
            reason := format('skipped: winner edge_status=%s (need edge_validated)', COALESCE(w_edge, '<none>'));
            RETURN NEXT;
        ELSE
            -- #724: diversity-cap + hard-exclude gate (after L1 edge + L2 verify, before the
            -- write). Evaluated under the advisory lock against the live cohort, so concurrent
            -- promotions cannot both squeeze past the same cap. A blocked row is skipped, not forced.
            v_cap_reason := promotion_cap_block_reason(rec.ls_id);
            IF v_cap_reason IS NOT NULL THEN
                id := rec.ls_id; promoted := FALSE;
                reason := 'skipped: ' || v_cap_reason;
                RETURN NEXT;
            ELSE
                -- Re-assert eligibility INSIDE the UPDATE predicate (atomic, TOCTOU-safe):
                -- a concurrent winner-demotion or re-verify between the cursor read and here
                -- must not let a now-ineligible row through. If the row no longer qualifies,
                -- the UPDATE matches 0 rows and we report it skipped rather than forcing it.
                UPDATE live_strategies
                   SET role = 'live', is_enabled = TRUE, updated_at = NOW()
                 WHERE live_strategies.id = rec.ls_id
                   AND live_strategies.execution_status = 'execution_verified'
                   AND EXISTS (SELECT 1 FROM winners w
                                WHERE w.id = live_strategies.winner_id
                                  AND w.edge_status = 'edge_validated');
                IF FOUND THEN
                    id := rec.ls_id; promoted := TRUE;
                    reason := COALESCE('promoted by ' || NULLIF(p_actor, ''), 'promoted');
                ELSE
                    id := rec.ls_id; promoted := FALSE;
                    reason := 'skipped: eligibility changed concurrently (re-check failed at write time)';
                END IF;
                RETURN NEXT;
            END IF;
        END IF;
    END LOOP;

    RETURN;
END;
$$ LANGUAGE plpgsql;

-- ─────────────────────────────────────────────────────────────────────────
-- 3. Verify — STRUCTURAL self-check (no row writes). RAISEs on a bad install.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    n_fn       INTEGER;
    fn_src     TEXT;
BEGIN
    -- Both functions present.
    SELECT COUNT(*) INTO n_fn FROM pg_proc
     WHERE proname IN ('promotion_cap_block_reason', 'promote_live_strategy');
    IF n_fn < 2 THEN
        RAISE EXCEPTION '#724 migration FAILED — expected promotion_cap_block_reason + promote_live_strategy (found %)', n_fn;
    END IF;

    -- promote_live_strategy actually CONSULTS the cap gate (not a stale capless body).
    SELECT pg_get_functiondef(p.oid) INTO fn_src
      FROM pg_proc p
     WHERE p.proname = 'promote_live_strategy'
     ORDER BY p.oid DESC
     LIMIT 1;
    IF fn_src NOT LIKE '%promotion_cap_block_reason%' THEN
        RAISE EXCEPTION '#724 migration FAILED — promote_live_strategy does not call promotion_cap_block_reason (cap gate missing)';
    END IF;

    -- The single 4-arg promote signature is preserved (no accidental overload that would
    -- leave a capless 4-arg path).
    SELECT COUNT(*) INTO n_fn FROM pg_proc WHERE proname = 'promote_live_strategy';
    IF n_fn <> 1 THEN
        RAISE EXCEPTION '#724 migration FAILED — expected exactly 1 promote_live_strategy overload, found % (cap-bypass risk)', n_fn;
    END IF;

    RAISE NOTICE '#724 migration OK — promotion_cap_block_reason installed; promote_live_strategy gated; single overload preserved';
END $$;

COMMIT;
