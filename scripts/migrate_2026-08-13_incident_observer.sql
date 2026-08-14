-- #1584: monitoring-only incident observer lifecycle.
--
-- OWNER-ONLY MIGRATION: run as the administrative PostgreSQL owner role
-- ``postgres``, never as the runtime ``ralph`` role. From the checked-out
-- repository, invoke:
--   sudo -n -u postgres psql -h 127.0.0.1 -d ralph -v ON_ERROR_STOP=1 -f scripts/migrate_2026-08-13_incident_observer.sql
-- The preflight below fails before any CREATE TABLE unless current_user is
-- postgres, and rejects a role graph that would let ralph use that owner role.
-- This migration is additive. It does not modify alert_fires data or columns,
-- alert_dedup, notification dispatch, or any executor/risk/order table.
-- All activation-mode checks permit monitoring_only only; this schema records
-- proposed routing and evidence, never grants authority to execute it.
-- #1315 remains open: this additive projection is not a complete direct
-- money-path coverage claim.

BEGIN;

-- All lifecycle objects belong in public regardless of role-specific schemas or
-- caller search_path. Keeping pg_catalog second preserves built-in resolution
-- without allowing an existing postgres schema to capture unqualified DDL.
SET LOCAL search_path = public, pg_catalog;

DO $$
BEGIN
  IF current_schema() <> 'public' THEN
    RAISE EXCEPTION
      'incident observer migration requires public as current schema, got %',
      current_schema();
  END IF;
END
$$;

-- Do not let the runtime role create or own lifecycle objects. Restricting the
-- migration to postgres also makes the expected owner deterministic.
DO $$
BEGIN
  IF current_user <> 'postgres' THEN
    RAISE EXCEPTION
      'incident observer migration must run as owner role postgres, not current_user %',
      current_user;
  END IF;

  IF pg_has_role('ralph', 'postgres', 'MEMBER')
     OR pg_has_role('ralph', 'postgres', 'USAGE') THEN
    RAISE EXCEPTION
      'incident observer migration refuses postgres ownership because ralph can use postgres';
  END IF;
END
$$;

-- Fail closed before creating lifecycle objects or changing source-ledger
-- ownership.  The source ID allocator must be the exact serial sequence named
-- below, with both a default-expression dependency and its OWNED BY dependency
-- pointing at public.alert_fires.id.  Catalog OIDs avoid search_path and
-- deparsed-default ambiguity.
DO $$
DECLARE
  alert_fires_oid oid;
  id_attnum smallint;
  expected_sequence_oid oid;
BEGIN
  SELECT c.oid
    INTO alert_fires_oid
  FROM pg_class AS c
  JOIN pg_namespace AS n ON n.oid = c.relnamespace
  WHERE n.nspname = 'public'
    AND c.relname = 'alert_fires'
    AND c.relkind = 'r';

  IF alert_fires_oid IS NULL THEN
    RAISE EXCEPTION 'alert_fires table is required for incident observer migration';
  END IF;

  SELECT a.attnum
    INTO id_attnum
  FROM pg_attribute AS a
  WHERE a.attrelid = alert_fires_oid
    AND a.attname = 'id'
    AND a.attnum > 0
    AND NOT a.attisdropped;

  IF id_attnum IS NULL THEN
    RAISE EXCEPTION 'alert_fires.id column is required for incident observer migration';
  END IF;

  SELECT c.oid
    INTO expected_sequence_oid
  FROM pg_class AS c
  JOIN pg_namespace AS n ON n.oid = c.relnamespace
  WHERE n.nspname = 'public'
    AND c.relname = 'alert_fires_id_seq'
    AND c.relkind = 'S';

  IF expected_sequence_oid IS NULL THEN
    RAISE EXCEPTION 'alert_fires_id_seq sequence is required for incident observer migration';
  END IF;

  -- The pg_attrdef dependency proves that the column default uses exactly the
  -- expected sequence rather than a decorative similarly named sequence. Keep
  -- this separate from the OWNED BY dependency below so each invariant fails
  -- closed independently.
  IF NOT EXISTS (
       SELECT 1
       FROM pg_attrdef AS ad
       JOIN pg_depend AS d
         ON d.classid = 'pg_attrdef'::regclass
        AND d.objid = ad.oid
        AND d.objsubid = 0
        AND d.refclassid = 'pg_class'::regclass
        AND d.refobjid = expected_sequence_oid
        AND d.deptype = 'n'
       WHERE ad.adrelid = alert_fires_oid
         AND ad.adnum = id_attnum
     )
     OR (
       SELECT count(*)
       FROM pg_attrdef AS ad
       JOIN pg_depend AS d
         ON d.classid = 'pg_attrdef'::regclass
        AND d.objid = ad.oid
        AND d.objsubid = 0
        AND d.refclassid = 'pg_class'::regclass
        AND d.deptype = 'n'
       JOIN pg_class AS c
         ON c.oid = d.refobjid
        AND c.relkind = 'S'
       WHERE ad.adrelid = alert_fires_oid
         AND ad.adnum = id_attnum
     ) <> 1 THEN
    RAISE EXCEPTION
      'alert_fires.id default must resolve to public.alert_fires_id_seq';
  END IF;

  IF NOT EXISTS (
    SELECT 1
    FROM pg_depend AS d
    WHERE d.classid = 'pg_class'::regclass
      AND d.objid = expected_sequence_oid
      AND d.objsubid = 0
      AND d.refclassid = 'pg_class'::regclass
      AND d.refobjid = alert_fires_oid
      AND d.refobjsubid = id_attnum
      AND d.deptype = 'a'
  ) THEN
    RAISE EXCEPTION
      'alert_fires_id_seq must be OWNED BY public.alert_fires.id';
  END IF;
END
$$;

CREATE TABLE IF NOT EXISTS incidents (
  incident_id uuid PRIMARY KEY,
  fingerprint text NOT NULL UNIQUE,
  alert_type text NOT NULL,
  classification text NOT NULL,
  lifecycle_state text NOT NULL DEFAULT 'open',
  activation_mode text NOT NULL DEFAULT 'monitoring_only',
  hypothetical_route text NOT NULL,
  sla_due_at timestamptz NOT NULL,
  first_observed_at timestamptz NOT NULL,
  last_observed_at timestamptz NOT NULL,
  observation_count integer NOT NULL DEFAULT 0 CHECK (observation_count >= 0),
  escalation_level text NOT NULL DEFAULT 'none',
  github_issue_url text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT incidents_classification_check CHECK
    (classification IN ('actionable', 'informational', 'self_healed', 'unknown')),
  CONSTRAINT incidents_lifecycle_state_check CHECK
    (lifecycle_state IN ('open', 'observing', 'resolved', 'closed')),
  CONSTRAINT incidents_activation_mode_check CHECK
    (activation_mode = 'monitoring_only'),
  CONSTRAINT incidents_hypothetical_route_check CHECK
    (hypothetical_route IN ('observe_only', 'investigate_data', 'investigate_liveness', 'review_operator')),
  CONSTRAINT incidents_escalation_level_check CHECK
    (escalation_level IN ('none', 'operator', 'github')),
  CONSTRAINT incidents_github_link_check CHECK
    (github_issue_url IS NULL OR github_issue_url ~ '^https://github\.com/[^/]+/[^/]+/issues/[0-9]+$')
);

CREATE INDEX IF NOT EXISTS incidents_open_sla_idx
  ON incidents (sla_due_at, classification)
  WHERE lifecycle_state IN ('open', 'observing');

CREATE TABLE IF NOT EXISTS alert_observations (
  observation_id uuid PRIMARY KEY,
  incident_id uuid NOT NULL REFERENCES incidents(incident_id),
  alert_fire_id bigint NOT NULL UNIQUE REFERENCES alert_fires(id),
  alert_event_id uuid NOT NULL UNIQUE,
  observed_at timestamptz NOT NULL,
  envelope jsonb NOT NULL,
  ingestion_mode text NOT NULL DEFAULT 'monitoring_only',
  activation_mode text NOT NULL DEFAULT 'monitoring_only',
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT alert_observations_ingestion_mode_check CHECK
    (ingestion_mode = 'monitoring_only'),
  CONSTRAINT alert_observations_activation_mode_check CHECK
    (activation_mode = 'monitoring_only')
);

CREATE INDEX IF NOT EXISTS alert_observations_incident_time_idx
  ON alert_observations (incident_id, observed_at DESC);

-- Singleton replay cursor. A runner locks this row for its complete batch,
-- projects every scanned row, then advances it in that SAME transaction.
-- Thus legacy/invalid rows cannot stall replay, while a failed batch cannot
-- skip any row; concurrent runners serialize and cannot regress the cursor.
CREATE TABLE IF NOT EXISTS incident_intake_checkpoints (
  checkpoint_name text PRIMARY KEY,
  last_alert_fire_id bigint,
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT incident_intake_checkpoints_name_check
    CHECK (checkpoint_name = 'monitoring_only_alert_fires_v1')
);

CREATE TABLE IF NOT EXISTS incident_ownership_leases (
  lease_id uuid PRIMARY KEY,
  incident_id uuid NOT NULL REFERENCES incidents(incident_id),
  owner_id text NOT NULL,
  lease_state text NOT NULL DEFAULT 'active',
  acquired_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,
  released_at timestamptz,
  activation_mode text NOT NULL DEFAULT 'monitoring_only',
  CONSTRAINT incident_ownership_leases_state_check CHECK
    (lease_state IN ('active', 'released', 'expired')),
  CONSTRAINT incident_ownership_leases_mode_check CHECK
    (activation_mode = 'monitoring_only'),
  CONSTRAINT incident_ownership_leases_time_check CHECK
    (expires_at > acquired_at),
  CONSTRAINT incident_ownership_leases_release_check CHECK
    ((lease_state = 'active' AND released_at IS NULL) OR
     (lease_state IN ('released', 'expired') AND released_at IS NOT NULL))
);

-- Expiration is made explicit by the lease claimant before acquiring a new
-- lease; no trigger silently changes lease state. This index is the exclusive
-- active-lease invariant even under concurrent claimers.
CREATE UNIQUE INDEX IF NOT EXISTS incident_one_active_lease_idx
  ON incident_ownership_leases (incident_id)
  WHERE lease_state = 'active';

CREATE TABLE IF NOT EXISTS remediation_attempts (
  attempt_id uuid PRIMARY KEY,
  incident_id uuid NOT NULL REFERENCES incidents(incident_id),
  observation_id uuid NOT NULL REFERENCES alert_observations(observation_id),
  route text NOT NULL,
  attempt_state text NOT NULL DEFAULT 'proposed',
  activation_mode text NOT NULL DEFAULT 'monitoring_only',
  proposed_at timestamptz NOT NULL DEFAULT now(),
  details jsonb NOT NULL DEFAULT '{}'::jsonb,
  CONSTRAINT remediation_attempts_observation_unique UNIQUE (incident_id, observation_id),
  CONSTRAINT remediation_attempts_route_check CHECK
    (route IN ('observe_only', 'investigate_data', 'investigate_liveness', 'review_operator')),
  CONSTRAINT remediation_attempts_state_check CHECK
    (attempt_state IN ('proposed', 'suppressed', 'verified')),
  CONSTRAINT remediation_attempts_mode_check CHECK
    (activation_mode = 'monitoring_only')
);

CREATE TABLE IF NOT EXISTS consequential_actions (
  action_id uuid PRIMARY KEY,
  incident_id uuid NOT NULL REFERENCES incidents(incident_id),
  idempotency_key text NOT NULL,
  action_kind text NOT NULL,
  action_state text NOT NULL DEFAULT 'recorded',
  activation_mode text NOT NULL DEFAULT 'monitoring_only',
  requested_at timestamptz NOT NULL DEFAULT now(),
  details jsonb NOT NULL DEFAULT '{}'::jsonb,
  CONSTRAINT consequential_actions_incident_key_unique UNIQUE (incident_id, idempotency_key),
  CONSTRAINT consequential_actions_kind_check CHECK
    (action_kind IN ('route_record')),
  CONSTRAINT consequential_actions_state_check CHECK
    (action_state IN ('recorded', 'cancelled')),
  CONSTRAINT consequential_actions_mode_check CHECK
    (activation_mode = 'monitoring_only')
);

CREATE TABLE IF NOT EXISTS incident_verification_evidence (
  evidence_id uuid PRIMARY KEY,
  incident_id uuid NOT NULL REFERENCES incidents(incident_id),
  alert_event_id uuid NOT NULL,
  evidence_kind text NOT NULL,
  verification_state text NOT NULL,
  activation_mode text NOT NULL DEFAULT 'monitoring_only',
  evidence jsonb NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT incident_verification_evidence_unique
    UNIQUE (incident_id, alert_event_id, evidence_kind),
  CONSTRAINT incident_verification_evidence_kind_check CHECK
    (evidence_kind IN ('envelope_validation', 'replay_recovery')),
  CONSTRAINT incident_verification_evidence_state_check CHECK
    (verification_state IN ('recorded', 'verified', 'rejected')),
  CONSTRAINT incident_verification_evidence_mode_check CHECK
    (activation_mode = 'monitoring_only')
);

CREATE TABLE IF NOT EXISTS incident_escalations (
  escalation_id uuid PRIMARY KEY,
  incident_id uuid NOT NULL REFERENCES incidents(incident_id),
  escalation_level text NOT NULL,
  escalation_state text NOT NULL DEFAULT 'proposed',
  github_issue_url text,
  activation_mode text NOT NULL DEFAULT 'monitoring_only',
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT incident_escalations_level_check CHECK
    (escalation_level IN ('operator', 'github')),
  CONSTRAINT incident_escalations_state_check CHECK
    (escalation_state IN ('proposed', 'linked', 'dismissed')),
  CONSTRAINT incident_escalations_mode_check CHECK
    (activation_mode = 'monitoring_only'),
  CONSTRAINT incident_escalations_github_link_check CHECK
    (github_issue_url IS NULL OR github_issue_url ~ '^https://github\.com/[^/]+/[^/]+/issues/[0-9]+$'),
  CONSTRAINT incident_escalations_linked_requires_url_check CHECK
    (escalation_state <> 'linked' OR github_issue_url IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS incident_escalations_incident_idx
  ON incident_escalations (incident_id, created_at DESC);

-- Counts make historical pre-envelope rows and malformed rows auditable without
-- inventing scope or routing from their human-readable message text.
CREATE TABLE IF NOT EXISTS incident_intake_runs (
  intake_run_id uuid PRIMARY KEY,
  started_at timestamptz NOT NULL,
  completed_at timestamptz NOT NULL,
  scanned_count integer NOT NULL CHECK (scanned_count >= 0),
  accepted_count integer NOT NULL CHECK (accepted_count >= 0),
  legacy_unprocessable_count integer NOT NULL CHECK (legacy_unprocessable_count >= 0),
  invalid_envelope_count integer NOT NULL CHECK (invalid_envelope_count >= 0),
  activation_mode text NOT NULL DEFAULT 'monitoring_only',
  CONSTRAINT incident_intake_runs_mode_check CHECK (activation_mode = 'monitoring_only')
);

-- alert_fires is a shared runtime ledger, not a runtime-owned object. Transfer
-- both relations before revoking and granting ralph's exact append/read rights.
ALTER TABLE public.alert_fires OWNER TO postgres;
ALTER SEQUENCE public.alert_fires_id_seq OWNER TO postgres;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public'
      AND c.relname = 'alert_fires'
      AND c.relkind = 'r'
      AND c.relowner = 'postgres'::regrole
  ) THEN
    RAISE EXCEPTION 'alert_fires table must be owned by postgres after migration';
  END IF;

  IF NOT EXISTS (
    SELECT 1
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public'
      AND c.relname = 'alert_fires_id_seq'
      AND c.relkind = 'S'
      AND c.relowner = 'postgres'::regrole
  ) THEN
    RAISE EXCEPTION 'alert_fires_id_seq sequence must be owned by postgres after migration';
  END IF;
END
$$;

-- Runtime access is intentionally narrower than table ownership. The observer
-- only projects monitoring evidence: it may not delete, truncate, or alter any
-- source or lifecycle table. Lifecycle UUID primary keys require no sequence
-- grants; the existing alert_fires bigserial writer is granted separately.
REVOKE ALL PRIVILEGES ON TABLE
  alert_fires,
  incidents,
  alert_observations,
  incident_intake_checkpoints,
  incident_ownership_leases,
  remediation_attempts,
  consequential_actions,
  incident_verification_evidence,
  incident_escalations,
  incident_intake_runs
FROM PUBLIC;

-- notify.write_alert_fire() appends to this source ledger while the observer
-- reads it. Keep the runtime role append/read-only: bigint serial allocation
-- needs sequence USAGE, but never sequence SELECT or UPDATE.
REVOKE ALL PRIVILEGES ON TABLE alert_fires FROM ralph;
REVOKE ALL PRIVILEGES ON SEQUENCE alert_fires_id_seq FROM PUBLIC, ralph;
GRANT SELECT, INSERT ON TABLE alert_fires TO ralph;
GRANT USAGE ON SEQUENCE alert_fires_id_seq TO ralph;
GRANT SELECT, INSERT, UPDATE ON TABLE incidents TO ralph;
GRANT SELECT, INSERT ON TABLE alert_observations TO ralph;
GRANT SELECT, INSERT, UPDATE ON TABLE incident_intake_checkpoints TO ralph;
-- INSERT ... ON CONFLICT requires SELECT on the conflict-target columns.
GRANT SELECT, INSERT ON TABLE remediation_attempts TO ralph;
GRANT SELECT, INSERT ON TABLE consequential_actions TO ralph;
GRANT SELECT, INSERT ON TABLE incident_verification_evidence TO ralph;
GRANT INSERT ON TABLE incident_intake_runs TO ralph;

COMMENT ON TABLE incidents IS
  '#1584 monitoring-only lifecycle projection of validated alert_fires envelopes; #1315 means this is not complete money-path coverage.';
COMMENT ON TABLE alert_observations IS
  '#1584 idempotent alert_fires intake keyed by both durable fire row and v1 alert_event_id.';
COMMENT ON TABLE consequential_actions IS
  '#1584 proposed route records only: no row authorizes an external or operational action.';
COMMENT ON TABLE incident_intake_checkpoints IS
  '#1584 singleton alert_fires replay cursor: only advances with its successfully committed intake batch; #1315 remains incomplete coverage.';

-- Fail closed if an existing object has a different owner, or if ralph can use
-- the sole lifecycle owner. This also detects a prior accidental ralph-owned
-- application rather than accepting it through CREATE TABLE IF NOT EXISTS.
DO $$
DECLARE
  unexpected_owner_tables text[];
BEGIN
  SELECT array_agg(c.relname ORDER BY c.relname)
    INTO unexpected_owner_tables
  FROM pg_class AS c
  JOIN pg_namespace AS n ON n.oid = c.relnamespace
  WHERE n.nspname = 'public'
    AND c.relkind = 'r'
    AND c.relname = ANY (ARRAY[
      'incidents',
      'alert_observations',
      'incident_intake_checkpoints',
      'incident_ownership_leases',
      'remediation_attempts',
      'consequential_actions',
      'incident_verification_evidence',
      'incident_escalations',
      'incident_intake_runs'
    ])
    AND c.relowner <> 'postgres'::regrole;

  IF unexpected_owner_tables IS NOT NULL THEN
    RAISE EXCEPTION
      'incident observer lifecycle tables must be owned by postgres; unexpected owners on %',
      array_to_string(unexpected_owner_tables, ', ');
  END IF;

  IF pg_has_role('ralph', 'postgres', 'MEMBER')
     OR pg_has_role('ralph', 'postgres', 'USAGE') THEN
    RAISE EXCEPTION
      'incident observer lifecycle owner postgres must not be usable by ralph';
  END IF;
END
$$;

COMMIT;
