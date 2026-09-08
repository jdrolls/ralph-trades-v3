-- Attended recovery only. No enrollment, proof, hold, key or positive ACK seeded.
BEGIN;
DO $$
DECLARE n text;
BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph_nt_containment_verifier') THEN
  CREATE ROLE ralph_nt_containment_verifier NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
 END IF;
 IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph_nt_containment_verifier' AND NOT rolsuper AND NOT rolcreaterole AND NOT rolcreatedb AND NOT rolinherit AND NOT rolreplication AND NOT rolbypassrls)
 OR EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.roleid OR r.oid=m.member WHERE r.rolname='ralph_nt_containment_verifier') THEN
  RAISE EXCEPTION 'containment verifier must be an isolated safe role'; END IF;
 FOREACH n IN ARRAY ARRAY['nt_maintenance_holds','nt_entry_producers','nt_entry_admissions','incidents'] LOOP
  IF NOT EXISTS (SELECT 1 FROM pg_class WHERE oid=to_regclass('public.'||n) AND relkind='r' AND pg_get_userbyid(relowner)=current_user) THEN
   RAISE EXCEPTION 'missing or differently owned prerequisite %',n; END IF;
 END LOOP;
 IF NOT EXISTS (SELECT 1 FROM pg_proc WHERE oid=to_regprocedure('public.production_capability_outage_hold_matches(jsonb)') AND pg_get_userbyid(proowner)=current_user AND prosecdef) THEN
  RAISE EXCEPTION 'reviewed attended outage migration required'; END IF;
END $$;

-- Administrator enrollment is intentionally separate from producer registration.
-- Values must come from the independently reviewed complete entry-path inventory.
CREATE TABLE public.production_maintenance_inventory (
 inventory_id uuid PRIMARY KEY,
 host text NOT NULL CHECK(host='nt-windows'),
 producer_set jsonb NOT NULL CHECK(jsonb_typeof(producer_set)='array' AND jsonb_array_length(producer_set)=1),
 deployed_commit text NOT NULL CHECK(deployed_commit ~ '^[0-9a-f]{40}$'),
 deployed_tree_sha256 text NOT NULL CHECK(deployed_tree_sha256 ~ '^[0-9a-f]{64}$'),
 inventory_manifest_sha256 text NOT NULL CHECK(inventory_manifest_sha256 ~ '^[0-9a-f]{64}$'),
 external_boundary_sha256 text NOT NULL CHECK(external_boundary_sha256 ~ '^[0-9a-f]{64}$'),
 verifier_id text NOT NULL UNIQUE CHECK(verifier_id ~ '^[A-Za-z0-9._:-]{1,128}$'),
 verifier_secret bytea NOT NULL CHECK(octet_length(verifier_secret)=32),
 enrolled_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE public.production_maintenance_bindings (
 proof_id uuid PRIMARY KEY,
 hold_id uuid NOT NULL REFERENCES public.nt_maintenance_holds(hold_id),
 incident_id uuid NOT NULL REFERENCES public.incidents(incident_id),
 owner_id text NOT NULL,
 generation bigint NOT NULL UNIQUE CHECK(generation>0),
 inventory_id uuid NOT NULL REFERENCES public.production_maintenance_inventory(inventory_id),
 producer_set jsonb NOT NULL,
 payload jsonb NOT NULL,
 signature bytea NOT NULL CHECK(octet_length(signature)=32),
 observed_at timestamptz NOT NULL,
 expires_at timestamptz NOT NULL,
 published_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE public.production_maintenance_inventory_revocations (
 inventory_id uuid PRIMARY KEY REFERENCES public.production_maintenance_inventory(inventory_id),
 revoked_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER maintenance_inventory_append_only BEFORE UPDATE OR DELETE ON public.production_maintenance_inventory FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER maintenance_binding_append_only BEFORE UPDATE OR DELETE ON public.production_maintenance_bindings FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER maintenance_revocation_append_only BEFORE UPDATE OR DELETE ON public.production_maintenance_inventory_revocations FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
ALTER TABLE public.production_maintenance_inventory ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_maintenance_bindings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_maintenance_inventory_revocations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.production_maintenance_inventory,public.production_maintenance_bindings,public.production_maintenance_inventory_revocations FROM PUBLIC,ralph,ralph_nt_containment_verifier,ralph_nt_maintenance_owner,ralph_nt_entry_producer,ralph_nt_evidence_reconciler,ralph_production_capability,ralph_production_executor,ralph_production_observer;

CREATE FUNCTION public.production_maintenance_current_producers()
RETURNS jsonb LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
 SELECT coalesce(jsonb_agg(jsonb_build_object('producer_id',p.producer_id,'producer_role',p.producer_role::text,
 'registered_at',to_char(p.registered_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"')) ORDER BY p.producer_id),'[]'::jsonb)
 FROM public.nt_entry_producers p JOIN pg_roles r ON r.rolname=p.producer_role
 WHERE p.host='nt-windows' AND NOT r.rolsuper AND NOT r.rolcreaterole AND NOT r.rolcreatedb
 AND NOT r.rolinherit AND NOT r.rolreplication AND NOT r.rolbypassrls
 AND r.rolname NOT IN ('ralph','ralph_nt_containment_verifier','ralph_nt_maintenance_owner','ralph_nt_evidence_reconciler',
 'ralph_production_capability','ralph_production_executor','ralph_production_observer')
 AND NOT pg_has_role(r.oid,(SELECT oid FROM pg_roles WHERE rolname='ralph_nt_containment_verifier'),'MEMBER')
$$;

CREATE FUNCTION public.production_maintenance_publish_binding(p jsonb, p_signature bytea)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE inventory public.production_maintenance_inventory%ROWTYPE; producers jsonb; body text;
 observed timestamptz; expires timestamptz; fields text[] := ARRAY[
 'proof_id','inventory_id','incident_id','owner_id','host','hold_id','generation','verifier_id',
 'observed_at','expires_at','deployed_commit','deployed_tree_sha256','inventory_manifest_sha256',
 'external_boundary_sha256','runtime_host','runtime_boot_id','runtime_pid','runtime_started_at',
 'runtime_producer_id','runtime_db_role','producer_set_sha256','external_boundary_kind'];
BEGIN
 IF session_user <> 'ralph_nt_containment_verifier' OR p IS NULL OR jsonb_typeof(p)<>'object'
 OR NOT p ?& fields OR p-fields <> '{}'::jsonb OR octet_length(p::text)>8192
 OR EXISTS(SELECT 1 FROM jsonb_each(p) WHERE jsonb_typeof(value)<>'string' OR position('|' IN value #>> '{}')>0)
 OR p_signature IS NULL OR octet_length(p_signature)<>32 THEN RETURN false; END IF;
 SELECT * INTO inventory FROM public.production_maintenance_inventory WHERE inventory_id=(p->>'inventory_id')::uuid AND verifier_id=p->>'verifier_id';
 IF inventory.inventory_id IS NULL OR EXISTS(SELECT 1 FROM public.production_maintenance_inventory_revocations WHERE inventory_id=inventory.inventory_id) THEN RETURN false; END IF;
 SELECT string_agg(value,'|' ORDER BY key COLLATE "C") INTO body FROM jsonb_each_text(p);
 IF public.production_capability_crypto_hmac(convert_to('ralph:maintenance-binding:v1|'||body,'UTF8'),inventory.verifier_secret) <> p_signature THEN RETURN false; END IF;
 IF p->>'host'<>'nt-windows' OR p->>'runtime_host'<>'ralph-live' OR p->>'runtime_producer_id'<>'ralph-live-entry'
 OR p->>'external_boundary_kind'<>'native_entry_disabled_and_external_senders_denied'
 OR p->>'owner_id' !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
 OR p->>'runtime_pid' !~ '^[1-9][0-9]{0,9}$' OR (p->>'runtime_pid')::bigint>2147483647
 OR p->>'generation' !~ '^[1-9][0-9]{0,17}$'
 OR p->>'deployed_commit'<>inventory.deployed_commit OR p->>'deployed_tree_sha256'<>inventory.deployed_tree_sha256
 OR p->>'inventory_manifest_sha256'<>inventory.inventory_manifest_sha256 OR p->>'external_boundary_sha256'<>inventory.external_boundary_sha256
 OR p->>'observed_at' !~ '(Z|[+]00:00)$' OR p->>'expires_at' !~ '(Z|[+]00:00)$'
 OR p->>'runtime_started_at' !~ '(Z|[+]00:00)$' THEN RETURN false; END IF;
 PERFORM (p->>'proof_id')::uuid; PERFORM (p->>'runtime_boot_id')::uuid;
 PERFORM public.nt_host_lock('nt-windows');
 -- The legacy producer-registration API does not take the host lock. This
 -- table lock also serializes its INSERT/UPDATE with snapshot verification.
 LOCK TABLE public.nt_entry_producers IN SHARE MODE;
 observed:=(p->>'observed_at')::timestamptz; expires:=(p->>'expires_at')::timestamptz;
 IF observed NOT BETWEEN clock_timestamp()-interval '5 seconds' AND clock_timestamp()
 OR expires<=clock_timestamp() OR expires>observed+interval '120 seconds'
 OR (p->>'runtime_started_at')::timestamptz>observed THEN RETURN false; END IF;
 producers:=public.production_maintenance_current_producers();
 IF producers<>inventory.producer_set OR jsonb_array_length(producers)<>1
 OR (SELECT count(*) FROM public.nt_entry_producers WHERE host='nt-windows')<>1
 OR producers->0->>'producer_id'<>'ralph-live-entry' OR producers->0->>'producer_role'<>p->>'runtime_db_role'
 OR encode(public.production_capability_crypto_digest(convert_to(producers::text,'UTF8')),'hex')<>p->>'producer_set_sha256'
 OR EXISTS(SELECT 1 FROM public.nt_entry_admissions WHERE host='nt-windows' AND state='open')
 OR NOT EXISTS(SELECT 1 FROM public.nt_maintenance_holds WHERE hold_id=(p->>'hold_id')::uuid AND host='nt-windows' AND state='active' AND requested_by=p->>'owner_id')
 OR NOT EXISTS(SELECT 1 FROM public.incidents WHERE incident_id=(p->>'incident_id')::uuid AND lifecycle_state='open' AND classification='actionable' AND activation_mode='monitoring_only' AND alert_type='ninjatrader_unhealthy')
 OR (p->>'generation')::bigint<=coalesce((SELECT max(generation) FROM public.production_maintenance_bindings),0)
 OR EXISTS(SELECT 1 FROM public.production_maintenance_bindings WHERE hold_id=(p->>'hold_id')::uuid
    AND (incident_id<>(p->>'incident_id')::uuid OR owner_id<>p->>'owner_id'))
 THEN RETURN false; END IF;
 INSERT INTO public.production_maintenance_bindings(proof_id,hold_id,incident_id,owner_id,generation,inventory_id,producer_set,payload,signature,observed_at,expires_at)
 VALUES((p->>'proof_id')::uuid,(p->>'hold_id')::uuid,(p->>'incident_id')::uuid,p->>'owner_id',(p->>'generation')::bigint,
 inventory.inventory_id,producers,p,p_signature,observed,expires) ON CONFLICT DO NOTHING;
 RETURN FOUND;
EXCEPTION WHEN invalid_text_representation OR datetime_field_overflow OR numeric_value_out_of_range THEN RETURN false;
END $$;

CREATE FUNCTION public.production_capability_verify_maintenance_hold(p_incident text,p_owner text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE b public.production_maintenance_bindings%ROWTYPE; producers jsonb;
BEGIN
 PERFORM public.nt_host_lock('nt-windows');
 LOCK TABLE public.nt_entry_producers IN SHARE MODE;
 SELECT * INTO b FROM public.production_maintenance_bindings WHERE incident_id=p_incident::uuid AND owner_id=p_owner ORDER BY generation DESC LIMIT 1;
 IF b.proof_id IS NULL OR b.observed_at>clock_timestamp() OR b.expires_at<=clock_timestamp()
 OR EXISTS(SELECT 1 FROM public.production_maintenance_inventory_revocations WHERE inventory_id=b.inventory_id)
 OR NOT EXISTS(SELECT 1 FROM public.nt_maintenance_holds WHERE hold_id=b.hold_id AND host='nt-windows' AND state='active' AND requested_by=b.owner_id)
 OR EXISTS(SELECT 1 FROM public.nt_entry_admissions WHERE host='nt-windows' AND state='open')
 OR NOT EXISTS(SELECT 1 FROM public.incidents WHERE incident_id=b.incident_id AND lifecycle_state='open' AND classification='actionable' AND activation_mode='monitoring_only' AND alert_type='ninjatrader_unhealthy') THEN RETURN NULL; END IF;
 producers:=public.production_maintenance_current_producers();
 IF producers<>b.producer_set OR jsonb_array_length(producers)<>1
 OR (SELECT count(*) FROM public.nt_entry_producers WHERE host='nt-windows')<>1 THEN RETURN NULL; END IF;
 -- This timestamp is a database containment read. It does not refresh broker,
 -- deployment, external-boundary or original preclose observation timestamps.
 RETURN jsonb_build_object('incident_id',b.incident_id,'owner_id',b.owner_id,'host','nt-windows',
 'hold_id',b.hold_id,'generation',b.generation,'entry_state','blocked','release_policy','reconcile_only',
 'producer_count',jsonb_array_length(producers),'observed_at',clock_timestamp(),
 'proof_id',b.proof_id,'proof_observed_at',b.observed_at,'proof_expires_at',b.expires_at);
EXCEPTION WHEN invalid_text_representation THEN RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION public.production_maintenance_current_producers(),public.production_maintenance_publish_binding(jsonb,bytea),public.production_capability_verify_maintenance_hold(text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.production_maintenance_publish_binding(jsonb,bytea) TO ralph_nt_containment_verifier;
-- Registry owner invokes verify directly and via the security-definer outage
-- verifier. Runtime, producer and observer receive no new read/write privileges.
COMMIT;
