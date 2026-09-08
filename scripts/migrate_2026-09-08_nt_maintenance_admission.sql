-- #1616: durable, host-scoped NinjaTrader maintenance admission gate.
--
-- This is deliberately a forward-only control plane.  It does not discover or
-- stop providers, and therefore cannot claim global containment until every
-- registered provider calls nt_acquire_entry_admission().
\set ON_ERROR_STOP on
SET search_path TO public;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
    CREATE ROLE ralph NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph_nt_maintenance_owner') THEN
    CREATE ROLE ralph_nt_maintenance_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph_nt_entry_producer') THEN
    CREATE ROLE ralph_nt_entry_producer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph_nt_evidence_reconciler') THEN
    CREATE ROLE ralph_nt_evidence_reconciler NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
  END IF;
END $$;

DO $$
DECLARE r name;
BEGIN
  FOREACH r IN ARRAY ARRAY['ralph_nt_maintenance_owner'::name, 'ralph_nt_entry_producer'::name, 'ralph_nt_evidence_reconciler'::name] LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r AND rolsuper = false AND rolinherit = false
                   AND rolcreaterole = false AND rolcreatedb = false AND rolreplication = false AND rolbypassrls = false) THEN
      RAISE EXCEPTION 'unsafe preexisting NT maintenance role: %', r;
    END IF;
  END LOOP;
END $$;

-- This is a one-time forward migration.  Never silently adopt an object whose
-- owner, ACL, or shape was created by an earlier attempt.
DO $$
DECLARE n text;
BEGIN
  FOREACH n IN ARRAY ARRAY['nt_maintenance_holds','nt_entry_admissions','nt_maintenance_readiness','nt_entry_producers'] LOOP
    IF to_regclass('public.' || n) IS NOT NULL THEN
      RAISE EXCEPTION '#1616 refuses pre-existing table public.%; inspect and remove the incomplete migration first', n;
    END IF;
  END LOOP;
  IF EXISTS (SELECT 1 FROM pg_class WHERE relname = 'nt_maintenance_holds_current_host' AND relnamespace = 'public'::regnamespace) THEN
    RAISE EXCEPTION '#1616 refuses pre-existing index nt_maintenance_holds_current_host';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname LIKE 'nt_%') THEN
    RAISE EXCEPTION '#1616 refuses pre-existing public nt_* function objects';
  END IF;
END $$;

CREATE TABLE public.nt_maintenance_holds (
  hold_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  host text NOT NULL,
  state text NOT NULL CHECK (state IN ('requested', 'active', 'released')),
  requested_by text NOT NULL,
  requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  activated_at timestamptz,
  released_at timestamptz,
  release_evidence_id text,
  release_reason text,
  CHECK ((state = 'requested' AND activated_at IS NULL AND released_at IS NULL)
      OR (state = 'active' AND activated_at IS NOT NULL AND released_at IS NULL)
      OR (state = 'released' AND activated_at IS NOT NULL AND released_at IS NOT NULL
          AND release_evidence_id IS NOT NULL))
);

-- A host may have one current row.  Released rows are retained as audit history.
CREATE UNIQUE INDEX nt_maintenance_holds_current_host
  ON public.nt_maintenance_holds(host) WHERE state <> 'released';

CREATE TABLE public.nt_entry_admissions (
  dispatch_id text PRIMARY KEY,
  host text NOT NULL,
  producer_id text NOT NULL,
  state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'resolved')),
  outcome text,
  admitted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  resolved_at timestamptz,
  evidence_id text,
  CHECK ((state = 'open' AND outcome IS NULL AND resolved_at IS NULL)
      OR (state = 'resolved' AND outcome IN ('confirmed', 'rejected', 'cancelled', 'exited')
          AND resolved_at IS NOT NULL AND evidence_id IS NOT NULL))
);
CREATE INDEX nt_entry_admissions_open_host
  ON public.nt_entry_admissions(host) WHERE state = 'open';

CREATE TABLE public.nt_maintenance_readiness (
  host text NOT NULL,
  hold_id uuid NOT NULL REFERENCES public.nt_maintenance_holds(hold_id),
  evidence_id text NOT NULL,
  recorded_by text NOT NULL DEFAULT current_user,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (host, hold_id, evidence_id)
);

CREATE TABLE public.nt_entry_producers (
  host text NOT NULL,
  producer_id text NOT NULL,
  producer_role name NOT NULL,
  registered_by name NOT NULL,
  registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (host, producer_id),
  UNIQUE (host, producer_role)
);

REVOKE ALL ON public.nt_maintenance_holds, public.nt_entry_admissions, public.nt_maintenance_readiness, public.nt_entry_producers
  FROM PUBLIC, ralph, ralph_nt_maintenance_owner, ralph_nt_entry_producer, ralph_nt_evidence_reconciler;

CREATE OR REPLACE FUNCTION public.nt_require_role(role_name text)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  IF session_user <> 'postgres' AND NOT pg_has_role(session_user, role_name, 'member') THEN
    RAISE EXCEPTION 'nt maintenance operation denied for role % (requires %)', session_user, role_name
      USING ERRCODE = '42501';
  END IF;
END $$;

CREATE OR REPLACE FUNCTION public.nt_host_lock(p_host text)
RETURNS void LANGUAGE sql AS $$
  SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('ralph:nt-maintenance:' || p_host, 1616))
$$;

CREATE OR REPLACE FUNCTION public.nt_register_producer(p_host text, p_producer_id text, p_producer_role name)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  PERFORM public.nt_require_role('ralph_nt_maintenance_owner');
  IF p_host IS NULL OR p_host = '' OR p_producer_id IS NULL OR p_producer_id = '' OR p_producer_role IS NULL
     OR NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = p_producer_role
                   AND rolsuper = false AND rolcreaterole = false AND rolcreatedb = false
                   AND rolreplication = false AND rolbypassrls = false AND rolinherit = false) THEN
    RAISE EXCEPTION 'malformed or untrusted producer registration' USING ERRCODE = '22023';
  END IF;
  INSERT INTO public.nt_entry_producers(host, producer_id, producer_role, registered_by)
    VALUES (p_host, p_producer_id, p_producer_role, session_user)
    ON CONFLICT (host, producer_id) DO UPDATE SET producer_role = EXCLUDED.producer_role,
      registered_by = EXCLUDED.registered_by, registered_at = clock_timestamp();
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.nt_acquire_entry_admission(p_host text, p_producer_id text, p_dispatch_id text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE existing_state text;
BEGIN
  PERFORM public.nt_require_role('ralph_nt_entry_producer');
  IF p_host IS NULL OR p_host = '' OR p_producer_id IS NULL OR p_producer_id = '' OR p_dispatch_id IS NULL OR p_dispatch_id = '' THEN
    RAISE EXCEPTION 'malformed entry admission identity' USING ERRCODE = '22023';
  END IF;
  PERFORM public.nt_host_lock(p_host);
  IF NOT EXISTS (SELECT 1 FROM public.nt_entry_producers WHERE host = p_host AND producer_id = p_producer_id AND producer_role = session_user) THEN
    RAISE EXCEPTION 'producer is not registered for host' USING ERRCODE = '42501';
  END IF;
  PERFORM public.nt_host_lock(p_host);
  SELECT state INTO existing_state FROM public.nt_maintenance_holds WHERE host = p_host AND state <> 'released';
  IF existing_state IS NOT NULL THEN RETURN false; END IF;
  INSERT INTO public.nt_entry_admissions(dispatch_id, host, producer_id)
    VALUES (p_dispatch_id, p_host, p_producer_id)
    ON CONFLICT (dispatch_id) DO NOTHING;
  IF NOT FOUND THEN RAISE EXCEPTION 'dispatch_id already used' USING ERRCODE = '23505'; END IF;
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.nt_finish_entry_admission(p_host text, p_producer_id text, p_dispatch_id text, p_outcome text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  PERFORM public.nt_require_role('ralph_nt_entry_producer');
  PERFORM public.nt_host_lock(p_host);
  IF NOT EXISTS (SELECT 1 FROM public.nt_entry_producers
                 WHERE host = p_host AND producer_id = p_producer_id AND producer_role = session_user) THEN
    RAISE EXCEPTION 'producer is not registered for host' USING ERRCODE = '42501';
  END IF;
  IF p_outcome IS DISTINCT FROM 'rejected' THEN
    -- Only definitive pre-dispatch rejection is producer-resolvable. Transport
    -- acceptance and uncertain execution require independent reconciliation.
    RETURN false;
  END IF;
  UPDATE public.nt_entry_admissions SET state = 'resolved', outcome = p_outcome,
      resolved_at = clock_timestamp(), evidence_id = 'producer:' || session_user
    WHERE dispatch_id = p_dispatch_id AND host = p_host AND producer_id = p_producer_id AND state = 'open';
  RETURN FOUND;
END $$;

CREATE OR REPLACE FUNCTION public.nt_reconcile_entry_admission(p_dispatch_id text, p_outcome text, p_evidence_id text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  PERFORM public.nt_require_role('ralph_nt_evidence_reconciler');
  IF p_outcome NOT IN ('confirmed', 'rejected', 'cancelled', 'exited') OR p_evidence_id IS NULL OR p_evidence_id = '' THEN
    RAISE EXCEPTION 'malformed trusted admission evidence' USING ERRCODE = '22023';
  END IF;
  UPDATE public.nt_entry_admissions SET state = 'resolved', outcome = p_outcome,
      resolved_at = clock_timestamp(), evidence_id = p_evidence_id
    WHERE dispatch_id = p_dispatch_id AND state = 'open';
  RETURN FOUND;
END $$;

CREATE OR REPLACE FUNCTION public.nt_request_maintenance_hold(p_host text, p_requested_by text)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE hid uuid;
BEGIN
  PERFORM public.nt_require_role('ralph_nt_maintenance_owner');
  IF p_host IS NULL OR p_host = '' OR p_requested_by IS NULL OR p_requested_by = '' THEN
    RAISE EXCEPTION 'malformed maintenance hold request' USING ERRCODE = '22023';
  END IF;
  PERFORM public.nt_host_lock(p_host);
  SELECT hold_id INTO hid FROM public.nt_maintenance_holds WHERE host = p_host AND state <> 'released';
  IF hid IS NOT NULL THEN RETURN hid; END IF;
  INSERT INTO public.nt_maintenance_holds(host, state, requested_by) VALUES (p_host, 'requested', p_requested_by)
    RETURNING hold_id INTO hid;
  RETURN hid;
END $$;

CREATE OR REPLACE FUNCTION public.nt_activate_after_drain(p_host text, p_hold_id uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE open_count bigint;
BEGIN
  PERFORM public.nt_require_role('ralph_nt_maintenance_owner');
  PERFORM public.nt_host_lock(p_host);
  SELECT count(*) INTO open_count FROM public.nt_entry_admissions WHERE host = p_host AND state = 'open';
  IF open_count <> 0 THEN RETURN false; END IF;
  UPDATE public.nt_maintenance_holds SET state = 'active', activated_at = clock_timestamp()
    WHERE host = p_host AND hold_id = p_hold_id AND state = 'requested';
  RETURN FOUND;
END $$;

CREATE OR REPLACE FUNCTION public.nt_record_release_readiness(p_host text, p_hold_id uuid, p_evidence_id text, p_evidence_at timestamptz)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  PERFORM public.nt_require_role('ralph_nt_evidence_reconciler');
  IF p_evidence_id IS NULL OR p_evidence_id = '' OR p_evidence_at IS NULL
     OR p_evidence_at < clock_timestamp() - interval '5 minutes'
     OR p_evidence_at > clock_timestamp() + interval '30 seconds' THEN
    RAISE EXCEPTION 'stale, future, or malformed readiness evidence' USING ERRCODE = '22023';
  END IF;
  INSERT INTO public.nt_maintenance_readiness(host, hold_id, evidence_id, recorded_at)
    SELECT p_host, p_hold_id, p_evidence_id, p_evidence_at WHERE EXISTS (
      SELECT 1 FROM public.nt_maintenance_holds WHERE host = p_host AND hold_id = p_hold_id AND state = 'active'
    ) ON CONFLICT DO NOTHING;
  RETURN FOUND;
END $$;

CREATE OR REPLACE FUNCTION public.nt_explicit_release(p_host text, p_hold_id uuid, p_evidence_id text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  PERFORM public.nt_require_role('ralph_nt_maintenance_owner');
  PERFORM public.nt_host_lock(p_host);
  IF NOT EXISTS (SELECT 1 FROM public.nt_maintenance_readiness WHERE host = p_host AND hold_id = p_hold_id AND evidence_id = p_evidence_id
                AND recorded_at >= clock_timestamp() - interval '10 seconds' AND recorded_at <= clock_timestamp()) THEN
    RAISE EXCEPTION 'trusted readiness evidence required before release' USING ERRCODE = '42501';
  END IF;
  UPDATE public.nt_maintenance_holds SET state = 'released', released_at = clock_timestamp(), release_evidence_id = p_evidence_id
    WHERE host = p_host AND hold_id = p_hold_id AND state = 'active';
  RETURN FOUND;
END $$;

CREATE OR REPLACE FUNCTION public.nt_read_hold(p_host text)
RETURNS TABLE(hold_id uuid, host text, state text, requested_by text, requested_at timestamptz, activated_at timestamptz, released_at timestamptz, release_evidence_id text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
  SELECT h.hold_id, h.host, h.state, h.requested_by, h.requested_at, h.activated_at, h.released_at, h.release_evidence_id
    FROM public.nt_maintenance_holds h WHERE h.host = p_host ORDER BY h.requested_at DESC LIMIT 1
$$;

REVOKE ALL ON FUNCTION public.nt_require_role(text), public.nt_host_lock(text), public.nt_register_producer(text,text,name),
  public.nt_acquire_entry_admission(text,text,text), public.nt_finish_entry_admission(text,text,text,text), public.nt_reconcile_entry_admission(text,text,text),
  public.nt_request_maintenance_hold(text,text), public.nt_activate_after_drain(text,uuid), public.nt_record_release_readiness(text,uuid,text,timestamptz),
  public.nt_explicit_release(text,uuid,text), public.nt_read_hold(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.nt_acquire_entry_admission(text,text,text), public.nt_finish_entry_admission(text,text,text,text) TO ralph_nt_entry_producer;
GRANT EXECUTE ON FUNCTION public.nt_reconcile_entry_admission(text,text,text) TO ralph_nt_evidence_reconciler;
GRANT EXECUTE ON FUNCTION public.nt_record_release_readiness(text,uuid,text,timestamptz) TO ralph_nt_evidence_reconciler;
GRANT EXECUTE ON FUNCTION public.nt_register_producer(text,text,name) TO ralph_nt_maintenance_owner;
GRANT EXECUTE ON FUNCTION public.nt_request_maintenance_hold(text,text), public.nt_activate_after_drain(text,uuid), public.nt_explicit_release(text,uuid,text) TO ralph_nt_maintenance_owner;
GRANT EXECUTE ON FUNCTION public.nt_read_hold(text) TO ralph_nt_maintenance_owner, ralph_nt_entry_producer, ralph_nt_evidence_reconciler;

COMMENT ON TABLE public.nt_maintenance_holds IS 'Durable manual host hold. A requested hold blocks new registered admissions; release is never automatic.';
COMMENT ON TABLE public.nt_entry_admissions IS 'Registered entry admissions only; exits/cancels are intentionally outside this gate.';
