-- #1142: the observe allocator may read risk-block evidence but must never
-- acquire a write path to executor-owned pipeline evidence.
\set ON_ERROR_STOP on

\if :{?runtime_role}
\else
\echo 'ERROR: runtime_role is required (pass -v runtime_role=<role>)'
DO $missing_runtime_role$
BEGIN
  RAISE EXCEPTION 'runtime_role is required (pass -v runtime_role=<role>)';
END
$missing_runtime_role$;
\endif

-- Identity output deliberately precedes DCL. The supplied role is data and is
-- interpolated as an identifier only through format(..., %I).
SELECT current_database(), inet_server_port(), current_user,
       :'runtime_role' AS configured_runtime_role;
SELECT set_config('ralph.runtime_role', :'runtime_role', false);

BEGIN;

DO $runtime_grants$
DECLARE
  configured_runtime_role text := current_setting('ralph.runtime_role', true);
  configured_runtime_oid oid;
BEGIN
  SELECT oid INTO configured_runtime_oid FROM pg_roles WHERE rolname = configured_runtime_role;
  IF configured_runtime_oid IS NULL THEN
    RAISE EXCEPTION 'configured runtime_role does not exist; refusing to grant privileges';
  END IF;
  IF (SELECT rolsuper FROM pg_roles WHERE oid = configured_runtime_oid) THEN
    RAISE EXCEPTION 'runtime_role must not be a superuser; refusing to grant privileges';
  END IF;
  IF configured_runtime_role = current_user THEN
    RAISE EXCEPTION 'current_user must not equal runtime_role; use an administrative/owner connection';
  END IF;
  IF to_regclass('public.live_risk_block_events') IS NULL THEN
    RAISE EXCEPTION 'live_risk_block_events is missing; refusing to grant privileges';
  END IF;

  EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.live_risk_block_events FROM %I', configured_runtime_role);
  EXECUTE format('GRANT SELECT ON TABLE public.live_risk_block_events TO %I', configured_runtime_role);
END
$runtime_grants$;

DO $verify_runtime_grants$
DECLARE configured_runtime_role text := current_setting('ralph.runtime_role', true);
BEGIN
  IF NOT has_table_privilege(configured_runtime_role, 'public.live_risk_block_events', 'SELECT')
     OR has_table_privilege(configured_runtime_role, 'public.live_risk_block_events', 'INSERT')
     OR has_table_privilege(configured_runtime_role, 'public.live_risk_block_events', 'UPDATE')
     OR has_table_privilege(configured_runtime_role, 'public.live_risk_block_events', 'DELETE')
     OR has_table_privilege(configured_runtime_role, 'public.live_risk_block_events', 'TRUNCATE') THEN
    RAISE EXCEPTION 'runtime_role must have SELECT-only access to live_risk_block_events';
  END IF;
END
$verify_runtime_grants$;

COMMIT;
