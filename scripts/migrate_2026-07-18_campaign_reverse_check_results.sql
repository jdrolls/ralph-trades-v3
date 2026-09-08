-- #1100 part A: independently scheduled campaign reverse-check receipts.
-- Additive/idempotent. The producer may INSERT receipts only; it has no grant
-- to mutate campaign, seat, account, or money-path state.
--
-- DEPLOYMENT PRECONDITION (fail closed): the independently operated producer
-- role must already exist and be named explicitly at apply time. Apply with:
--   psql -v campaign_reverse_check_producer_role='<existing-independent-role>' \
--     -v campaign_expected_database='<expected-db>' \
--     -v campaign_expected_port='<expected-port-or-unix-socket>' \
--     -v campaign_expected_cluster_id='<pg_control_system system identifier>' \
--     -v campaign_expected_owner='<trusted-non-ralph-owner>' \
--     -v ON_ERROR_STOP=1 -f scripts/migrate_2026-07-18_campaign_reverse_check_results.sql
-- The runtime/API role `ralph` is deliberately rejected as the producer. This
-- migration cannot safely guess an unverified production identity.
\if :{?campaign_reverse_check_producer_role}
\else
\echo 'campaign_reverse_check_producer_role is required and must name an existing independent producer role' >&2
SELECT 1/0 AS campaign_reverse_check_producer_role_required;
\endif
\if :{?campaign_expected_database}
\else
\echo 'campaign_expected_database is required' >&2
SELECT 1/0 AS campaign_expected_database_required;
\endif
\if :{?campaign_expected_port}
\else
\echo 'campaign_expected_port is required (use unix-socket for a local psql socket)' >&2
SELECT 1/0 AS campaign_expected_port_required;
\endif
\if :{?campaign_expected_cluster_id}
\else
\echo 'campaign_expected_cluster_id is required' >&2
SELECT 1/0 AS campaign_expected_cluster_id_required;
\endif
\if :{?campaign_expected_owner}
\else
\echo 'campaign_expected_owner is required' >&2
SELECT 1/0 AS campaign_expected_owner_required;
\endif
SELECT (current_database() = :'campaign_expected_database'
  AND coalesce(inet_server_port()::text,'unix-socket') = :'campaign_expected_port'
  AND (pg_catalog.pg_control_system()).system_identifier::text = :'campaign_expected_cluster_id')
  AS campaign_database_identity_matches \gset
\if :campaign_database_identity_matches
\else
\echo 'campaign migration database identity does not match the explicit expected database/port/cluster' >&2
SELECT 1/0 AS campaign_database_identity_mismatch;
\endif
SELECT (current_user = :'campaign_expected_owner'
  AND session_user = :'campaign_expected_owner'
  AND current_user <> 'ralph') AS campaign_owner_identity_matches \gset
\if :campaign_owner_identity_matches
\else
\echo 'campaign migration must execute as the explicit trusted non-ralph owner' >&2
SELECT 1/0 AS campaign_owner_identity_mismatch;
\endif

BEGIN;
SELECT set_config('campaign.reverse_check_producer_role', :'campaign_reverse_check_producer_role', true);
SELECT set_config('campaign.expected_owner', :'campaign_expected_owner', true);
DO $producer_precondition$
DECLARE
  v_producer_role text := current_setting('campaign.reverse_check_producer_role', true);
  v_producer_oid oid;
  v_ralph_oid oid;
  v_receipt_table oid := to_regclass('public.evidence_velocity_campaign_reverse_check_results');
  v_receipt_sequence oid := to_regclass('public.evidence_velocity_campaign_reverse_check_results_id_seq');
BEGIN
  -- Resolve here, not in DECLARE: re-runs must inspect the relation created by
  -- an earlier application of this same migration.
  v_receipt_table := to_regclass('public.evidence_velocity_campaign_reverse_check_results');
  v_receipt_sequence := to_regclass('public.evidence_velocity_campaign_reverse_check_results_id_seq');
  IF NULLIF(btrim(v_producer_role), '') IS NULL THEN
    RAISE EXCEPTION 'campaign_reverse_check_producer_role must be non-blank';
  END IF;
  SELECT oid INTO v_producer_oid FROM pg_catalog.pg_roles WHERE rolname = v_producer_role;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'campaign reverse-check producer role % does not exist; provision the independent producer before applying this migration', v_producer_role;
  END IF;
  SELECT oid INTO v_ralph_oid FROM pg_catalog.pg_roles WHERE rolname = 'ralph';
  IF v_producer_role = 'ralph' OR v_ralph_oid IS NULL THEN
    RAISE EXCEPTION 'campaign reverse-check producer requires a distinct existing runtime role ralph';
  END IF;
  IF EXISTS (
    SELECT 1 FROM pg_catalog.pg_roles
    WHERE oid = v_producer_oid
      AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
  ) THEN
    RAISE EXCEPTION 'campaign reverse-check producer % has unsafe role attributes', v_producer_role;
  END IF;
  -- Reject direct and transitive membership before grants: inherited privileges,
  -- SET ROLE, and future membership-flag changes must never let `ralph` become
  -- the independent producer.
  IF EXISTS (
    WITH RECURSIVE ralph_role_graph(role_oid) AS (
      SELECT m.roleid FROM pg_catalog.pg_auth_members AS m WHERE m.member = v_ralph_oid
      UNION
      SELECT m.roleid FROM pg_catalog.pg_auth_members AS m
      JOIN ralph_role_graph AS g ON m.member = g.role_oid
    )
    SELECT 1 FROM ralph_role_graph WHERE role_oid = v_producer_oid
  ) THEN
    RAISE EXCEPTION 'campaign reverse-check producer % is reachable by runtime role ralph through role membership', v_producer_role;
  END IF;
  -- This is a dedicated producer. Any incoming or outgoing membership can
  -- create inherited authority, SET ROLE paths, or an ownership proxy later.
  IF EXISTS (
    SELECT 1 FROM pg_catalog.pg_auth_members
    WHERE member = v_producer_oid OR roleid = v_producer_oid
  ) THEN
    RAISE EXCEPTION 'campaign reverse-check producer % must have no role memberships in either direction', v_producer_role;
  END IF;
  -- Existing target ownership or any capability beyond the intentionally narrow
  -- writer shape is a deployment failure, not something this migration guesses
  -- away. A producer may retain only its prior intentional INSERT/USAGE grants
  -- when this re-runnable migration is re-applied.
  IF v_receipt_table IS NOT NULL
     AND EXISTS (
       SELECT 1 FROM pg_catalog.pg_class AS c
       WHERE c.oid IN (v_receipt_table, v_receipt_sequence)
         AND pg_catalog.pg_has_role(v_producer_oid, c.relowner, 'member')
     ) THEN
    RAISE EXCEPTION 'campaign reverse-check producer % owns, or can assume ownership of, receipt storage', v_producer_role;
  END IF;
  IF v_receipt_table IS NOT NULL
     AND EXISTS (
       SELECT 1 FROM unnest(ARRAY['SELECT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) AS p(privilege_type)
       WHERE has_table_privilege(v_producer_oid, v_receipt_table, p.privilege_type)
     ) THEN
    RAISE EXCEPTION 'campaign reverse-check producer % has pre-existing receipt-table capability beyond INSERT', v_producer_role;
  END IF;
  IF v_receipt_table IS NOT NULL
     AND EXISTS (
       SELECT 1 FROM pg_catalog.pg_class AS c
       CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) AS a
       WHERE c.oid = v_receipt_table AND a.grantee = v_producer_oid AND a.is_grantable
     ) THEN
    RAISE EXCEPTION 'campaign reverse-check producer % has grant-option authority over receipt storage', v_producer_role;
  END IF;
  IF v_receipt_sequence IS NOT NULL
     AND EXISTS (
       SELECT 1 FROM unnest(ARRAY['SELECT','UPDATE']) AS p(privilege_type)
       WHERE has_sequence_privilege(v_producer_oid, v_receipt_sequence, p.privilege_type)
     ) THEN
    RAISE EXCEPTION 'campaign reverse-check producer % has pre-existing receipt-sequence capability beyond USAGE', v_producer_role;
  END IF;
  IF v_receipt_sequence IS NOT NULL
     AND EXISTS (
       SELECT 1 FROM pg_catalog.pg_class AS c
       CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) AS a
       WHERE c.oid = v_receipt_sequence AND a.grantee = v_producer_oid AND a.is_grantable
     ) THEN
    RAISE EXCEPTION 'campaign reverse-check producer % has grant-option authority over receipt sequence storage', v_producer_role;
  END IF;
END
$producer_precondition$;

CREATE TABLE IF NOT EXISTS evidence_velocity_campaign_reverse_check_results (
  id bigserial PRIMARY KEY,
  receipt_hash text NOT NULL UNIQUE,
  run_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  status text NOT NULL CHECK (status IN ('healthy','degraded')),
  plan_id bigint REFERENCES evidence_velocity_plans(id),
  checks jsonb NOT NULL CHECK (jsonb_typeof(checks)='array'),
  payload jsonb NOT NULL CHECK (jsonb_typeof(payload)='object'),
  producer_version text NOT NULL DEFAULT 'campaign-reverse-check/v1'
);

CREATE INDEX IF NOT EXISTS idx_evidence_velocity_campaign_reverse_check_latest
  ON evidence_velocity_campaign_reverse_check_results(run_at DESC,id DESC);

CREATE OR REPLACE FUNCTION evidence_velocity_campaign_reverse_check_immutable()
RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN
  RAISE EXCEPTION 'campaign reverse-check receipts are append-only';
END
$f$;

DROP TRIGGER IF EXISTS trg_evidence_velocity_campaign_reverse_check_immutable
  ON evidence_velocity_campaign_reverse_check_results;
CREATE TRIGGER trg_evidence_velocity_campaign_reverse_check_immutable
  BEFORE UPDATE OR DELETE ON evidence_velocity_campaign_reverse_check_results
  FOR EACH ROW EXECUTE FUNCTION evidence_velocity_campaign_reverse_check_immutable();

-- Receipt timing is an authority fact, not producer-provided evidence. Override
-- any supplied value so the transition interval check reads database creation time.
CREATE OR REPLACE FUNCTION evidence_velocity_campaign_reverse_check_set_run_at()
RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $f$
BEGIN
  NEW.run_at := pg_catalog.clock_timestamp();
  RETURN NEW;
END
$f$;
DROP TRIGGER IF EXISTS trg_evidence_velocity_campaign_reverse_check_database_run_at
  ON evidence_velocity_campaign_reverse_check_results;
CREATE TRIGGER trg_evidence_velocity_campaign_reverse_check_database_run_at
  BEFORE INSERT ON evidence_velocity_campaign_reverse_check_results
  FOR EACH ROW EXECUTE FUNCTION evidence_velocity_campaign_reverse_check_set_run_at();

REVOKE ALL ON TABLE evidence_velocity_campaign_reverse_check_results FROM PUBLIC;
REVOKE ALL ON SEQUENCE evidence_velocity_campaign_reverse_check_results_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION evidence_velocity_campaign_reverse_check_immutable() FROM PUBLIC;
REVOKE ALL ON FUNCTION evidence_velocity_campaign_reverse_check_set_run_at() FROM PUBLIC;

-- `ralph` is the current API/control-plane reader, never this independent
-- receipt producer. Its narrow SELECT grant keeps read consumers working while
-- making receipt manufacture unavailable to the drill/runtime role.
DO $grants$
DECLARE
  v_producer_role text := current_setting('campaign.reverse_check_producer_role', true);
  v_producer_oid oid;
  v_ralph_oid oid;
BEGIN
  SELECT oid INTO v_producer_oid FROM pg_catalog.pg_roles WHERE rolname=v_producer_role;
  SELECT oid INTO v_ralph_oid FROM pg_catalog.pg_roles WHERE rolname='ralph';
  REVOKE ALL PRIVILEGES ON TABLE public.evidence_velocity_campaign_reverse_check_results FROM PUBLIC;
  REVOKE ALL PRIVILEGES ON SEQUENCE public.evidence_velocity_campaign_reverse_check_results_id_seq FROM PUBLIC;
  REVOKE ALL PRIVILEGES ON FUNCTION public.evidence_velocity_campaign_reverse_check_immutable() FROM PUBLIC;
  REVOKE ALL PRIVILEGES ON FUNCTION public.evidence_velocity_campaign_reverse_check_set_run_at() FROM PUBLIC;
  IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname='ralph') THEN
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.evidence_velocity_campaign_reverse_check_results FROM ralph';
    EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE public.evidence_velocity_campaign_reverse_check_results_id_seq FROM ralph';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.evidence_velocity_campaign_reverse_check_immutable() FROM ralph';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.evidence_velocity_campaign_reverse_check_set_run_at() FROM ralph';
    EXECUTE 'GRANT SELECT ON TABLE public.evidence_velocity_campaign_reverse_check_results TO ralph';
  END IF;
  EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.evidence_velocity_campaign_reverse_check_results FROM %I', v_producer_role);
  EXECUTE format('REVOKE ALL PRIVILEGES ON SEQUENCE public.evidence_velocity_campaign_reverse_check_results_id_seq FROM %I', v_producer_role);
  EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION public.evidence_velocity_campaign_reverse_check_immutable() FROM %I', v_producer_role);
  EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION public.evidence_velocity_campaign_reverse_check_set_run_at() FROM %I', v_producer_role);
  EXECUTE format('GRANT INSERT ON TABLE public.evidence_velocity_campaign_reverse_check_results TO %I', v_producer_role);
  EXECUTE format('GRANT USAGE ON SEQUENCE public.evidence_velocity_campaign_reverse_check_results_id_seq TO %I', v_producer_role);
  -- Direct REVOKEs do not remove inherited grants. Assert effective authority,
  -- so an unexpected parent role cannot turn the runtime reader into a writer.
  IF EXISTS (
    SELECT 1 FROM unnest(ARRAY['INSERT','UPDATE','DELETE','TRUNCATE']) AS p(privilege_type)
    WHERE has_table_privilege(v_ralph_oid, 'public.evidence_velocity_campaign_reverse_check_results'::regclass, p.privilege_type)
  ) OR EXISTS (
    SELECT 1 FROM unnest(ARRAY['USAGE','SELECT','UPDATE']) AS p(privilege_type)
    WHERE has_sequence_privilege(v_ralph_oid, 'public.evidence_velocity_campaign_reverse_check_results_id_seq'::regclass, p.privilege_type)
  ) THEN
    RAISE EXCEPTION 'runtime role ralph retains effective reverse-check write capability through direct or inherited grants';
  END IF;
  IF NOT has_table_privilege(v_producer_oid, 'public.evidence_velocity_campaign_reverse_check_results'::regclass, 'INSERT')
     OR EXISTS (
       SELECT 1 FROM unnest(ARRAY['SELECT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) AS p(privilege_type)
       WHERE has_table_privilege(v_producer_oid, 'public.evidence_velocity_campaign_reverse_check_results'::regclass, p.privilege_type)
     )
     OR NOT has_sequence_privilege(v_producer_oid, 'public.evidence_velocity_campaign_reverse_check_results_id_seq'::regclass, 'USAGE')
     OR EXISTS (
       SELECT 1 FROM unnest(ARRAY['SELECT','UPDATE']) AS p(privilege_type)
       WHERE has_sequence_privilege(v_producer_oid, 'public.evidence_velocity_campaign_reverse_check_results_id_seq'::regclass, p.privilege_type)
     )
     OR has_function_privilege(v_producer_oid, 'public.evidence_velocity_campaign_reverse_check_set_run_at()'::regprocedure, 'EXECUTE') THEN
    RAISE EXCEPTION 'campaign reverse-check producer % effective authority is not minimal', v_producer_role;
  END IF;
END
$grants$;

-- Triggers have no independent ACL owner. Their relation owner plus the exact
-- trigger-function owner is the deterministic ownership proof for this surface.
DO $ownership$
DECLARE v_owner oid;
BEGIN
  SELECT oid INTO v_owner FROM pg_catalog.pg_roles
    WHERE rolname=current_setting('campaign.expected_owner', true);
  -- The psql precondition is authoritative; retain this defensive check so a
  -- direct SQL runner cannot skip the owner proof.
  IF v_owner IS NULL THEN RAISE EXCEPTION 'expected migration owner is unavailable for reverse-check ownership proof'; END IF;
  IF EXISTS (
    SELECT 1 FROM pg_catalog.pg_class
    WHERE oid IN (
      'public.evidence_velocity_campaign_reverse_check_results'::regclass,
      'public.evidence_velocity_campaign_reverse_check_results_id_seq'::regclass
    ) AND relowner IS DISTINCT FROM v_owner
  ) THEN RAISE EXCEPTION 'reverse-check receipt storage is not owned by the expected migration owner'; END IF;
  IF EXISTS (
    SELECT 1 FROM (VALUES
      ('trg_evidence_velocity_campaign_reverse_check_immutable',
       'public.evidence_velocity_campaign_reverse_check_results'::regclass,
       'public.evidence_velocity_campaign_reverse_check_immutable()'::regprocedure),
      ('trg_evidence_velocity_campaign_reverse_check_database_run_at',
       'public.evidence_velocity_campaign_reverse_check_results'::regclass,
       'public.evidence_velocity_campaign_reverse_check_set_run_at()'::regprocedure)
    ) AS expected(tgname,tgrelid,tgfoid)
    LEFT JOIN pg_catalog.pg_trigger AS t ON t.tgname=expected.tgname AND t.tgrelid=expected.tgrelid
    LEFT JOIN pg_catalog.pg_proc AS p ON p.oid=expected.tgfoid
    WHERE t.oid IS NULL OR t.tgfoid IS DISTINCT FROM expected.tgfoid OR p.proowner IS DISTINCT FROM v_owner
  ) THEN RAISE EXCEPTION 'reverse-check trigger ownership proof failed'; END IF;
END
$ownership$;

COMMIT;
