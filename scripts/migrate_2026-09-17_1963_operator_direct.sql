-- Issue #1963 — operator-direct authorization tier and SQL-owned gate taxonomy.
--
-- Forward-only companion to #1943.  The ordinary_override tier and its two
-- historical gate codes retain their exact semantics.  operator_direct can
-- cover classified evidence/lifecycle/assignment gates only; operational or
-- unknown gates fail closed.  This migration does not alter executor/runtime
-- risk, broker, session, copier, position, or reconciliation guards.

BEGIN;

DO $$
BEGIN
    IF to_regclass('live_strategy_execution_authorizations') IS NULL
       OR to_regclass('live_strategy_execution_authorization_events') IS NULL
       OR to_regclass('live_strategy_operator_events') IS NULL
       OR to_regprocedure('live_strategy_entry_eligibility_for_values(integer,jsonb)') IS NULL
       OR to_regprocedure('live_strategy_gate_codes_for_values(uuid,integer,text,boolean,text)') IS NULL THEN
        RAISE EXCEPTION '#1963 migration refused: #1943 authorization contracts are missing';
    END IF;
END $$;

-- This table is the single SQL authority for eligibility-gate classification.
-- Producers may expose an unclassified code, but no authorization can use it
-- until a reviewed migration adds it here.
CREATE TABLE IF NOT EXISTS live_strategy_gate_taxonomy (
    gate_code              TEXT PRIMARY KEY,
    gate_class             TEXT NOT NULL CHECK (gate_class IN (
        'evidence_lifecycle_assignment', 'operational'
    )),
    ordinary_override_allowed BOOLEAN NOT NULL,
    operator_direct_allowed BOOLEAN NOT NULL,
    description            TEXT NOT NULL,
    introduced_by          TEXT NOT NULL DEFAULT '#1963',
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT live_strategy_gate_taxonomy_authorizable_class_chk CHECK (
        operator_direct_allowed = (gate_class = 'evidence_lifecycle_assignment')
    )
);

-- Current #1943 gate codes.  The first group is the complete direct-waivable
-- evidence/lifecycle/assignment surface.  Assignment role/account/enabled
-- checks are operational deployment prerequisites and remain non-waivable.
INSERT INTO live_strategy_gate_taxonomy
    (gate_code, gate_class, ordinary_override_allowed, operator_direct_allowed, description)
VALUES
    ('winner_edge_unknown', 'evidence_lifecycle_assignment', FALSE, TRUE, 'winner edge evidence is missing'),
    ('edge_rejected', 'evidence_lifecycle_assignment', TRUE, TRUE, 'winner edge validation rejected'),
    ('edge_rejection_terminal', 'evidence_lifecycle_assignment', FALSE, TRUE, 'winner edge rejection is terminal'),
    ('edge_status_unknown', 'evidence_lifecycle_assignment', FALSE, TRUE, 'winner edge status is not recognized'),
    ('winner_assignment_ineligible', 'evidence_lifecycle_assignment', FALSE, TRUE, 'winner assignment eligibility is false or unknown'),
    ('execution_verification_pending', 'evidence_lifecycle_assignment', TRUE, TRUE, 'execution verification is pending'),
    ('execution_verification_failed', 'evidence_lifecycle_assignment', FALSE, TRUE, 'execution verification failed'),
    ('execution_quarantined', 'evidence_lifecycle_assignment', FALSE, TRUE, 'execution evidence is quarantined'),
    ('execution_status_unknown', 'evidence_lifecycle_assignment', FALSE, TRUE, 'execution status is not recognized'),
    ('role_not_live', 'operational', FALSE, FALSE, 'assignment is not a live role'),
    ('assignment_disabled', 'operational', FALSE, FALSE, 'assignment is disabled'),
    ('account_inactive_or_missing', 'operational', FALSE, FALSE, 'sim master is inactive or missing'),
    ('assignment_missing', 'operational', FALSE, FALSE, 'assignment row is missing'),
    -- Operational vocabulary shared by runtime/API producers.  These are
    -- intentionally present in the taxonomy so a direct grant cannot turn an
    -- unknown operational condition into a waivable one.
    ('active_master_invalid', 'operational', FALSE, FALSE, 'active master is invalid'),
    ('master_inactive', 'operational', FALSE, FALSE, 'master account is inactive'),
    ('copier_topology_invalid', 'operational', FALSE, FALSE, 'copier topology is invalid'),
    ('route_mismatch', 'operational', FALSE, FALSE, 'master/follower route does not match'),
    ('stop_floor_breached', 'operational', FALSE, FALSE, 'stop-loss floor is breached'),
    ('risk_limit_unarmed', 'operational', FALSE, FALSE, 'risk-limit arming is incomplete'),
    ('execution_slot_collision', 'operational', FALSE, FALSE, 'execution slot is already occupied'),
    ('live_risk_blocked', 'operational', FALSE, FALSE, 'live risk control blocks entry'),
    ('broker_not_ready', 'operational', FALSE, FALSE, 'broker is not ready'),
    ('feed_unavailable', 'operational', FALSE, FALSE, 'market-data feed is unavailable'),
    ('session_closed', 'operational', FALSE, FALSE, 'trading session is closed'),
    ('firm_news_blocked', 'operational', FALSE, FALSE, 'firm news gate blocks entry'),
    ('pending_order_conflict', 'operational', FALSE, FALSE, 'pending order protection blocks entry'),
    ('position_conflict', 'operational', FALSE, FALSE, 'position protection blocks entry'),
    ('copy_leg_halted', 'operational', FALSE, FALSE, 'copy leg is halted'),
    ('copy_episode_halted', 'operational', FALSE, FALSE, 'copy episode is halted'),
    ('broker_pre_dispatch_blocked', 'operational', FALSE, FALSE, 'broker pre-dispatch gate blocks entry'),
    ('account_blown', 'operational', FALSE, FALSE, 'account lifecycle is blown'),
    ('account_closed', 'operational', FALSE, FALSE, 'account lifecycle is closed'),
    ('reconciliation_blocked', 'operational', FALSE, FALSE, 'reconciliation gate blocks entry')
ON CONFLICT (gate_code) DO UPDATE
    SET gate_class = EXCLUDED.gate_class,
        ordinary_override_allowed = EXCLUDED.ordinary_override_allowed,
        operator_direct_allowed = EXCLUDED.operator_direct_allowed,
        description = EXCLUDED.description,
        introduced_by = EXCLUDED.introduced_by;

COMMENT ON TABLE live_strategy_gate_taxonomy IS
    '#1963 SQL-owned gate taxonomy. Missing codes are unclassified and fail closed.';

CREATE INDEX IF NOT EXISTS idx_live_strategy_gate_taxonomy_class
    ON live_strategy_gate_taxonomy (gate_class, operator_direct_allowed, gate_code);

CREATE OR REPLACE FUNCTION live_strategy_gate_class(p_gate_code TEXT)
RETURNS TEXT
LANGUAGE SQL STABLE AS $$
    SELECT gate_class
      FROM live_strategy_gate_taxonomy
     WHERE gate_code = p_gate_code
$$;

CREATE OR REPLACE FUNCTION live_strategy_authorization_gate_codes_valid(
    p_authorization_tier TEXT,
    p_allowed_gate_codes TEXT[]
) RETURNS BOOLEAN
LANGUAGE plpgsql STABLE AS $$
DECLARE invalid_count BIGINT;
BEGIN
    IF p_authorization_tier NOT IN ('ordinary_override', 'operator_direct')
       OR p_allowed_gate_codes IS NULL THEN
        RETURN FALSE;
    END IF;
    -- Only operator_direct may persist an empty warning set.
    IF COALESCE(cardinality(p_allowed_gate_codes), 0) = 0 THEN
        RETURN p_authorization_tier = 'operator_direct';
    END IF;
    SELECT count(*) INTO invalid_count
      FROM unnest(p_allowed_gate_codes) AS requested(gate_code)
      LEFT JOIN live_strategy_gate_taxonomy taxonomy
        ON taxonomy.gate_code = requested.gate_code
     WHERE taxonomy.gate_code IS NULL
        OR (p_authorization_tier = 'ordinary_override'
            AND taxonomy.ordinary_override_allowed IS DISTINCT FROM TRUE)
        OR (p_authorization_tier = 'operator_direct'
            AND taxonomy.operator_direct_allowed IS DISTINCT FROM TRUE);
    RETURN invalid_count = 0;
END;
$$;

CREATE OR REPLACE FUNCTION live_strategy_authorization_allows_gates(
    p_authorization_tier TEXT,
    p_gate_codes TEXT[],
    p_allowed_gate_codes TEXT[]
) RETURNS BOOLEAN
LANGUAGE plpgsql STABLE AS $$
DECLARE
    unknown_or_operational BIGINT;
BEGIN
    IF p_authorization_tier NOT IN ('ordinary_override', 'operator_direct') THEN
        RETURN FALSE;
    END IF;

    -- A direct authorization is durable even when there are no current
    -- evidence warnings.  This lets the CLI persist the exact assignment and
    -- receive a runtime ACK before a later evidence refresh adds warnings.
    IF p_authorization_tier = 'operator_direct'
       AND COALESCE(cardinality(p_gate_codes), 0) = 0 THEN
        RETURN live_strategy_authorization_gate_codes_valid(
            p_authorization_tier, p_allowed_gate_codes
        );
    END IF;
    -- Ordinary grants and direct grants covering a non-empty current gate set
    -- must have a non-empty allowed set.
    IF COALESCE(cardinality(p_gate_codes), 0) = 0
       OR COALESCE(cardinality(p_allowed_gate_codes), 0) = 0 THEN
        RETURN FALSE;
    END IF;

    SELECT count(*)
      INTO unknown_or_operational
      FROM unnest(p_gate_codes) AS requested(gate_code)
      LEFT JOIN live_strategy_gate_taxonomy taxonomy
        ON taxonomy.gate_code = requested.gate_code
     WHERE taxonomy.gate_code IS NULL
        OR taxonomy.gate_class <> 'evidence_lifecycle_assignment'
        OR taxonomy.operator_direct_allowed IS DISTINCT FROM TRUE;
    IF unknown_or_operational <> 0 THEN RETURN FALSE; END IF;

    -- ordinary_override is deliberately pinned to the historical #1943
    -- two-gate contract, including its old grant behavior.
    IF p_authorization_tier = 'ordinary_override' THEN
        IF NOT (p_gate_codes <@ p_allowed_gate_codes) THEN RETURN FALSE; END IF;
        SELECT count(*) INTO unknown_or_operational
          FROM unnest(p_gate_codes) AS requested(gate_code)
          LEFT JOIN live_strategy_gate_taxonomy taxonomy
            ON taxonomy.gate_code = requested.gate_code
         WHERE taxonomy.gate_code IS NULL
            OR taxonomy.ordinary_override_allowed IS DISTINCT FROM TRUE;
        RETURN unknown_or_operational = 0;
    END IF;
    RETURN p_gate_codes <@ p_allowed_gate_codes;
END;
$$;

-- Add the tier without rewriting or weakening existing rows.  Existing rows
-- are ordinary grants by definition and keep their old two-gate contract.
ALTER TABLE live_strategy_execution_authorizations
    ADD COLUMN IF NOT EXISTS authorization_tier TEXT;
UPDATE live_strategy_execution_authorizations
   SET authorization_tier = 'ordinary_override'
 WHERE authorization_tier IS NULL;
ALTER TABLE live_strategy_execution_authorizations
    ALTER COLUMN authorization_tier SET DEFAULT 'ordinary_override',
    ALTER COLUMN authorization_tier SET NOT NULL;

ALTER TABLE live_strategy_execution_authorizations
    DROP CONSTRAINT IF EXISTS live_strategy_exec_auth_gate_codes_chk;
ALTER TABLE live_strategy_execution_authorizations
    DROP CONSTRAINT IF EXISTS live_strategy_exec_auth_authorization_tier_chk;
ALTER TABLE live_strategy_execution_authorizations
    ADD CONSTRAINT live_strategy_exec_auth_authorization_tier_chk CHECK (
        authorization_tier IN ('ordinary_override', 'operator_direct')
    );
ALTER TABLE live_strategy_execution_authorizations
    DROP CONSTRAINT IF EXISTS live_strategy_exec_auth_gate_codes_nonempty_chk;
ALTER TABLE live_strategy_execution_authorizations
    ADD CONSTRAINT live_strategy_exec_auth_gate_codes_nonempty_chk CHECK (
        cardinality(allowed_gate_codes) > 0 OR authorization_tier = 'operator_direct'
    );

-- Validate against the taxonomy at write time.  This is intentionally a
-- trigger, not a cross-table CHECK constraint, so a future reviewed taxonomy
-- migration is the only way to classify a newly introduced gate.
CREATE OR REPLACE FUNCTION live_strategy_execution_authorization_gate_validation()
RETURNS TRIGGER
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT live_strategy_authorization_gate_codes_valid(
        NEW.authorization_tier, NEW.allowed_gate_codes
    ) THEN
        RAISE EXCEPTION '#1963 authorization refused: tier %, gate codes are unknown, operational, or not direct-authorizable',
            NEW.authorization_tier;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS live_strategy_execution_authorization_gate_validation
    ON live_strategy_execution_authorizations;
CREATE TRIGGER live_strategy_execution_authorization_gate_validation
    BEFORE INSERT OR UPDATE OF authorization_tier, allowed_gate_codes
    ON live_strategy_execution_authorizations
    FOR EACH ROW
    EXECUTE FUNCTION live_strategy_execution_authorization_gate_validation();

-- Re-assert the #1943 snapshot/identity guard and add tier-specific gate
-- validation while retaining all existing fingerprint and evidence checks.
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
      LEFT JOIN winners w ON w.id = ls.winner_id
     WHERE ls.id = NEW.live_strategy_id;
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
    IF NOT live_strategy_authorization_gate_codes_valid(
        NEW.authorization_tier, NEW.allowed_gate_codes
    ) THEN
        RAISE EXCEPTION '#1963 authorization refused: tier %, gate codes are unknown, operational, or not direct-authorizable',
            NEW.authorization_tier;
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
       OR OLD.authorization_tier IS DISTINCT FROM NEW.authorization_tier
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

-- #1943's trigger order is retained; the new validation trigger executes
-- before the existing snapshot trigger alphabetically only by name, not by
-- policy. Both must pass before a grant is written.
DROP TRIGGER IF EXISTS live_strategy_execution_authorization_expire
    ON live_strategy_execution_authorizations;
CREATE TRIGGER live_strategy_execution_authorization_expire
    BEFORE INSERT ON live_strategy_execution_authorizations
    FOR EACH ROW EXECUTE FUNCTION live_strategy_execution_authorization_before_insert();

-- Include the tier in the existing immutable authorization history payload so
-- direct and ordinary grants remain distinguishable without changing the
-- event vocabulary or mutability guarantees.
CREATE OR REPLACE FUNCTION live_strategy_execution_authorization_event_fn()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE event_name TEXT; event_actor TEXT; event_reason TEXT;
BEGIN
    IF TG_OP = 'INSERT' THEN
        event_name := 'grant'; event_actor := NEW.actor; event_reason := NEW.reason;
        INSERT INTO live_strategy_execution_authorization_events
            (authorization_id, live_strategy_id, event_type, actor, reason, payload)
        VALUES (NEW.id, NEW.live_strategy_id, event_name, event_actor, event_reason,
                jsonb_build_object('authorization_revision', NEW.authorization_revision,
                                   'authorization_tier', NEW.authorization_tier,
                                   'allowed_gate_codes', NEW.allowed_gate_codes,
                                   'configuration_fingerprint', NEW.configuration_fingerprint));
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
            jsonb_build_object('revoked_at', NEW.revoked_at,
                               'authorization_tier', NEW.authorization_tier,
                               'configuration_fingerprint', NEW.configuration_fingerprint));
    RETURN NEW;
END;
$$;

-- The direct activation event is append-only and uses the existing JSONB
-- payload so CLI/API callers can record request, resolved route, fingerprint,
-- evidence warnings, operational preflight, copier result, and runtime ACK.
-- Existing actions and their history are unchanged.
ALTER TABLE live_strategy_operator_events
    DROP CONSTRAINT IF EXISTS live_strategy_operator_events_action_check;
ALTER TABLE live_strategy_operator_events
    ADD CONSTRAINT live_strategy_operator_events_action_check CHECK (action IN (
        'create_disabled','activate_normal','activate_override','activate_direct',
        'activate_direct_acknowledged','activate_direct_timeout','activate_direct_blocked',
        'disable','revoke','preview'
    ));
COMMENT ON COLUMN live_strategy_operator_events.payload IS
    '#1963 direct activation payload: tier, request/resolution, config fingerprint, evidence warnings, operational preflight, copier result, and runtime acknowledgement.';

-- Replace only the #1943 eligibility predicate.  Normal and legacy paths are
-- byte-for-byte policy-compatible; an active authorization now delegates gate
-- classification to the SQL taxonomy.  Operational and unclassified gates
-- therefore fail closed for both tiers.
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

    legacy_ok := r.effective_role = 'live'
             AND r.effective_is_enabled = TRUE
             AND EXISTS (SELECT 1 FROM sim_accounts sa WHERE sa.id=r.effective_sim_account_id AND sa.is_active=TRUE)
             AND r.effective_execution_status IN ('execution_verified','grandfathered');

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
               AND live_strategy_authorization_allows_gates(
                   auth.authorization_tier, gates, auth.allowed_gate_codes
               ) THEN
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
        'authorization_tier', CASE WHEN override_ok THEN auth.authorization_tier ELSE NULL END,
        'authorization_id', CASE WHEN override_ok THEN auth.id ELSE NULL END,
        'authorization_revision', CASE WHEN override_ok THEN auth.authorization_revision ELSE NULL END,
        'authorization_fingerprint', CASE WHEN override_ok THEN auth.configuration_fingerprint ELSE NULL END,
        'configuration_fingerprint', fingerprint
    );
END;
$$;

-- #1943's promotion guard deliberately admitted ordinary overrides only for
-- pending/verifying execution evidence. operator_direct is broader by design:
-- once the exact final configuration has a valid direct grant, every
-- evidence/lifecycle/assignment gate is authorization rather than a promotion
-- prerequisite. Independent runtime, risk, broker, feed, session, position,
-- and Copier checks remain outside this guard and are unchanged.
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

    -- Failure/quarantine transitions reduce entry eligibility and must remain
    -- writable. The authorization predicate observes the new evidence on the
    -- next entry/reload check; it never changes the evidence itself.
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
        ELSIF v_override_ok THEN
            NULL;
        ELSE
            RAISE EXCEPTION 'FT-pipeline invariant: live+enabled id=% requires execution_verified/edge_validated or exact active override (execution_status=%)',NEW.id,NEW.execution_status;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Service role can read the taxonomy and use the shared gate helpers; writes
-- remain migration-owner controlled. Existing #1943 table/sequence grants are
-- preserved and direct audit inserts use the already-granted operator table.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
        GRANT SELECT ON live_strategy_gate_taxonomy TO ralph;
        GRANT EXECUTE ON FUNCTION live_strategy_gate_class(TEXT) TO ralph;
        GRANT EXECUTE ON FUNCTION live_strategy_authorization_allows_gates(TEXT,TEXT[],TEXT[]) TO ralph;
        GRANT EXECUTE ON FUNCTION live_strategy_authorization_gate_codes_valid(TEXT,TEXT[]) TO ralph;
    END IF;
END $$;

DO $$
DECLARE
    unclassified BIGINT;
    evidence_count BIGINT;
    operational_count BIGINT;
    ordinary_count BIGINT;
    invalid_existing BIGINT;
    guard_ok BOOLEAN;
BEGIN
    SELECT count(*) FILTER (WHERE gate_class IS NULL),
           count(*) FILTER (WHERE gate_class='evidence_lifecycle_assignment' AND operator_direct_allowed),
           count(*) FILTER (WHERE gate_class='operational' AND NOT operator_direct_allowed),
           count(*) FILTER (WHERE ordinary_override_allowed)
      INTO unclassified, evidence_count, operational_count, ordinary_count
      FROM live_strategy_gate_taxonomy;
    IF unclassified <> 0 OR evidence_count < 9 OR operational_count < 4 OR ordinary_count <> 2 THEN
        RAISE EXCEPTION '#1963 taxonomy self-check failed: unclassified %, evidence %, operational %, ordinary %',
            unclassified, evidence_count, operational_count, ordinary_count;
    END IF;
    SELECT count(*) INTO invalid_existing
      FROM live_strategy_execution_authorizations a
     WHERE NOT live_strategy_authorization_gate_codes_valid(
            a.authorization_tier, a.allowed_gate_codes
        );
    IF invalid_existing <> 0 THEN
        RAISE EXCEPTION '#1963 existing authorization compatibility self-check failed: % row(s)', invalid_existing;
    END IF;
    IF to_regprocedure('live_strategy_authorization_allows_gates(text,text[],text[])') IS NULL
       OR to_regprocedure('live_strategy_gate_class(text)') IS NULL
       OR to_regprocedure('live_strategy_authorization_gate_codes_valid(text,text[])') IS NULL
       OR to_regprocedure('live_strategy_entry_eligibility(integer)') IS NULL
       OR to_regprocedure('live_strategy_activation_eligibility(integer)') IS NULL THEN
        RAISE EXCEPTION '#1963 migration self-check failed: shared SQL contracts are missing';
    END IF;
    SELECT EXISTS (
        SELECT 1 FROM pg_trigger t
        WHERE t.tgrelid='live_strategies'::regclass
          AND t.tgname='trg_live_strategies_verification_guard'
          AND t.tgenabled IN ('O','A')
    ) INTO guard_ok;
    IF NOT guard_ok THEN
        RAISE EXCEPTION '#1963 migration self-check failed: existing operational verification guard is not attached';
    END IF;
END $$;

COMMIT;
