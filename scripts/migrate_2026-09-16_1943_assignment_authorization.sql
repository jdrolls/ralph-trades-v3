-- Issue #1943 — assignment-scoped operator eligibility authorization.
--
-- This migration is additive. It does not seed an authorization, enable a live
-- strategy, or change ft_pipeline_config.invariant_enforced. An authorization
-- is valid only for one live_strategies row, one immutable configuration and
-- the explicitly supported gate codes below.

BEGIN;

CREATE EXTENSION IF NOT EXISTS pgcrypto;

DO $$
BEGIN
    IF to_regclass('live_strategies') IS NULL
       OR to_regclass('winners') IS NULL
       OR to_regclass('sim_accounts') IS NULL
       OR to_regclass('prop_farm_accounts') IS NULL THEN
        RAISE EXCEPTION '#1943 migration refused: required assignment tables are missing';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema='public' AND table_name='sim_accounts'
           AND column_name='broker_account_name'
    ) THEN
        RAISE EXCEPTION '#1943 migration refused: sim_accounts.broker_account_name is missing';
    END IF;
END $$;

-- One row is the current grant record. Snapshot columns are immutable after
-- INSERT; only revocation fields may change. Expiry is evaluated at read time
-- and is also materialized when a new grant is attempted for the assignment.
CREATE TABLE IF NOT EXISTS live_strategy_execution_authorizations (
    id                       BIGSERIAL PRIMARY KEY,
    live_strategy_id         INTEGER NOT NULL REFERENCES live_strategies(id),
    authorization_revision   BIGINT NOT NULL CHECK (authorization_revision > 0),
    idempotency_key          TEXT NOT NULL CHECK (length(trim(idempotency_key)) > 0),
    winner_id                UUID NOT NULL REFERENCES winners(id),
    sim_account_id           INTEGER NOT NULL REFERENCES sim_accounts(id),
    allowed_gate_codes       TEXT[] NOT NULL,
    edge_status_snapshot     TEXT,
    execution_status_snapshot TEXT,
    edge_gate_version        TEXT,
    evidence_snapshot        JSONB NOT NULL DEFAULT '{}'::jsonb,
    configuration_snapshot   JSONB NOT NULL,
    configuration_fingerprint TEXT NOT NULL
        CHECK (configuration_fingerprint ~ '^sha256:[0-9a-f]{64}$'),
    actor                    TEXT NOT NULL CHECK (length(trim(actor)) > 0),
    reason                   TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    expires_at               TIMESTAMPTZ,
    revoked_at               TIMESTAMPTZ,
    revoked_by               TEXT,
    revoked_reason           TEXT,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT live_strategy_exec_auth_gate_codes_chk CHECK (
        cardinality(allowed_gate_codes) > 0
        AND allowed_gate_codes <@ ARRAY['edge_rejected','execution_verification_pending']::TEXT[]
    ),
    CONSTRAINT live_strategy_exec_auth_revocation_pair_chk CHECK (
        (revoked_at IS NULL AND revoked_by IS NULL AND revoked_reason IS NULL)
        OR (revoked_at IS NOT NULL
            AND length(trim(COALESCE(revoked_by, ''))) > 0
            AND length(trim(COALESCE(revoked_reason, ''))) > 0)
    ),
    UNIQUE (live_strategy_id, authorization_revision),
    UNIQUE (idempotency_key)
);

-- There may be one non-revoked record per assignment. Expired records are
-- marked revoked by the BEFORE INSERT trigger below before this index runs.
CREATE UNIQUE INDEX IF NOT EXISTS uq_live_strategy_exec_auth_active
    ON live_strategy_execution_authorizations (live_strategy_id)
    WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_live_strategy_exec_auth_assignment
    ON live_strategy_execution_authorizations (live_strategy_id, created_at DESC);

CREATE TABLE IF NOT EXISTS live_strategy_execution_authorization_events (
    id                 BIGSERIAL PRIMARY KEY,
    authorization_id   BIGINT NOT NULL REFERENCES live_strategy_execution_authorizations(id),
    live_strategy_id   INTEGER NOT NULL REFERENCES live_strategies(id),
    event_type         TEXT NOT NULL CHECK (event_type IN ('grant','revoke','expire','invalidate')),
    actor              TEXT NOT NULL CHECK (length(trim(actor)) > 0),
    reason             TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    payload            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_live_strategy_exec_auth_events_assignment
    ON live_strategy_execution_authorization_events (live_strategy_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_live_strategy_exec_auth_events_auth
    ON live_strategy_execution_authorization_events (authorization_id, created_at DESC);

-- Operator history covers the whole dashboard workflow, including disabled
-- assignment creation and ordinary enable/disable actions that have no grant.
CREATE TABLE IF NOT EXISTS live_strategy_operator_events (
    id                 BIGSERIAL PRIMARY KEY,
    live_strategy_id   INTEGER NOT NULL REFERENCES live_strategies(id),
    authorization_id   BIGINT REFERENCES live_strategy_execution_authorizations(id),
    action             TEXT NOT NULL CHECK (action IN (
        'create_disabled','activate_normal','activate_override','disable',
        'revoke','preview'
    )),
    actor              TEXT NOT NULL CHECK (length(trim(actor)) > 0),
    reason             TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    request_key        TEXT,
    payload            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_live_strategy_operator_events_assignment
    ON live_strategy_operator_events (live_strategy_id, created_at DESC, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_live_strategy_operator_events_request
    ON live_strategy_operator_events (request_key)
    WHERE request_key IS NOT NULL;

CREATE OR REPLACE FUNCTION live_strategy_operator_events_append_only()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '#1943 operator history is append-only';
END;
$$;

CREATE TABLE IF NOT EXISTS live_strategy_runtime_acknowledgements (
    id                       BIGSERIAL PRIMARY KEY,
    live_strategy_id         INTEGER NOT NULL REFERENCES live_strategies(id),
    configuration_fingerprint TEXT NOT NULL
        CHECK (configuration_fingerprint ~ '^sha256:[0-9a-f]{64}$'),
    authorization_id         BIGINT REFERENCES live_strategy_execution_authorizations(id),
    authorization_revision   BIGINT NOT NULL CHECK (authorization_revision >= 0),
    state                    TEXT NOT NULL CHECK (state IN ('loaded','entry_blocked','not_loaded','unknown')),
    detail                   JSONB NOT NULL DEFAULT '{}'::jsonb,
    observed_at              TIMESTAMPTZ NOT NULL,
    received_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_live_strategy_runtime_ack_assignment
    ON live_strategy_runtime_acknowledgements (live_strategy_id, observed_at DESC, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_live_strategy_runtime_ack_current
    ON live_strategy_runtime_acknowledgements (live_strategy_id);

-- Production services connect as `ralph`, while migrations may run as a
-- separate owner. Grant only the operations each service path needs. Keep the
-- block portable for isolated tests where the role may be absent.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
        GRANT SELECT, INSERT, UPDATE ON live_strategy_execution_authorizations TO ralph;
        GRANT SELECT, INSERT ON live_strategy_execution_authorization_events TO ralph;
        GRANT SELECT, INSERT ON live_strategy_operator_events TO ralph;
        GRANT SELECT, INSERT, UPDATE ON live_strategy_runtime_acknowledgements TO ralph;
        GRANT USAGE, SELECT ON SEQUENCE live_strategy_execution_authorizations_id_seq TO ralph;
        GRANT USAGE, SELECT ON SEQUENCE live_strategy_execution_authorization_events_id_seq TO ralph;
        GRANT USAGE, SELECT ON SEQUENCE live_strategy_operator_events_id_seq TO ralph;
        GRANT USAGE, SELECT ON SEQUENCE live_strategy_runtime_acknowledgements_id_seq TO ralph;
    END IF;
END $$;

-- Canonical snapshot used by both the API preview and the database guard.
-- P_overrides is an internal trigger argument containing NEW values for an
-- UPDATE. State fields (is_enabled and execution_status) are intentionally not
-- part of the fingerprint: disable/re-enable and ongoing evidence bookkeeping
-- must not silently manufacture a new configuration.
CREATE OR REPLACE FUNCTION live_strategy_configuration_snapshot(
    p_live_strategy_id INTEGER,
    p_overrides JSONB DEFAULT '{}'::jsonb
) RETURNS JSONB
LANGUAGE plpgsql STABLE AS $$
DECLARE
    result JSONB;
BEGIN
    IF p_overrides IS NULL OR jsonb_typeof(p_overrides) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION '#1943 configuration snapshot refused: overrides must be a JSON object';
    END IF;

    SELECT jsonb_build_object(
        'schema', 'live-strategy-authorization/v1',
        'live_strategy_id', ls.id,
        'winner', jsonb_build_object(
            'id', COALESCE((p_overrides->>'winner_id')::uuid, ls.winner_id),
            'name', w.name,
            'strategy_type_id', w.strategy_type_id,
            'instrument_id', w.instrument_id,
            'parameters', w.parameters
        ),
        'assignment', jsonb_build_object(
            'sim_account_id', COALESCE((p_overrides->>'sim_account_id')::integer, ls.sim_account_id),
            'role', CASE WHEN p_overrides ? 'role' THEN p_overrides->>'role' ELSE ls.role END,
            'contract_size', CASE WHEN p_overrides ? 'contract_size' THEN (p_overrides->>'contract_size')::numeric ELSE ls.contract_size END,
            'max_positions', CASE WHEN p_overrides ? 'max_positions' THEN (p_overrides->>'max_positions')::integer ELSE ls.max_positions END,
            'daily_loss_limit', CASE WHEN p_overrides ? 'daily_loss_limit' THEN (p_overrides->>'daily_loss_limit')::numeric ELSE ls.daily_loss_limit END,
            'max_drawdown', CASE WHEN p_overrides ? 'max_drawdown' THEN (p_overrides->>'max_drawdown')::numeric ELSE ls.max_drawdown END,
            'session_start', CASE WHEN p_overrides ? 'session_start' THEN (p_overrides->>'session_start')::time ELSE ls.session_start END,
            'session_end', CASE WHEN p_overrides ? 'session_end' THEN (p_overrides->>'session_end')::time ELSE ls.session_end END,
            'trading_days', CASE WHEN p_overrides ? 'trading_days' THEN p_overrides->>'trading_days' ELSE ls.trading_days END,
            'entry_timing_mode', CASE WHEN p_overrides ? 'entry_timing_mode' THEN p_overrides->>'entry_timing_mode' ELSE ls.entry_timing_mode END,
            'executor_revision', CASE WHEN p_overrides ? 'executor_revision' THEN p_overrides->>'executor_revision' ELSE ls.executor_revision END
        ),
        'master', jsonb_build_object(
            'id', sa.id,
            'name', sa.name,
            'tradovate_account_id', sa.tradovate_account_id,
            'broker_account_name', sa.broker_account_name,
            'environment', sa.environment,
            'role', sa.role,
            'is_active', sa.is_active
        ),
        'active_followers', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                'id', pfa.id,
                'account_name', pfa.account_name,
                'firm', pfa.firm,
                'account_size', pfa.account_size,
                'drawdown_type', pfa.drawdown_type,
                'status', pfa.status,
                'winner_id', pfa.winner_id,
                'strategy_type', pfa.strategy_type,
                'instrument', pfa.instrument,
                'apex_trail_type', pfa.apex_trail_type
            ) ORDER BY pfa.id)
            FROM prop_farm_accounts pfa
            WHERE pfa.sim_account_id = COALESCE((p_overrides->>'sim_account_id')::integer, ls.sim_account_id)
              AND pfa.status NOT IN ('blown', 'closed')
        ), '[]'::jsonb)
    )
      INTO result
      FROM live_strategies ls
      LEFT JOIN winners w
        ON w.id = COALESCE((p_overrides->>'winner_id')::uuid, ls.winner_id)
      LEFT JOIN sim_accounts sa
        ON sa.id = COALESCE((p_overrides->>'sim_account_id')::integer, ls.sim_account_id)
     WHERE ls.id = p_live_strategy_id;

    RETURN result;
END;
$$;

CREATE OR REPLACE FUNCTION live_strategy_configuration_fingerprint(
    p_live_strategy_id INTEGER,
    p_overrides JSONB DEFAULT '{}'::jsonb
) RETURNS TEXT
LANGUAGE plpgsql STABLE AS $$
DECLARE
    snapshot JSONB;
BEGIN
    snapshot := live_strategy_configuration_snapshot(p_live_strategy_id, p_overrides);
    IF snapshot IS NULL THEN RETURN NULL; END IF;
    RETURN 'sha256:' || encode(digest(snapshot::text, 'sha256'), 'hex');
END;
$$;

CREATE OR REPLACE FUNCTION live_strategy_gate_codes_for_values(
    p_winner_id UUID,
    p_sim_account_id INTEGER,
    p_role TEXT,
    p_is_enabled BOOLEAN,
    p_execution_status TEXT
) RETURNS TEXT[]
LANGUAGE plpgsql STABLE AS $$
DECLARE
    codes TEXT[] := ARRAY[]::TEXT[];
    edge TEXT;
    assignment_ok BOOLEAN;
BEGIN
    IF p_role IS DISTINCT FROM 'live' THEN codes := codes || ARRAY['role_not_live']; END IF;
    IF p_is_enabled IS DISTINCT FROM TRUE THEN codes := codes || ARRAY['assignment_disabled']; END IF;
    IF NOT EXISTS (SELECT 1 FROM sim_accounts WHERE id = p_sim_account_id AND is_active = TRUE) THEN
        codes := codes || ARRAY['account_inactive_or_missing'];
    END IF;

    SELECT w.edge_status, COALESCE(w.assignment_eligible, FALSE)
      INTO edge, assignment_ok FROM winners w WHERE w.id = p_winner_id;
    IF NOT FOUND OR edge IS NULL THEN
        codes := codes || ARRAY['winner_edge_unknown'];
    ELSIF edge = 'edge_rejected' THEN
        codes := codes || ARRAY['edge_rejected'];
    ELSIF edge = 'edge_rejected_final' THEN
        codes := codes || ARRAY['edge_rejection_terminal'];
    ELSIF edge <> 'edge_validated' THEN
        codes := codes || ARRAY['edge_status_unknown'];
    END IF;
    IF assignment_ok IS DISTINCT FROM TRUE THEN
        codes := codes || ARRAY['winner_assignment_ineligible'];
    END IF;

    CASE p_execution_status
        WHEN 'execution_verified', 'grandfathered' THEN NULL;
        WHEN 'pending', 'verifying' THEN codes := codes || ARRAY['execution_verification_pending'];
        WHEN 'exec_failed' THEN codes := codes || ARRAY['execution_verification_failed'];
        WHEN 'quarantined' THEN codes := codes || ARRAY['execution_quarantined'];
        ELSE codes := codes || ARRAY['execution_status_unknown'];
    END CASE;
    RETURN codes;
END;
$$;

CREATE OR REPLACE FUNCTION live_strategy_gate_codes(
    p_live_strategy_id INTEGER
) RETURNS TEXT[]
LANGUAGE plpgsql STABLE AS $$
DECLARE result TEXT[];
BEGIN
    SELECT live_strategy_gate_codes_for_values(ls.winner_id, ls.sim_account_id, ls.role,
                                               ls.is_enabled, ls.execution_status)
      INTO result
      FROM live_strategies ls WHERE ls.id = p_live_strategy_id;
    RETURN COALESCE(result, ARRAY['assignment_missing']::TEXT[]);
END;
$$;

CREATE OR REPLACE FUNCTION live_strategy_entry_eligibility_for_values(
    p_live_strategy_id INTEGER,
    p_overrides JSONB DEFAULT '{}'::jsonb
) RETURNS JSONB
LANGUAGE plpgsql STABLE AS $$
DECLARE
    r RECORD;
    winner_edge TEXT;
    gates TEXT[];
    snapshot JSONB;
    fingerprint TEXT;
    auth RECORD;
    normal_ok BOOLEAN := FALSE;
    legacy_ok BOOLEAN := FALSE;
    override_ok BOOLEAN := FALSE;
    grandfather_ok BOOLEAN := FALSE;
    auth_state TEXT := 'none';
    assignment_ok BOOLEAN := FALSE;
BEGIN
    SELECT ls.*,
           CASE WHEN p_overrides ? 'winner_id' THEN (p_overrides->>'winner_id')::uuid ELSE ls.winner_id END AS effective_winner_id,
           CASE WHEN p_overrides ? 'sim_account_id' THEN (p_overrides->>'sim_account_id')::integer ELSE ls.sim_account_id END AS effective_sim_account_id,
           CASE WHEN p_overrides ? 'role' THEN p_overrides->>'role' ELSE ls.role END AS effective_role,
           CASE WHEN p_overrides ? 'is_enabled' THEN (p_overrides->>'is_enabled')::boolean ELSE ls.is_enabled END AS effective_is_enabled,
           CASE WHEN p_overrides ? 'execution_status' THEN p_overrides->>'execution_status' ELSE ls.execution_status END AS effective_execution_status
      INTO r
      FROM live_strategies ls
     WHERE ls.id = p_live_strategy_id;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('eligible',false,'normal_eligible',false,'legacy_continuation_eligible',false,'override_eligible',false,
                                  'gate_codes',ARRAY['assignment_missing']::TEXT[],'authorization_state','none');
    END IF;

    gates := live_strategy_gate_codes_for_values(r.effective_winner_id, r.effective_sim_account_id,
                                                 r.effective_role, r.effective_is_enabled,
                                                 r.effective_execution_status);
    SELECT w.edge_status, COALESCE(w.assignment_eligible, FALSE)
      INTO winner_edge, assignment_ok
      FROM winners w WHERE w.id = r.effective_winner_id;

    SELECT (c.grandfather_cutover_at IS NULL
            OR c.grandfather_ttl_days <= 0
            OR now() <= c.grandfather_cutover_at + make_interval(days => c.grandfather_ttl_days))
      INTO grandfather_ok
      FROM ft_pipeline_config c WHERE c.id = TRUE;
    grandfather_ok := COALESCE(grandfather_ok, FALSE);

    -- The executor's current load contract deliberately keeps an already
    -- enabled live seat in the running set after a later evidence demotion.
    -- This continuation is not permission to activate or re-enable the seat.
    legacy_ok := r.effective_role = 'live'
             AND r.effective_is_enabled = TRUE
             AND EXISTS (SELECT 1 FROM sim_accounts sa WHERE sa.id=r.effective_sim_account_id AND sa.is_active=TRUE)
             AND r.effective_execution_status IN ('execution_verified','grandfathered');

    -- Normal semantics remain strict, except for the existing unexpired
    -- grandfather continuation. Unsupported/terminal statuses never qualify.
    normal_ok := r.effective_role = 'live'
             AND r.effective_is_enabled = TRUE
             AND EXISTS (SELECT 1 FROM sim_accounts sa WHERE sa.id=r.effective_sim_account_id AND sa.is_active=TRUE)
             AND assignment_ok = TRUE
             AND ((r.effective_execution_status = 'execution_verified' AND winner_edge = 'edge_validated')
                  OR (r.effective_execution_status = 'grandfathered' AND grandfather_ok));

    snapshot := live_strategy_configuration_snapshot(p_live_strategy_id, p_overrides);
    fingerprint := live_strategy_configuration_fingerprint(p_live_strategy_id, p_overrides);
    IF snapshot IS NOT NULL AND fingerprint IS NOT NULL THEN
        SELECT a.* INTO auth
          FROM live_strategy_execution_authorizations a
         WHERE a.live_strategy_id = p_live_strategy_id
           AND a.revoked_at IS NULL
           AND (a.expires_at IS NULL OR a.expires_at > now())
           AND a.winner_id = r.effective_winner_id
           AND a.sim_account_id = r.effective_sim_account_id
           AND a.configuration_fingerprint = fingerprint
         ORDER BY a.authorization_revision DESC
         LIMIT 1;
        IF FOUND THEN
            auth_state := 'active';
            IF r.effective_role = 'live' AND r.effective_is_enabled = TRUE
               AND cardinality(gates) > 0
               AND gates <@ auth.allowed_gate_codes
               AND gates <@ ARRAY['edge_rejected','execution_verification_pending']::TEXT[] THEN
                override_ok := TRUE;
            END IF;
        ELSE
            SELECT CASE WHEN a.revoked_at IS NOT NULL THEN 'revoked'
                        WHEN a.expires_at IS NOT NULL AND a.expires_at <= now() THEN 'expired'
                        WHEN a.configuration_fingerprint IS DISTINCT FROM fingerprint THEN 'fingerprint_mismatch'
                        ELSE 'inactive' END
              INTO auth_state
              FROM live_strategy_execution_authorizations a
             WHERE a.live_strategy_id = p_live_strategy_id
             ORDER BY a.authorization_revision DESC
             LIMIT 1;
            auth_state := COALESCE(auth_state, 'none');
        END IF;
    END IF;

    RETURN jsonb_build_object(
        'eligible', legacy_ok OR normal_ok OR override_ok,
        'normal_eligible', normal_ok,
        'legacy_continuation_eligible', legacy_ok,
        'override_eligible', override_ok,
        'gate_codes', to_jsonb(gates),
        'authorization_state', auth_state,
        'authorization_id', CASE WHEN override_ok THEN auth.id ELSE NULL END,
        'authorization_revision', CASE WHEN override_ok THEN auth.authorization_revision ELSE NULL END,
        'authorization_fingerprint', CASE WHEN override_ok THEN auth.configuration_fingerprint ELSE NULL END,
        'configuration_fingerprint', fingerprint
    );
END;
$$;

CREATE OR REPLACE FUNCTION live_strategy_entry_eligibility(
    p_live_strategy_id INTEGER
) RETURNS JSONB
LANGUAGE SQL STABLE AS $$
    SELECT live_strategy_entry_eligibility_for_values($1, '{}'::jsonb)
$$;

CREATE OR REPLACE FUNCTION live_strategy_active_authorization_revision(
    p_live_strategy_id INTEGER
) RETURNS BIGINT
LANGUAGE SQL STABLE AS $$
    SELECT a.authorization_revision
      FROM live_strategy_execution_authorizations a
     WHERE a.live_strategy_id = $1
       AND a.revoked_at IS NULL
       AND (a.expires_at IS NULL OR a.expires_at > now())
       AND a.configuration_fingerprint = live_strategy_configuration_fingerprint($1)
     ORDER BY a.authorization_revision DESC
     LIMIT 1
$$;

CREATE OR REPLACE FUNCTION live_strategy_entry_eligible(
    p_live_strategy_id INTEGER
) RETURNS BOOLEAN
LANGUAGE plpgsql STABLE AS $$
DECLARE
    r RECORD;
    has_authorization BOOLEAN;
BEGIN
    SELECT ls.*,
           EXISTS (SELECT 1 FROM live_strategy_execution_authorizations a
                   WHERE a.live_strategy_id=ls.id) AS has_authorization,
           EXISTS (SELECT 1 FROM sim_accounts sa
                   WHERE sa.id=ls.sim_account_id AND sa.is_active=TRUE) AS account_active
      INTO r
      FROM live_strategies ls WHERE ls.id=p_live_strategy_id;
    IF NOT FOUND THEN RETURN FALSE; END IF;
    -- Preserve the executor's pre-feature continuation contract for rows that
    -- have never entered the authorization workflow. Once authorization
    -- history exists, revocation/expiry/config mismatch must be authoritative.
    IF r.is_enabled=TRUE AND r.account_active=TRUE AND NOT r.has_authorization
       AND (r.role <> 'live' OR r.execution_status IN ('execution_verified','grandfathered')) THEN
        RETURN TRUE;
    END IF;
    -- With authorization history, legacy continuation is no longer a bypass:
    -- a revoked/expired/mismatched grant must stop entry until a fresh grant or
    -- ordinary current evidence independently qualifies the assignment.
    RETURN COALESCE(
        ((live_strategy_entry_eligibility(p_live_strategy_id)->>'normal_eligible')::BOOLEAN
         OR (live_strategy_entry_eligibility(p_live_strategy_id)->>'override_eligible')::BOOLEAN),
        FALSE
    );
END;
$$;

-- Strict activation is separate from continuation. It is used by promotion
-- shaped writes and remains strict even if the historical enforcement flag is
-- temporarily OFF. Grandfathered rows and already enabled demoted rows are
-- continuation eligible, never newly activatable without a valid override.
CREATE OR REPLACE FUNCTION live_strategy_activation_eligibility_for_values(
    p_live_strategy_id INTEGER,
    p_overrides JSONB DEFAULT '{}'::jsonb
) RETURNS JSONB
LANGUAGE plpgsql STABLE AS $$
DECLARE
    entry JSONB;
    r RECORD;
    winner_edge TEXT;
    strict_normal BOOLEAN := FALSE;
BEGIN
    entry := live_strategy_entry_eligibility_for_values(p_live_strategy_id, p_overrides);
    SELECT ls.*,
           CASE WHEN p_overrides ? 'winner_id' THEN (p_overrides->>'winner_id')::uuid ELSE ls.winner_id END AS effective_winner_id,
           CASE WHEN p_overrides ? 'sim_account_id' THEN (p_overrides->>'sim_account_id')::integer ELSE ls.sim_account_id END AS effective_sim_account_id,
           CASE WHEN p_overrides ? 'role' THEN p_overrides->>'role' ELSE ls.role END AS effective_role,
           CASE WHEN p_overrides ? 'is_enabled' THEN (p_overrides->>'is_enabled')::boolean ELSE ls.is_enabled END AS effective_is_enabled,
           CASE WHEN p_overrides ? 'execution_status' THEN p_overrides->>'execution_status' ELSE ls.execution_status END AS effective_execution_status
      INTO r FROM live_strategies ls WHERE ls.id=p_live_strategy_id;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('eligible',false,'normal_eligible',false,'override_eligible',false,
                                  'gate_codes',ARRAY['assignment_missing']::TEXT[],'authorization_state','none');
    END IF;
    SELECT w.edge_status INTO winner_edge FROM winners w WHERE w.id=r.effective_winner_id;
    strict_normal := r.effective_role='live' AND r.effective_is_enabled=TRUE
                  AND r.effective_execution_status='execution_verified'
                  AND winner_edge='edge_validated'
                  AND EXISTS (SELECT 1 FROM winners w
                              WHERE w.id=r.effective_winner_id
                                AND w.assignment_eligible=TRUE)
                  AND EXISTS (SELECT 1 FROM sim_accounts sa WHERE sa.id=r.effective_sim_account_id AND sa.is_active=TRUE);
    RETURN entry || jsonb_build_object(
        'eligible', strict_normal OR COALESCE((entry->>'override_eligible')::BOOLEAN,FALSE),
        'normal_eligible', strict_normal,
        'legacy_continuation_eligible', FALSE,
        'activation_policy', 'strict'
    );
END;
$$;

CREATE OR REPLACE FUNCTION live_strategy_activation_eligibility(
    p_live_strategy_id INTEGER
) RETURNS JSONB
LANGUAGE SQL STABLE AS $$
    SELECT live_strategy_activation_eligibility_for_values($1, '{}'::jsonb)
$$;

CREATE OR REPLACE FUNCTION live_strategy_activation_eligible(
    p_live_strategy_id INTEGER
) RETURNS BOOLEAN
LANGUAGE SQL STABLE AS $$
    SELECT COALESCE((live_strategy_activation_eligibility($1)->>'eligible')::BOOLEAN, FALSE)
$$;

CREATE OR REPLACE FUNCTION live_strategy_config_fingerprint(
    p_live_strategy_id INTEGER,
    p_overrides JSONB DEFAULT '{}'::jsonb
) RETURNS TEXT
LANGUAGE SQL STABLE AS $$
    SELECT live_strategy_configuration_fingerprint($1, $2)
$$;

-- Expiration is materialized before a replacement grant is indexed. The
-- advisory lock serializes two concurrent grant attempts for the same seat.
CREATE OR REPLACE FUNCTION live_strategy_execution_authorization_before_insert()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    expected_fingerprint TEXT;
    expected_snapshot JSONB;
    assignment_winner UUID;
    assignment_sim INTEGER;
    current_edge TEXT;
    current_status TEXT;
BEGIN
    PERFORM pg_advisory_xact_lock(1943::integer, NEW.live_strategy_id::integer);
    UPDATE live_strategy_execution_authorizations
       SET revoked_at = now(), revoked_by = 'system', revoked_reason = 'expired'
     WHERE live_strategy_id = NEW.live_strategy_id
       AND revoked_at IS NULL
       AND expires_at IS NOT NULL
       AND expires_at <= now();

    SELECT ls.winner_id, ls.sim_account_id, ls.execution_status, w.edge_status
      INTO assignment_winner, assignment_sim, current_status, current_edge
      FROM live_strategies ls
      LEFT JOIN winners w ON w.id=ls.winner_id
     WHERE ls.id=NEW.live_strategy_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION '#1943 authorization refused: live_strategy_id does not exist';
    END IF;
    IF NEW.winner_id IS DISTINCT FROM assignment_winner
       OR NEW.sim_account_id IS DISTINCT FROM assignment_sim THEN
        RAISE EXCEPTION '#1943 authorization refused: winner/account must match the assignment';
    END IF;
    expected_fingerprint := live_strategy_configuration_fingerprint(NEW.live_strategy_id);
    expected_snapshot := live_strategy_configuration_snapshot(NEW.live_strategy_id);
    IF NEW.configuration_fingerprint IS DISTINCT FROM expected_fingerprint
       OR NEW.configuration_snapshot IS DISTINCT FROM expected_snapshot THEN
        RAISE EXCEPTION '#1943 authorization refused: configuration snapshot/fingerprint does not match the assignment';
    END IF;
    IF NEW.edge_status_snapshot IS DISTINCT FROM current_edge
       OR NEW.execution_status_snapshot IS DISTINCT FROM current_status THEN
        RAISE EXCEPTION '#1943 authorization refused: evidence snapshot does not match current assignment evidence';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION live_strategy_execution_authorization_immutable()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION '#1943 authorization records are immutable; revoke the authorization instead';
    END IF;
    IF OLD.live_strategy_id IS DISTINCT FROM NEW.live_strategy_id
       OR OLD.authorization_revision IS DISTINCT FROM NEW.authorization_revision
       OR OLD.idempotency_key IS DISTINCT FROM NEW.idempotency_key
       OR OLD.winner_id IS DISTINCT FROM NEW.winner_id
       OR OLD.sim_account_id IS DISTINCT FROM NEW.sim_account_id
       OR OLD.allowed_gate_codes IS DISTINCT FROM NEW.allowed_gate_codes
       OR OLD.edge_status_snapshot IS DISTINCT FROM NEW.edge_status_snapshot
       OR OLD.execution_status_snapshot IS DISTINCT FROM NEW.execution_status_snapshot
       OR OLD.edge_gate_version IS DISTINCT FROM NEW.edge_gate_version
       OR OLD.evidence_snapshot IS DISTINCT FROM NEW.evidence_snapshot
       OR OLD.configuration_snapshot IS DISTINCT FROM NEW.configuration_snapshot
       OR OLD.configuration_fingerprint IS DISTINCT FROM NEW.configuration_fingerprint
       OR OLD.actor IS DISTINCT FROM NEW.actor
       OR OLD.reason IS DISTINCT FROM NEW.reason
       OR OLD.expires_at IS DISTINCT FROM NEW.expires_at
       OR OLD.created_at IS DISTINCT FROM NEW.created_at
       OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at)
       OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_by IS DISTINCT FROM OLD.revoked_by)
       OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_reason IS DISTINCT FROM OLD.revoked_reason) THEN
        RAISE EXCEPTION '#1943 authorization grant snapshot is immutable; create a fresh revision';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION live_strategy_execution_authorization_event_fn()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE event_name TEXT; event_actor TEXT; event_reason TEXT;
BEGIN
    IF TG_OP = 'INSERT' THEN
        event_name := 'grant'; event_actor := NEW.actor; event_reason := NEW.reason;
        INSERT INTO live_strategy_execution_authorization_events
            (authorization_id, live_strategy_id, event_type, actor, reason, payload)
        VALUES (NEW.id, NEW.live_strategy_id, event_name, event_actor, event_reason,
                jsonb_build_object('authorization_revision',NEW.authorization_revision,
                                   'allowed_gate_codes',NEW.allowed_gate_codes,
                                   'configuration_fingerprint',NEW.configuration_fingerprint));
        RETURN NEW;
    END IF;
    IF NEW.revoked_at IS NULL OR OLD.revoked_at IS NOT NULL THEN RETURN NEW; END IF;
    event_name := CASE
        WHEN NEW.revoked_reason = 'expired' OR (NEW.expires_at IS NOT NULL AND NEW.revoked_at >= NEW.expires_at) THEN 'expire'
        WHEN NEW.revoked_reason IN ('configuration_changed','configuration_fingerprint_changed') THEN 'invalidate'
        ELSE 'revoke' END;
    event_actor := COALESCE(NEW.revoked_by, 'system');
    event_reason := COALESCE(NEW.revoked_reason, 'revoked');
    INSERT INTO live_strategy_execution_authorization_events
        (authorization_id, live_strategy_id, event_type, actor, reason, payload)
    VALUES (NEW.id, NEW.live_strategy_id, event_name, event_actor, event_reason,
            jsonb_build_object('revoked_at',NEW.revoked_at,
                               'configuration_fingerprint',NEW.configuration_fingerprint));
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION live_strategy_execution_authorization_events_append_only()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '#1943 authorization history is append-only';
END;
$$;

CREATE OR REPLACE FUNCTION invalidate_live_strategy_authorization_if_changed()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    UPDATE live_strategy_execution_authorizations a
       SET revoked_at = now(), revoked_by = 'system', revoked_reason = 'configuration_changed'
     WHERE a.live_strategy_id = NEW.id
       AND a.revoked_at IS NULL
       AND a.configuration_fingerprint IS DISTINCT FROM live_strategy_configuration_fingerprint(NEW.id);
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION invalidate_live_strategy_authorizations_for_sim()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE sid INTEGER; sim_ids INTEGER[] := ARRAY[]::INTEGER[];
BEGIN
    IF TG_OP <> 'INSERT' AND OLD.sim_account_id IS NOT NULL THEN
        sim_ids := sim_ids || OLD.sim_account_id;
    END IF;
    IF TG_OP <> 'DELETE' AND NEW.sim_account_id IS NOT NULL THEN
        sim_ids := sim_ids || NEW.sim_account_id;
    END IF;
    FOR sid IN SELECT DISTINCT ls.id FROM live_strategies ls WHERE ls.sim_account_id = ANY(sim_ids) LOOP
        UPDATE live_strategy_execution_authorizations a
           SET revoked_at = now(), revoked_by = 'system', revoked_reason = 'configuration_changed'
         WHERE a.live_strategy_id = sid
           AND a.revoked_at IS NULL
           AND a.configuration_fingerprint IS DISTINCT FROM live_strategy_configuration_fingerprint(sid);
    END LOOP;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION invalidate_live_strategy_authorizations_for_winner()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE sid INTEGER;
BEGIN
    FOR sid IN SELECT id FROM live_strategies WHERE winner_id IN (OLD.id, NEW.id) LOOP
        UPDATE live_strategy_execution_authorizations a
           SET revoked_at = now(), revoked_by = 'system', revoked_reason = 'configuration_changed'
         WHERE a.live_strategy_id = sid
           AND a.revoked_at IS NULL
           AND a.configuration_fingerprint IS DISTINCT FROM live_strategy_configuration_fingerprint(sid);
    END LOOP;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS live_strategy_execution_authorization_expire ON live_strategy_execution_authorizations;
CREATE TRIGGER live_strategy_execution_authorization_expire
    BEFORE INSERT ON live_strategy_execution_authorizations
    FOR EACH ROW EXECUTE FUNCTION live_strategy_execution_authorization_before_insert();
DROP TRIGGER IF EXISTS live_strategy_execution_authorization_immutable ON live_strategy_execution_authorizations;
CREATE TRIGGER live_strategy_execution_authorization_immutable
    BEFORE UPDATE OR DELETE ON live_strategy_execution_authorizations
    FOR EACH ROW EXECUTE FUNCTION live_strategy_execution_authorization_immutable();
DROP TRIGGER IF EXISTS live_strategy_execution_authorization_event ON live_strategy_execution_authorizations;
CREATE TRIGGER live_strategy_execution_authorization_event
    AFTER INSERT OR UPDATE OF revoked_at ON live_strategy_execution_authorizations
    FOR EACH ROW EXECUTE FUNCTION live_strategy_execution_authorization_event_fn();
DROP TRIGGER IF EXISTS live_strategy_execution_authorization_events_append_only ON live_strategy_execution_authorization_events;
CREATE TRIGGER live_strategy_execution_authorization_events_append_only
    BEFORE UPDATE OR DELETE ON live_strategy_execution_authorization_events
    FOR EACH ROW EXECUTE FUNCTION live_strategy_execution_authorization_events_append_only();
DROP TRIGGER IF EXISTS live_strategy_operator_events_append_only ON live_strategy_operator_events;
CREATE TRIGGER live_strategy_operator_events_append_only
    BEFORE UPDATE OR DELETE ON live_strategy_operator_events
    FOR EACH ROW EXECUTE FUNCTION live_strategy_operator_events_append_only();
DROP TRIGGER IF EXISTS live_strategy_authorization_invalidate ON live_strategies;
CREATE TRIGGER live_strategy_authorization_invalidate
    AFTER UPDATE OF winner_id, sim_account_id, role, contract_size, max_positions,
                    daily_loss_limit, max_drawdown, session_start, session_end,
                    trading_days, entry_timing_mode, executor_revision
    ON live_strategies FOR EACH ROW
    EXECUTE FUNCTION invalidate_live_strategy_authorization_if_changed();

DROP TRIGGER IF EXISTS sim_account_authorization_invalidate ON sim_accounts;
CREATE TRIGGER sim_account_authorization_invalidate
    AFTER UPDATE OF name, tradovate_account_id, broker_account_name, environment, role, is_active
    ON sim_accounts FOR EACH ROW
    EXECUTE FUNCTION invalidate_live_strategy_authorizations_for_sim();

DROP TRIGGER IF EXISTS prop_account_authorization_invalidate ON prop_farm_accounts;
CREATE TRIGGER prop_account_authorization_invalidate
    AFTER INSERT OR UPDATE OR DELETE ON prop_farm_accounts
    FOR EACH ROW
    EXECUTE FUNCTION invalidate_live_strategy_authorizations_for_sim();

DROP TRIGGER IF EXISTS winner_authorization_invalidate ON winners;
CREATE TRIGGER winner_authorization_invalidate
    AFTER UPDATE OF name, strategy_type_id, instrument_id, parameters, contract_size,
                    base_timeframe, required_timeframes
    ON winners FOR EACH ROW
    EXECUTE FUNCTION invalidate_live_strategy_authorizations_for_winner();

-- Replace the #1496 guard body while retaining its legacy normal and
-- grandfather rules. Override checks are evaluated only when the final row is
-- live+enabled and are therefore still protected by all unrelated DB guards.
CREATE OR REPLACE FUNCTION live_strategies_verification_guard_fn() RETURNS TRIGGER AS $$
DECLARE
    enforced BOOLEAN; cutover_at TIMESTAMP; ttl_days INTEGER; cfg_missing BOOLEAN := FALSE;
    w_edge VARCHAR; legal BOOLEAN; gf_continuation BOOLEAN; gf_unexpired BOOLEAN;
    v_identity_changed BOOLEAN := FALSE; v_promotion BOOLEAN := TRUE;
    v_activation JSONB; v_override_ok BOOLEAN := FALSE;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        v_identity_changed := (NEW.winner_id IS DISTINCT FROM OLD.winner_id
                            OR NEW.sim_account_id IS DISTINCT FROM OLD.sim_account_id
                            OR NEW.session_start IS DISTINCT FROM OLD.session_start
                            OR NEW.session_end IS DISTINCT FROM OLD.session_end
                            OR NEW.trading_days IS DISTINCT FROM OLD.trading_days);
        v_promotion := (OLD.role IS DISTINCT FROM 'live'
                     OR OLD.is_enabled IS DISTINCT FROM TRUE
                     OR v_identity_changed
                     OR NEW.execution_status IS DISTINCT FROM OLD.execution_status);
    END IF;
    IF TG_OP = 'UPDATE' AND v_identity_changed THEN NEW.execution_evidence_reset_at := NOW(); END IF;

    SELECT invariant_enforced, grandfather_cutover_at, grandfather_ttl_days
      INTO enforced, cutover_at, ttl_days FROM ft_pipeline_config WHERE id=TRUE;
    IF NOT FOUND THEN
        RAISE WARNING 'FT-pipeline: ft_pipeline_config row missing — failing CLOSED';
        enforced := TRUE; cfg_missing := TRUE; cutover_at := NULL; ttl_days := 0;
    END IF;
    -- The flag controls historical enforcement on housekeeping writes. A
    -- promotion is still evaluated strictly while it is OFF, so a staged
    -- deployment cannot become an activation bypass.
    IF NOT enforced AND NOT (NEW.role='live' AND NEW.is_enabled=TRUE AND v_promotion) THEN RETURN NEW; END IF;

    IF TG_OP = 'UPDATE' AND v_identity_changed THEN
        IF OLD.execution_status='grandfathered' AND NEW.execution_status IS DISTINCT FROM 'grandfathered' THEN
            RAISE EXCEPTION 'FT-pipeline identity pin: grandfathered identity change on live_strategies.id=%',NEW.id;
        END IF;
        IF OLD.execution_status='execution_verified' AND NEW.execution_status='execution_verified' THEN
            RAISE EXCEPTION 'FT-pipeline identity pin: execution_verified identity change on live_strategies.id=%',NEW.id;
        END IF;
    END IF;
    IF TG_OP='UPDATE' AND NEW.execution_status IS DISTINCT FROM OLD.execution_status THEN
        legal := CASE OLD.execution_status
            WHEN 'pending' THEN NEW.execution_status IN ('verifying','exec_failed','quarantined')
            WHEN 'verifying' THEN NEW.execution_status IN ('execution_verified','exec_failed','quarantined','pending')
            WHEN 'execution_verified' THEN NEW.execution_status IN ('verifying','exec_failed','quarantined')
            WHEN 'exec_failed' THEN NEW.execution_status IN ('verifying','pending','quarantined')
            WHEN 'quarantined' THEN NEW.execution_status IN ('verifying','pending','exec_failed')
            WHEN 'grandfathered' THEN NEW.execution_status IN ('verifying','execution_verified','exec_failed','quarantined','pending')
            ELSE FALSE END;
        IF NOT legal THEN RAISE EXCEPTION 'FT-pipeline transition guard: illegal execution_status transition % -> % on live_strategies.id=%',OLD.execution_status,NEW.execution_status,NEW.id; END IF;
    END IF;

    -- Failure/quarantine transitions reduce entry eligibility and must always
    -- remain writable. An active override never authorizes these states, so
    -- the shared entry predicate blocks the seat immediately while monitoring
    -- retains the truthful evidence that caused the block.
    IF TG_OP='UPDATE'
       AND NEW.execution_status IS DISTINCT FROM OLD.execution_status
       AND NEW.execution_status IN ('exec_failed','quarantined') THEN
        RETURN NEW;
    END IF;

    IF NEW.role='live' AND NEW.is_enabled=TRUE THEN
        v_activation := live_strategy_activation_eligibility_for_values(NEW.id, jsonb_build_object(
            'winner_id',NEW.winner_id,'sim_account_id',NEW.sim_account_id,'role',NEW.role,
            'is_enabled',NEW.is_enabled,'execution_status',NEW.execution_status,
            'contract_size',NEW.contract_size,'max_positions',NEW.max_positions,
            'daily_loss_limit',NEW.daily_loss_limit,'max_drawdown',NEW.max_drawdown,
            'session_start',NEW.session_start,'session_end',NEW.session_end,
            'trading_days',NEW.trading_days,'entry_timing_mode',NEW.entry_timing_mode,
            'executor_revision',NEW.executor_revision));
        v_override_ok := COALESCE((v_activation->>'override_eligible')::BOOLEAN,FALSE);

        IF NOT v_promotion AND (NEW.execution_status IN ('execution_verified','grandfathered') OR v_override_ok) THEN
            NULL;
        ELSIF NEW.execution_status='grandfathered' THEN
            gf_continuation := TG_OP='UPDATE' AND OLD.role='live' AND OLD.is_enabled=TRUE
                            AND OLD.execution_status='grandfathered' AND NOT v_identity_changed;
            gf_unexpired := NOT cfg_missing AND (cutover_at IS NULL OR ttl_days IS NULL OR ttl_days<=0
                            OR NOW() <= cutover_at + make_interval(days=>ttl_days));
            IF NOT (gf_continuation AND gf_unexpired) THEN
                RAISE EXCEPTION 'FT-pipeline invariant: grandfathered exemption requires an unexpired unchanged live continuation (live_strategies.id=%)',NEW.id;
            END IF;
        ELSIF NEW.execution_status='execution_verified' THEN
            SELECT edge_status INTO w_edge FROM winners WHERE id=NEW.winner_id;
            IF COALESCE((v_activation->>'normal_eligible')::BOOLEAN,FALSE)
               OR (v_promotion AND v_override_ok) THEN NULL;
            ELSE RAISE EXCEPTION 'FT-pipeline invariant: live+enabled id=% requires edge_validated winner or exact active override (edge_status=%)',NEW.id,COALESCE(w_edge,'<missing>'); END IF;
        ELSIF v_override_ok AND NEW.execution_status IN ('pending','verifying') THEN
            NULL;
        ELSE
            RAISE EXCEPTION 'FT-pipeline invariant: live+enabled id=% requires execution_verified/edge_validated or exact active override (execution_status=%)',NEW.id,NEW.execution_status;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Verify the policy is actually attached. Reusing the established trigger
-- name preserves its ordering relative to the other live_strategies guards.
DROP TRIGGER IF EXISTS trg_live_strategies_verification_guard ON live_strategies;
CREATE TRIGGER trg_live_strategies_verification_guard
    BEFORE INSERT OR UPDATE ON live_strategies
    FOR EACH ROW EXECUTE FUNCTION live_strategies_verification_guard_fn();

DO $$
DECLARE guard_ok BOOLEAN;
BEGIN
    IF to_regprocedure('live_strategy_gate_codes(integer)') IS NULL
       OR to_regprocedure('live_strategy_entry_eligibility(integer)') IS NULL
       OR to_regprocedure('live_strategy_activation_eligibility(integer)') IS NULL
       OR to_regprocedure('live_strategy_active_authorization_revision(integer)') IS NULL
       OR to_regprocedure('live_strategy_configuration_fingerprint(integer,jsonb)') IS NULL
       OR to_regprocedure('live_strategies_verification_guard_fn()') IS NULL THEN
        RAISE EXCEPTION '#1943 migration self-check failed: required SQL contracts are missing';
    END IF;
    SELECT EXISTS (
        SELECT 1 FROM pg_trigger t
        WHERE t.tgrelid='live_strategies'::regclass
          AND t.tgname='trg_live_strategies_verification_guard'
          AND t.tgenabled IN ('O','A')
          AND t.tgfoid='live_strategies_verification_guard_fn()'::regprocedure
          AND (t.tgtype & 1)=1 AND (t.tgtype & 2)=2
          AND (t.tgtype & 4)=4 AND (t.tgtype & 16)=16
    ) INTO guard_ok;
    IF NOT guard_ok THEN
        RAISE EXCEPTION '#1943 migration self-check failed: verification trigger is missing, disabled, or miswired';
    END IF;
END $$;

COMMIT;
