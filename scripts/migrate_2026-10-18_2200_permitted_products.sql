-- Issue #2200 (part b) — per-firm / per-account product entitlement + activation gate.
--
-- WHY: strategy 1336 (ZB.v.0) was enabled 2026-10-08 onto Bulenox follower
-- BX-M103090050562, which is not entitled to trade ZB. Every copied order was
-- "Rejected at RMS - Product code not permissioned (ZB)" for 4 sessions. The
-- activation path had no firm/product dimension.
--
-- WHAT:
--   * firm_permitted_products — explicit entitlement evidence keyed by
--     (firm, product_root), with an optional per-account override row
--     (account_name NOT NULL) that wins over the firm default for that account.
--   * follower_product_permission(firm, account, instrument_id) — the single SQL
--     resolver: account row > firm row (deny) > firm_instrument_policy ban (#1324)
--     > firm row (permit) > unknown.
--   * live_strategy_product_permission_denials(winner, sim_account) — every
--     active follower of the master that resolves to permitted=false.
--   * live_strategy_activation_eligibility_for_values is deliberately NOT
--     modified: the #1963 verification guard calls it on every UPDATE of an
--     enabled live row (executor state writes), so a product gate there would
--     make continuation writes RAISE on an override-authorized seat once a deny
--     row appears. Enforcement lives ONLY at activation edges: the API
--     pre-check (live_strategy_product_permission_denials) and the trigger below.
--   * live_strategy_gate_taxonomy row `product_not_permissioned` — operational,
--     non-waivable; the API emits the code directly and the dashboard reads the
--     taxonomy to classify it.
--   * trg_live_strategies_product_permission_guard — refuses any enable,
--     enabled INSERT, or winner/master re-point of a live seat whose follower is
--     denied (fires before the #1943/#1963 verification guard). An unchanged
--     enabled seat returns early, so executor continuation writes never see it.
--
-- ABSENT-ROW POLICY: unknown (no row, no #1324 ban) is ALLOWED. The issue body
-- proposes fail-closed for unknown, but the acceptance criteria only require the
-- explicit Bulenox/ZB refusal; denying unknown would block every activation on a
-- product a firm has never filled. This is an OWNER DECISION — flipping it is a
-- one-line change in follower_product_permission's final RETURN.
--
-- RESIDUAL RISK (deliberate): the gate covers live_strategies edges (enable,
-- enabled INSERT, winner/master re-point), the API activation paths, and the API
-- prop-farm attach paths (POST/PUT /api/prop-farm/accounts check post-write
-- values in-transaction via live_strategy_product_permission_denials). Only
-- DIRECT SQL writes to prop_farm_accounts (INSERT, sim_account_id change, status
-- revival from blown/closed) remain unblocked: money-path code writes account
-- status there, and a raising trigger on that table risks the same
-- continuation-write breakage the security review caught. Those are caught by
-- the hourly copier_coverage_reconcile as a CRITICAL product_not_permissioned
-- finding, and at seat deploy by its --check-* gate.
--
-- Entry eligibility (executor continuation) is deliberately NOT changed.
-- Idempotent; run as the migration owner (postgres). Grants are conditional.

BEGIN;

DO $$
BEGIN
    IF to_regclass('live_strategies') IS NULL
       OR to_regclass('winners') IS NULL
       OR to_regclass('prop_farm_accounts') IS NULL
       OR to_regclass('firm_instrument_policy') IS NULL
       OR to_regclass('live_strategy_gate_taxonomy') IS NULL
       OR to_regprocedure('live_strategy_entry_eligibility_for_values(integer,jsonb)') IS NULL THEN
        RAISE EXCEPTION '#2200 migration refused: #1324/#1943/#1963 prerequisites are missing';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS firm_permitted_products (
    id            BIGSERIAL PRIMARY KEY,
    firm          TEXT        NOT NULL,
    account_name  TEXT,
    product_root  TEXT        NOT NULL,
    permitted     BOOLEAN     NOT NULL,
    source        TEXT        NOT NULL,
    evidence      JSONB       NOT NULL DEFAULT '{}'::jsonb,
    observed_at   TIMESTAMPTZ NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT firm_permitted_products_firm_chk
        CHECK (firm <> '' AND firm = lower(btrim(firm))),
    CONSTRAINT firm_permitted_products_account_chk
        CHECK (account_name IS NULL OR btrim(account_name) <> ''),
    CONSTRAINT firm_permitted_products_root_chk
        CHECK (product_root ~ '^[A-Z0-9]{1,8}$'),
    CONSTRAINT firm_permitted_products_source_chk
        CHECK (source IN ('observed_reject', 'observed_fill', 'firm_published', 'operator')),
    CONSTRAINT firm_permitted_products_evidence_chk
        CHECK (jsonb_typeof(evidence) = 'object')
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_firm_permitted_products_firm
    ON firm_permitted_products (firm, product_root)
    WHERE account_name IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_firm_permitted_products_account
    ON firm_permitted_products (firm, (lower(btrim(account_name))), product_root)
    WHERE account_name IS NOT NULL;

COMMENT ON TABLE firm_permitted_products IS
  '#2200 product entitlement evidence. account_name NULL = firm default; non-NULL = '
  'per-account override (wins for that account). Resolved only through '
  'follower_product_permission(). Absent row = unknown = allowed (owner decision).';

-- Seed from the observed 2026-10-08..13 RMS rejects. DO NOTHING so a later
-- operator/observed correction survives a re-run.
INSERT INTO firm_permitted_products
    (firm, account_name, product_root, permitted, source, evidence, observed_at)
VALUES (
    'bulenox', NULL, 'ZB', FALSE, 'observed_reject',
    jsonb_build_object(
        'issue', '#2200',
        'live_strategy_id', 1336,
        'follower', 'BX-M103090050562',
        'native_error', 'Rejected at RMS - Product code not permissioned (ZB)',
        'observed', jsonb_build_array('2026-10-08T18:33:45Z', '2026-10-09T11:58:31Z', '2026-10-13T13:20:43Z'),
        'note', 'No prop account at any firm has ever filled a treasury; firm-wide denial is the conservative scope.'
    ),
    '2026-10-08 18:33:45+00'
)
ON CONFLICT (firm, product_root) WHERE account_name IS NULL DO NOTHING;

INSERT INTO live_strategy_gate_taxonomy
    (gate_code, gate_class, ordinary_override_allowed, operator_direct_allowed, description, introduced_by)
VALUES
    ('product_not_permissioned', 'operational', FALSE, FALSE,
     'a follower firm/account is not entitled to trade the winner product root', '#2200')
ON CONFLICT (gate_code) DO UPDATE
    SET gate_class = EXCLUDED.gate_class,
        ordinary_override_allowed = EXCLUDED.ordinary_override_allowed,
        operator_direct_allowed = EXCLUDED.operator_direct_allowed,
        description = EXCLUDED.description,
        introduced_by = EXCLUDED.introduced_by;

-- Resolution order (most specific evidence first):
--   1. account-scoped row  -> decides outright (true or false)
--   2. firm-scoped row permitted=false -> denied
--   3. firm_instrument_policy 'disallowed' (#1324 published ban) -> denied
--   4. firm-scoped row permitted=true -> permitted
--   5. otherwise unknown -> permitted IS NULL (callers treat as allowed)
-- A firm-level permit never overrides a published #1324 ban (fail closed on
-- conflict); only account-specific evidence can.
CREATE OR REPLACE FUNCTION follower_product_permission(
    p_firm TEXT,
    p_account_name TEXT,
    p_instrument_id TEXT
) RETURNS JSONB
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_firm TEXT := lower(btrim(p_firm));
    v_account TEXT := lower(btrim(p_account_name));
    v_root TEXT;
    v_permitted BOOLEAN;
    v_source TEXT;
    v_observed TIMESTAMPTZ;
    v_firm_permitted BOOLEAN;
    v_firm_source TEXT;
    v_firm_observed TIMESTAMPTZ;
BEGIN
    IF v_firm IS NULL OR v_firm = '' OR p_instrument_id IS NULL OR btrim(p_instrument_id) = '' THEN
        RETURN jsonb_build_object('product_root', NULL, 'permitted', NULL,
                                  'scope', 'unknown', 'source', NULL, 'observed_at', NULL);
    END IF;
    v_root := upper(split_part(btrim(p_instrument_id), '.', 1));

    IF v_account IS NOT NULL AND v_account <> '' THEN
        SELECT fpp.permitted, fpp.source, fpp.observed_at
          INTO v_permitted, v_source, v_observed
          FROM firm_permitted_products fpp
         WHERE fpp.firm = v_firm
           AND fpp.account_name IS NOT NULL
           AND lower(btrim(fpp.account_name)) = v_account
           AND fpp.product_root = v_root;
        IF v_permitted IS NOT NULL THEN
            RETURN jsonb_build_object('product_root', v_root, 'permitted', v_permitted,
                                      'scope', 'account', 'source', v_source, 'observed_at', v_observed);
        END IF;
    END IF;

    SELECT fpp.permitted, fpp.source, fpp.observed_at
      INTO v_firm_permitted, v_firm_source, v_firm_observed
      FROM firm_permitted_products fpp
     WHERE fpp.firm = v_firm
       AND fpp.account_name IS NULL
       AND fpp.product_root = v_root;
    IF v_firm_permitted IS FALSE THEN
        RETURN jsonb_build_object('product_root', v_root, 'permitted', FALSE,
                                  'scope', 'firm', 'source', v_firm_source, 'observed_at', v_firm_observed);
    END IF;

    IF EXISTS (SELECT 1 FROM firm_instrument_policy fip
                WHERE fip.firm = v_firm AND upper(fip.symbol) = v_root AND fip.state = 'disallowed') THEN
        RETURN jsonb_build_object('product_root', v_root, 'permitted', FALSE,
                                  'scope', 'firm_instrument_policy', 'source', 'firm_instrument_policy',
                                  'observed_at', NULL);
    END IF;

    IF v_firm_permitted IS TRUE THEN
        RETURN jsonb_build_object('product_root', v_root, 'permitted', TRUE,
                                  'scope', 'firm', 'source', v_firm_source, 'observed_at', v_firm_observed);
    END IF;

    -- Unknown: allowed by policy (see header). Owner decision point.
    RETURN jsonb_build_object('product_root', v_root, 'permitted', NULL,
                              'scope', 'unknown', 'source', NULL, 'observed_at', NULL);
END;
$$;

-- Active followers use the same predicate as live_strategy_configuration_snapshot
-- (status NOT IN blown/closed), so the gate and the fingerprint agree on the set.
CREATE OR REPLACE FUNCTION live_strategy_product_permission_denials(
    p_winner_id UUID,
    p_sim_account_id INTEGER
) RETURNS JSONB
LANGUAGE SQL STABLE AS $$
    SELECT COALESCE(jsonb_agg(
               jsonb_build_object('prop_farm_account_id', pfa.id,
                                  'account_name', pfa.account_name,
                                  'firm', lower(btrim(pfa.firm))) || perm.result
               ORDER BY pfa.id), '[]'::jsonb)
      FROM winners w
      JOIN prop_farm_accounts pfa
        ON pfa.sim_account_id = p_sim_account_id
       AND pfa.status NOT IN ('blown', 'closed')
     CROSS JOIN LATERAL (
         SELECT follower_product_permission(pfa.firm, pfa.account_name, w.instrument_id) AS result
     ) perm
     WHERE w.id = p_winner_id
       AND (perm.result->>'permitted') = 'false'
$$;

-- Direct SQL enable / promotion path: name the refusal. Fires only when a row
-- becomes (or is re-pointed as) an enabled live seat; an unchanged enabled seat
-- is continuation and is not re-evaluated here.
CREATE OR REPLACE FUNCTION live_strategies_product_permission_guard_fn()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    v_denials JSONB;
BEGIN
    IF NEW.role IS DISTINCT FROM 'live' OR NEW.is_enabled IS DISTINCT FROM TRUE THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE'
       AND OLD.role = 'live' AND OLD.is_enabled = TRUE
       AND NEW.winner_id IS NOT DISTINCT FROM OLD.winner_id
       AND NEW.sim_account_id IS NOT DISTINCT FROM OLD.sim_account_id THEN
        RETURN NEW;
    END IF;
    v_denials := live_strategy_product_permission_denials(NEW.winner_id, NEW.sim_account_id);
    IF jsonb_array_length(v_denials) > 0 THEN
        RAISE EXCEPTION 'product_not_permissioned: live_strategies.id=% follower(s) not entitled to product: %',
            NEW.id, v_denials::text
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_live_strategies_product_permission_guard ON live_strategies;
CREATE TRIGGER trg_live_strategies_product_permission_guard
    BEFORE INSERT OR UPDATE ON live_strategies
    FOR EACH ROW EXECUTE FUNCTION live_strategies_product_permission_guard_fn();

-- Services connect as `ralph`; this migration runs as the owner (postgres).
-- INSERT/UPDATE are for the off-money-path reject learner
-- (scripts/product_permissions.py --learn) and operator corrections.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
        GRANT SELECT, INSERT, UPDATE ON firm_permitted_products TO ralph;
        GRANT USAGE, SELECT ON SEQUENCE firm_permitted_products_id_seq TO ralph;
        GRANT EXECUTE ON FUNCTION follower_product_permission(TEXT,TEXT,TEXT) TO ralph;
        GRANT EXECUTE ON FUNCTION live_strategy_product_permission_denials(UUID,INTEGER) TO ralph;
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM firm_permitted_products
                    WHERE firm='bulenox' AND account_name IS NULL AND product_root='ZB') THEN
        RAISE EXCEPTION '#2200 self-check failed: bulenox/ZB entitlement row missing';
    END IF;
    IF (follower_product_permission('bulenox', NULL, 'ZB.v.0')->>'permitted')
       IS DISTINCT FROM (SELECT permitted::text FROM firm_permitted_products
                          WHERE firm='bulenox' AND account_name IS NULL AND product_root='ZB') THEN
        RAISE EXCEPTION '#2200 self-check failed: resolver disagrees with the bulenox/ZB row';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM live_strategy_gate_taxonomy
                    WHERE gate_code='product_not_permissioned' AND gate_class='operational'
                      AND NOT operator_direct_allowed AND NOT ordinary_override_allowed) THEN
        RAISE EXCEPTION '#2200 self-check failed: product_not_permissioned is not a non-waivable operational gate';
    END IF;
    IF to_regprocedure('live_strategy_activation_eligibility_for_values(integer,jsonb)') IS NULL THEN
        RAISE EXCEPTION '#2200 self-check failed: #1943 activation eligibility contract is missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_trigger t
                    WHERE t.tgrelid='live_strategies'::regclass
                      AND t.tgname='trg_live_strategies_product_permission_guard'
                      AND t.tgenabled IN ('O','A')) THEN
        RAISE EXCEPTION '#2200 self-check failed: product permission guard is not attached';
    END IF;
END $$;

COMMIT;
