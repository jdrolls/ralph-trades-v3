-- ═══════════════════════════════════════════════════════════════════════════
-- migrate_2026-07-29_firm_instrument_policy.sql  (#1324)
-- ═══════════════════════════════════════════════════════════════════════════
-- Materialize the PER-FIRM instrument ban layer into SQL, and make it gate.
--
-- WHY THIS EXISTS
-- ---------------
-- The #698 matrix (engine/src/core/firm_instrument_matrix.py) has always had a
-- DISALLOWED state, but until now nothing per-firm ever resolved to it, so the
-- SQL enforcement path could mirror the whole matrix with a single global check:
--     IF v_active IS FALSE THEN ... instruments.active=false
-- That equivalence held only while every ban was global. It broke on 2026-07-28.
--
-- Tradeify carries no US treasury products. Seat 560 (ZN on TDFYSL50762429131)
-- had all six orders broker-rejected:
--     "Your maximum order quantity has been met... Limit: 0 Current: 2.
--      Scope: ZNU6 Rule #3527"
-- ZN is globally active (instruments.active = TRUE) and trades fine on other
-- firms — so `instruments.active` STRUCTURALLY CANNOT express this ban. A
-- per-firm layer is the only representation that can.
--
-- DESIGN — mirrors firm_hft_policy (#761 C), the established per-firm-policy shape
-- ------------------------------------------------------------------------------
--   * firm_instrument_policy   = the materialized per-firm ban table, seeded from
--     firm_instrument_matrix.per_firm_disallowed_cells(). A drift test pins the
--     seed here to the Python source of truth, so the two cannot silently diverge.
--   * firm_instrument_block_reason(firm, instrument_id) = the shared lookup. It
--     normalizes the instrument_id the SAME way the Python base_symbol() does
--     (strip a '.<letter>.<digits>' continuous-contract suffix, uppercase), so
--     'zn.v.0' / 'ZN.v.0' / 'ZN' all resolve to the ZN ban. Returns a
--     provenance-bearing reason, or NULL when nothing bans the pair.
--   * promotion_cap_block_reason() = CREATE OR REPLACE, adding the per-firm gate
--     immediately after the global hard-exclude. Everything else is byte-preserved
--     from migrate_2026-06-22_firm_hft_deploy_policy.sql.
--
-- GLOBAL bans are deliberately NOT seeded here. They already enforce via
-- instruments.active=false; duplicating them would create two sources of truth
-- for one ban. This table carries ONLY bans that are per-firm by nature.
--
-- FAIL-CLOSED ON THE BAN, DEFAULT-ALLOW ON ABSENCE: a (firm, instrument) pair with
-- no row here is NOT blocked — absence means "no known ban" (UNKNOWN), which the
-- Python matrix also refuses to hard-exclude on. That is the same conservative
-- posture as the global check's `IS FALSE` (which excludes NULL). Note this is a
-- deliberate asymmetry from #1100's lesson: here absence genuinely means "no ban
-- asserted", and the alternative (block everything unverified) would halt the
-- fleet — but the DISALLOWED path itself is fail-closed and unconditional.
--
-- Idempotent: CREATE TABLE IF NOT EXISTS, seed via ON CONFLICT DO UPDATE (the seed
-- IS the source of truth, so a re-run re-asserts it — unlike firm_hft_policy where
-- operator edits must survive), CREATE OR REPLACE FUNCTION.
--
-- Wrapped in BEGIN;/COMMIT; so a failed structural verify rolls the whole apply back.
-- ═══════════════════════════════════════════════════════════════════════════

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. firm_instrument_policy — per-firm instrument bans the global layer can't hold.
-- ─────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS firm_instrument_policy (
    firm       TEXT        NOT NULL,
    symbol     TEXT        NOT NULL,
    state      TEXT        NOT NULL DEFAULT 'disallowed',
    provenance TEXT        NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (firm, symbol),
    CONSTRAINT firm_instrument_policy_state_chk CHECK (state IN ('disallowed'))
);

COMMENT ON TABLE firm_instrument_policy IS
  'Per-firm instrument bans (#1324) — the DISALLOWED cells of the #698 matrix that '
  'instruments.active cannot express (globally active, legal elsewhere, banned on '
  'THIS firm). Seeded from firm_instrument_matrix.per_firm_disallowed_cells(); a '
  'drift test pins the two together. Enforced at firm_instrument_block_reason(), '
  'which promotion_cap_block_reason() and bench enrollment both call. Absence of a '
  'row = no known ban (UNKNOWN), which does NOT block.';

COMMENT ON COLUMN firm_instrument_policy.symbol IS
  'Base symbol, uppercase, continuous-contract suffix stripped (ZN, not ZN.v.0) — '
  'matches firm_instrument_matrix.base_symbol().';

-- Seed = the #1324 Tradeify rates ban. ON CONFLICT DO UPDATE because this table is
-- a MATERIALIZED VIEW of the Python matrix, not operator-editable state: re-applying
-- must re-assert the matrix, not preserve a local edit. To change a ban, change
-- FIRM_OVERRIDES and re-seed — never UPDATE this table by hand.
INSERT INTO firm_instrument_policy (firm, symbol, state, provenance) VALUES
    ('tradeify', 'UB', 'disallowed', 'Tradeify supported-products article (help.tradeify.co art. 10468222, article-dated 2026-05-20, re-read 2026-07-29) lists a CLOSED product set containing NO US treasury futures — only EUREX bond futures. Corroborated by broker rejection ''max order quantity Limit: 0 Scope: ZNU6 Rule #3527'' on seat 560, 2026-07-28 (#1324).'),
    ('tradeify', 'ZB', 'disallowed', 'Tradeify supported-products article (help.tradeify.co art. 10468222, article-dated 2026-05-20, re-read 2026-07-29) lists a CLOSED product set containing NO US treasury futures — only EUREX bond futures. Corroborated by broker rejection ''max order quantity Limit: 0 Scope: ZNU6 Rule #3527'' on seat 560, 2026-07-28 (#1324).'),
    ('tradeify', 'ZF', 'disallowed', 'Tradeify supported-products article (help.tradeify.co art. 10468222, article-dated 2026-05-20, re-read 2026-07-29) lists a CLOSED product set containing NO US treasury futures — only EUREX bond futures. Corroborated by broker rejection ''max order quantity Limit: 0 Scope: ZNU6 Rule #3527'' on seat 560, 2026-07-28 (#1324).'),
    ('tradeify', 'ZN', 'disallowed', 'Tradeify supported-products article (help.tradeify.co art. 10468222, article-dated 2026-05-20, re-read 2026-07-29) lists a CLOSED product set containing NO US treasury futures — only EUREX bond futures. Corroborated by broker rejection ''max order quantity Limit: 0 Scope: ZNU6 Rule #3527'' on seat 560, 2026-07-28 (#1324).'),
    ('tradeify', 'ZT', 'disallowed', 'Tradeify supported-products article (help.tradeify.co art. 10468222, article-dated 2026-05-20, re-read 2026-07-29) lists a CLOSED product set containing NO US treasury futures — only EUREX bond futures. Corroborated by broker rejection ''max order quantity Limit: 0 Scope: ZNU6 Rule #3527'' on seat 560, 2026-07-28 (#1324).')
ON CONFLICT (firm, symbol) DO UPDATE
    SET state      = EXCLUDED.state,
        provenance = EXCLUDED.provenance,
        updated_at = now();

-- ─────────────────────────────────────────────────────────────────────────
-- 2. firm_instrument_block_reason() — the shared per-firm ban lookup.
-- ─────────────────────────────────────────────────────────────────────────
-- Mirrors firm_instrument_matrix.base_symbol(): strip a trailing
-- '.<letter>.<digits>' continuous-contract suffix, then uppercase. Uppercasing
-- matters — a lower-case instrument_id must NOT miss the ban and fail-open.
--
-- A NULL firm (sim account not mapped to a prop_farm_accounts row) returns NULL:
-- no firm => no firm-specific ban, matching firm_hft_policy's default-allow posture.
CREATE OR REPLACE FUNCTION firm_instrument_block_reason(
    p_firm          TEXT,
    p_instrument_id TEXT
) RETURNS TEXT AS $$
DECLARE
    v_symbol TEXT;
    v_prov   TEXT;
BEGIN
    IF p_firm IS NULL OR btrim(p_firm) = '' OR p_instrument_id IS NULL THEN
        RETURN NULL;
    END IF;

    v_symbol := upper(regexp_replace(btrim(p_instrument_id), '\.[A-Za-z]\.[0-9]+$', ''));

    SELECT fip.provenance INTO v_prov
      FROM firm_instrument_policy fip
     WHERE fip.firm = lower(btrim(p_firm))
       AND fip.symbol = v_symbol
       AND fip.state = 'disallowed'
     LIMIT 1;

    IF v_prov IS NULL THEN
        RETURN NULL;
    END IF;

    RETURN format('firm_instrument_disallowed: %s is not tradable on %s — %s',
                  v_symbol, lower(btrim(p_firm)), v_prov);
END;
$$ LANGUAGE plpgsql STABLE;

COMMENT ON FUNCTION firm_instrument_block_reason(TEXT, TEXT) IS
  'Per-firm instrument ban lookup (#1324). Returns a provenance-bearing reason when '
  'the (firm, instrument) pair is DISALLOWED, else NULL. Normalizes instrument_id '
  'like firm_instrument_matrix.base_symbol(). NULL firm => NULL (no ban).';

-- ─────────────────────────────────────────────────────────────────────────
-- 3. promotion_cap_block_reason() — CREATE OR REPLACE with the per-firm gate.
-- ─────────────────────────────────────────────────────────────────────────
-- Body byte-preserved from migrate_2026-06-22_firm_hft_deploy_policy.sql EXCEPT:
--   * DECLARE: + v_firm_instrument_block TEXT;
--   * a new PER-FIRM INSTRUMENT BAN block inserted AFTER the global hard-exclude
--     and BEFORE the HFT gate. Signature, lock contract, HFT policy, and caps are
--     unchanged — promote_live_strategy()'s 1-arg call site stays valid.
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
    v_trades_per_day  DOUBLE PRECISION;  -- #761 C: winners.trades_per_tradeable_day (HFT classifier)
    v_hft_banned_firm TEXT;              -- #761 C: a mapped firm with hft_allowed=FALSE, else NULL
    v_firm_instrument_block TEXT;        -- #1324: per-firm instrument ban reason, else NULL
BEGIN
    -- Resolve the candidate. strategy_type_id + instrument_id are on winners; symbol+active on instruments.
    SELECT ls.role, w.strategy_type_id, w.instrument_id, i.symbol, i.active, w.trades_per_tradeable_day
      INTO v_role, v_strategy_type, v_instrument_id, v_symbol, v_active, v_trades_per_day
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

    -- HARD-EXCLUDE (GLOBAL) — payout-unsafe instrument. `IS FALSE` deliberately excludes
    -- NULL (instrument absent from the table => UNKNOWN, which does NOT hard-exclude —
    -- matches the Python matrix's conservative is_payout_safe_excluded).
    IF v_active IS FALSE THEN
        RETURN format('hard_excluded: instrument %s is payout-unsafe (instruments.active=false)',
                      COALESCE(v_symbol, v_instrument_id));
    END IF;

    -- HARD-EXCLUDE (PER-FIRM) — #1324. The ban instruments.active cannot express: the
    -- instrument is globally active and legal on other firms, but THIS firm will not
    -- trade it (Tradeify carries no US treasuries; ZN orders are rejected with a
    -- max-qty-0 rule). Resolve the firm through the candidate's sim_account exactly the
    -- way the HFT gate does. Defensive: block if ANY firm the sim_account maps to bans
    -- the instrument — don't deploy where it could land on a ban.
    SELECT firm_instrument_block_reason(pf.firm, COALESCE(v_symbol, v_instrument_id))
      INTO v_firm_instrument_block
      FROM live_strategies ls3
      JOIN prop_farm_accounts pf ON pf.sim_account_id = ls3.sim_account_id
     WHERE ls3.id = p_live_strategy_id
       AND firm_instrument_block_reason(pf.firm, COALESCE(v_symbol, v_instrument_id)) IS NOT NULL
     ORDER BY pf.firm
     LIMIT 1;
    IF v_firm_instrument_block IS NOT NULL THEN
        RETURN v_firm_instrument_block;
    END IF;

    -- HFT-CLASS DEPLOY POLICY (#761 Workstream C) — block an HFT-class candidate from
    -- promoting onto a firm whose rule set bans high-frequency / over-trading. DEFAULT
    -- ALLOW: a firm with no firm_hft_policy row (or hft_allowed=TRUE) permits HFT, so this
    -- gate is DORMANT until a firm is flagged hft_allowed=FALSE. A candidate whose sim_account
    -- maps to NO funded prop_farm_accounts row (firm unresolved) is allowed (NULL firm => no
    -- ban) — matching the default-allow posture. HFT-class := strategy_type in the HFT set OR
    -- trades_per_tradeable_day >= 2.0 (the HFT frequency floor). Defensive: block if ANY firm
    -- the candidate's sim_account maps to bans HFT (don't deploy where it could land on a ban).
    IF (v_strategy_type IN ('grid_scalp', 'micro_scalp')
        OR COALESCE(v_trades_per_day, 0) >= 2.0) THEN
        SELECT pf.firm INTO v_hft_banned_firm
          FROM live_strategies ls2
          JOIN prop_farm_accounts pf ON pf.sim_account_id = ls2.sim_account_id
          JOIN firm_hft_policy   fhp ON fhp.firm = pf.firm
         WHERE ls2.id = p_live_strategy_id
           AND fhp.hft_allowed IS FALSE
         ORDER BY pf.firm
         LIMIT 1;
        IF v_hft_banned_firm IS NOT NULL THEN
            RETURN format('hft_prohibited_on_firm: %s is HFT-class (banned on %s)',
                          COALESCE(v_strategy_type, '<null>'), v_hft_banned_firm);
        END IF;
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

    RETURN NULL;  -- passes hard-exclude (global + per-firm) + HFT policy + all caps
END;
$$ LANGUAGE plpgsql STABLE;

-- ─────────────────────────────────────────────────────────────────────────
-- 4. Verify — STRUCTURAL + BEHAVIORAL self-check. RAISEs on a bad install.
-- ─────────────────────────────────────────────────────────────────────────
-- Deliberately NOT a bare presence check (the #1310 / verifier-fidelity lesson):
-- the ban is exercised through the real lookup function on the real seeded rows,
-- including the suffixed + lower-case forms an actual instrument_id takes.
DO $$
DECLARE
    n_tab   INTEGER;
    n_seed  INTEGER;
    has_gate BOOLEAN;
BEGIN
    SELECT COUNT(*) INTO n_tab FROM information_schema.tables
     WHERE table_name = 'firm_instrument_policy';
    IF n_tab <> 1 THEN
        RAISE EXCEPTION 'verify: firm_instrument_policy table missing after apply';
    END IF;

    SELECT COUNT(*) INTO n_seed FROM firm_instrument_policy
     WHERE firm = 'tradeify' AND symbol IN ('ZN','ZB','ZF','ZT','UB') AND state = 'disallowed';
    IF n_seed <> 5 THEN
        RAISE EXCEPTION 'verify: expected 5 seeded tradeify rates bans, found %', n_seed;
    END IF;

    -- BEHAVIOR: the exact production shapes must all resolve to a ban.
    IF firm_instrument_block_reason('tradeify', 'ZN.v.0') IS NULL THEN
        RAISE EXCEPTION 'verify: suffixed ZN.v.0 not blocked on tradeify';
    END IF;
    IF firm_instrument_block_reason('tradeify', 'zn.v.0') IS NULL THEN
        RAISE EXCEPTION 'verify: lower-case zn.v.0 not blocked on tradeify (fail-open on case)';
    END IF;
    IF firm_instrument_block_reason('TRADEIFY', 'ZN') IS NULL THEN
        RAISE EXCEPTION 'verify: upper-case firm not blocked (fail-open on firm case)';
    END IF;

    -- NEGATIVE: the ban must be per-firm, not global, and must not over-block.
    IF firm_instrument_block_reason('apex', 'ZN.v.0') IS NOT NULL THEN
        RAISE EXCEPTION 'verify: ZN wrongly blocked on apex — the ban leaked past its firm';
    END IF;
    IF firm_instrument_block_reason('tradeify', 'ES.v.0') IS NOT NULL THEN
        RAISE EXCEPTION 'verify: ES wrongly blocked on tradeify — the ban over-matched';
    END IF;
    IF firm_instrument_block_reason(NULL, 'ZN.v.0') IS NOT NULL THEN
        RAISE EXCEPTION 'verify: NULL firm must not block';
    END IF;

    -- The replaced promotion_cap_block_reason() must carry the per-firm gate (source-level),
    -- AND must still carry the HFT gate it inherited (guard against replacing with a stale body).
    SELECT pg_get_functiondef(p.oid) LIKE '%firm_instrument_block_reason%'
       AND pg_get_functiondef(p.oid) LIKE '%hft_prohibited_on_firm%'
      INTO has_gate
      FROM pg_proc p
     WHERE p.proname = 'promotion_cap_block_reason'
     LIMIT 1;
    IF has_gate IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION 'verify: promotion_cap_block_reason() lost the per-firm or HFT gate';
    END IF;

    RAISE NOTICE 'verify: firm_instrument_policy + per-firm ban gate OK';
END $$;

COMMIT;
