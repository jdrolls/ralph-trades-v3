-- ═══════════════════════════════════════════════════════════════════════════
-- migrate_2026-06-22_firm_hft_deploy_policy.sql  (#761 Workstream C)
-- ═══════════════════════════════════════════════════════════════════════════
-- Per-firm HFT deploy policy. An HFT-class strategy (grid_scalp / micro_scalp, or
-- trades_per_tradeable_day >= the HFT frequency floor) can still be discovered,
-- forward-tested, and traded live — it is simply NOT promoted onto a prop firm whose
-- rule set bans high-frequency / over-trading. This is a deployment-policy decision,
-- not a fidelity failure and not a reason to suppress the strategy globally.
--
-- DEFAULT ALLOW-ALL (zero behavior change on apply): `firm_hft_policy` defaults every
-- firm to hft_allowed = TRUE, so the gate is DORMANT until an operator flips a firm to
-- FALSE. A candidate whose sim_account maps to NO funded prop_farm_accounts row (firm
-- unresolved) is allowed (NULL firm => no ban). To activate a ban:
--     UPDATE firm_hft_policy SET hft_allowed = FALSE, note = '<why>', updated_at = now()
--      WHERE firm = '<firm>';
--
-- Enforcement point: promotion_cap_block_reason() — the same advisory-locked,
-- bypass-proof chokepoint that already enforces hard-exclude + diversity caps (#724),
-- called by promote_live_strategy(). The HFT check is inserted AFTER hard-exclude and
-- BEFORE the diversity caps; everything else in the function is byte-preserved from
-- migrate_2026-06-20_promotion_diversity_caps.sql.
--
-- Idempotent: CREATE TABLE IF NOT EXISTS + seed via ON CONFLICT DO NOTHING (re-running
-- never clobbers an operator's later hft_allowed=FALSE edit), and CREATE OR REPLACE FN.
--
-- Wrapped in BEGIN;/COMMIT; (mirrors every sibling migration) so the whole apply is
-- all-or-nothing: if the trailing structural-verify DO RAISEs on a bad install, the
-- table create, seed, and function replace ALL roll back rather than leaving partial state.
-- ═══════════════════════════════════════════════════════════════════════════

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. firm_hft_policy — per-firm HFT deploy permission. Default: every firm allowed.
-- ─────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS firm_hft_policy (
    firm        TEXT        PRIMARY KEY,
    hft_allowed BOOLEAN     NOT NULL DEFAULT TRUE,
    note        TEXT,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

COMMENT ON TABLE firm_hft_policy IS
  'Per-firm HFT deploy policy (#761 C). hft_allowed=FALSE blocks HFT-class strategies '
  'from promoting onto that firm at promotion_cap_block_reason(). Default allow-all; '
  'a missing row also = allowed.';

-- Seed all currently-known firms as ALLOWED so the policy surface is discoverable.
-- ON CONFLICT DO NOTHING preserves any operator-set FALSE on re-run.
INSERT INTO firm_hft_policy (firm, hft_allowed, note) VALUES
    ('apex',     TRUE, 'default allow — set FALSE if Apex bans HFT'),
    ('tradeify', TRUE, 'default allow — set FALSE if Tradeify bans HFT'),
    ('mffu',     TRUE, 'default allow — set FALSE if MFFU bans HFT'),
    ('bulenox',  TRUE, 'default allow — set FALSE if Bulenox bans HFT'),
    ('lucid',    TRUE, 'default allow — set FALSE if Lucid bans HFT'),
    ('goat',     TRUE, 'default allow — set FALSE if Goat bans HFT'),
    ('blusky',   TRUE, 'default allow — set FALSE if BluSky bans HFT'),
    ('tradeday', TRUE, 'default allow — set FALSE if TradeDay bans HFT')
ON CONFLICT (firm) DO NOTHING;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. promotion_cap_block_reason() — CREATE OR REPLACE with the HFT-ban gate.
-- ─────────────────────────────────────────────────────────────────────────
-- Body is byte-preserved from migrate_2026-06-20_promotion_diversity_caps.sql EXCEPT:
--   * DECLARE: + v_trades_per_day DOUBLE PRECISION;  + v_hft_banned_firm TEXT;
--   * the resolve SELECT also fetches w.trades_per_tradeable_day INTO v_trades_per_day.
--   * a new HFT-CLASS DEPLOY POLICY block is inserted AFTER the hard-exclude block and
--     BEFORE the v_inst_key assignment. Signature, lock contract, caps, and hard-exclude
--     are unchanged — promote_live_strategy()'s 1-arg call site stays valid.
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

    -- HARD-EXCLUDE — payout-unsafe instrument (#698 is_payout_safe_excluded ≡ instruments.active=false
    -- today; see header + drift test). `IS FALSE` deliberately excludes NULL (instrument absent
    -- from the table => UNKNOWN, which does NOT hard-exclude — matches the Python matrix's
    -- conservative is_payout_safe_excluded).
    IF v_active IS FALSE THEN
        RETURN format('hard_excluded: instrument %s is payout-unsafe (instruments.active=false)',
                      COALESCE(v_symbol, v_instrument_id));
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

    RETURN NULL;  -- passes hard-exclude + HFT policy + all caps
END;
$$ LANGUAGE plpgsql STABLE;

-- ─────────────────────────────────────────────────────────────────────────
-- 3. Verify — STRUCTURAL self-check (no row writes). RAISEs on a bad install.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    n_tab INTEGER;
    n_col INTEGER;
    has_hft_block BOOLEAN;
BEGIN
    SELECT COUNT(*) INTO n_tab FROM information_schema.tables
     WHERE table_name = 'firm_hft_policy';
    IF n_tab <> 1 THEN
        RAISE EXCEPTION 'verify: firm_hft_policy table missing after apply';
    END IF;

    SELECT COUNT(*) INTO n_col FROM information_schema.columns
     WHERE table_name = 'firm_hft_policy' AND column_name = 'hft_allowed'
       AND data_type = 'boolean';
    IF n_col <> 1 THEN
        RAISE EXCEPTION 'verify: firm_hft_policy.hft_allowed boolean column missing';
    END IF;

    -- The replaced promotion_cap_block_reason() must carry the HFT gate (source-level).
    SELECT pg_get_functiondef(p.oid) LIKE '%hft_prohibited_on_firm%'
      INTO has_hft_block
      FROM pg_proc p
     WHERE p.proname = 'promotion_cap_block_reason'
     LIMIT 1;
    IF has_hft_block IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION 'verify: promotion_cap_block_reason() does not carry the HFT-ban gate';
    END IF;

    RAISE NOTICE 'verify: firm_hft_policy + promotion_cap_block_reason HFT gate OK';
END $$;

COMMIT;
