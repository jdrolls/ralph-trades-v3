-- Narrow close-absence-launch transition. Does not release maintenance or assert
-- post-start broker readiness. Requires base capability + terminate fallback.
BEGIN;
DO $guard$ BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph_production_observer' AND NOT rolsuper AND NOT rolcreaterole AND NOT rolcreatedb AND NOT rolinherit AND NOT rolreplication AND NOT rolbypassrls) THEN
 RAISE EXCEPTION 'unsafe observer role'; END IF;
 IF NOT EXISTS (SELECT 1 FROM pg_proc WHERE oid='public.production_capability_risk_is_current(text,uuid,uuid,uuid,text,text,text,text,jsonb)'::regprocedure
 AND pg_get_userbyid(proowner)=current_user AND prosecdef AND prosrc=$expected$
  SELECT EXISTS (
    SELECT 1
      FROM public.production_capability_risk_attestations risk
      JOIN public.production_capability_leases lease
        ON lease.lease_id = risk.lease_id
       AND lease.grant_id = risk.grant_id
       AND lease.incident_id = risk.incident_id
       AND lease.owner_id = risk.owner_id
     WHERE risk.risk_attestation_id = p_risk_attestation_id
       AND risk.incident_id = p_incident_id
       AND risk.grant_id = p_grant_id
       AND risk.lease_id = p_lease_id
       AND risk.owner_id = p_owner_id
       AND risk.scope_digest = p_scope_digest
       AND public.production_capability_scope_is_canonical(p_scope)
       AND public.production_capability_scope_digest(p_scope) = p_scope_digest
       AND risk.source_intent_id IS NOT DISTINCT FROM p_source_intent_id
       AND risk.observed_at <= clock_timestamp()
       AND risk.observed_at >= clock_timestamp() - interval '60 seconds'
       -- Evidence must have been observed after this lease was acquired. A
       -- fresh wall-clock row from before the lease is not evidence for it.
       AND risk.observed_at >= lease.acquired_at
       AND lease.lease_state = 'active'
       AND lease.expires_at > clock_timestamp()
       AND risk.firm_risk_approved
       AND risk.copier_coverage_confirmed
       AND risk.slippage_within_limit
       AND (risk.market_window_open OR p_operation IN ('broker_close_order','broker_flatten'))
       AND (p_operation NOT IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate') OR (risk.flatness_confirmed AND risk.working_orders_clear))
       AND (
         p_operation IN ('broker_place_order','broker_close_order','broker_flatten')
         AND risk.position_quantity IS NOT NULL
         AND risk.position_side IS NOT NULL
         AND EXISTS (
           SELECT 1
             FROM public.production_capability_execution_sources source
            WHERE source.source_intent_id = p_source_intent_id
              AND public.production_capability_source_matches_operation(p_source_intent_id, p_operation, p_scope)
              AND source.requested_action = p_operation
              AND source.canonical_contract = p_scope->>'instrument'
              AND source.source_account = p_scope->>'account_id'
              AND source.quantity = risk.position_quantity
              AND source.side = risk.position_side
              AND (p_operation = 'broker_close_order' AND source.order_id = p_scope->>'order_id'
                   OR p_operation IN ('broker_place_order','broker_flatten') AND p_scope->>'order_id' IS NULL)
         )
         OR
         p_operation NOT IN ('broker_place_order','broker_close_order','broker_flatten')
         AND risk.position_quantity IS NULL
         AND risk.position_side IS NULL
         AND p_source_intent_id IS NULL
       )
       AND risk.working_orders_clear = (risk.working_order_count = 0)
  )
$expected$) THEN
 RAISE EXCEPTION 'unexpected risk validator definition or owner'; END IF;
END $guard$;
CREATE TABLE public.production_capability_close_containment (
 close_intent_id uuid PRIMARY KEY REFERENCES public.production_capability_lifecycle_close_attempts(close_intent_id),
 payload jsonb NOT NULL, observer_id text NOT NULL, signature bytea NOT NULL
);
CREATE TABLE public.production_capability_launch_absence (
 proof_id uuid PRIMARY KEY, close_intent_id uuid NOT NULL REFERENCES public.production_capability_close_containment(close_intent_id),
 grant_id uuid NOT NULL REFERENCES public.production_capability_grants(grant_id),
 observed_at timestamptz NOT NULL, payload jsonb NOT NULL, observer_id text NOT NULL, signature bytea NOT NULL
);
CREATE TABLE public.production_capability_launch_bindings (
 grant_id uuid PRIMARY KEY REFERENCES public.production_capability_grants(grant_id),
 close_intent_id uuid NOT NULL UNIQUE REFERENCES public.production_capability_close_containment(close_intent_id),
 initial_proof_id uuid NOT NULL UNIQUE REFERENCES public.production_capability_launch_absence(proof_id)
);
CREATE TRIGGER close_containment_append_only BEFORE UPDATE OR DELETE ON public.production_capability_close_containment FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER launch_absence_append_only BEFORE UPDATE OR DELETE ON public.production_capability_launch_absence FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER launch_bindings_append_only BEFORE UPDATE OR DELETE ON public.production_capability_launch_bindings FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
ALTER TABLE public.production_capability_close_containment ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_launch_absence ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_launch_bindings ENABLE ROW LEVEL SECURITY;

CREATE FUNCTION public.production_capability_outage_signature(p jsonb, kind text, observer_name text, sig bytea)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE secret bytea; body text;
BEGIN
 IF session_user <> 'ralph_production_observer' OR jsonb_typeof(p) <> 'object' OR sig IS NULL OR octet_length(sig) <> 32
 OR EXISTS (SELECT 1 FROM jsonb_each(p) WHERE jsonb_typeof(value) <> 'string' OR position('|' IN value #>> '{}') > 0) THEN RETURN false; END IF;
 SELECT observer_secret INTO secret FROM public.production_capability_observer_keys WHERE observer_id=observer_name;
 SELECT string_agg(value,'|' ORDER BY key COLLATE "C") INTO body FROM jsonb_each_text(p);
 RETURN secret IS NOT NULL AND public.production_capability_crypto_hmac(convert_to(kind || '|' || body,'UTF8'),secret)=sig;
END $$;

CREATE FUNCTION public.production_capability_outage_hold_matches(p jsonb)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE h jsonb;
BEGIN
 -- Deliberately absent until all producer containment is installed. Never fall
 -- back to a flag or manufacture a host-wide containment acknowledgement.
 IF NOT EXISTS (SELECT 1 FROM pg_proc WHERE oid=to_regprocedure('public.production_capability_verify_maintenance_hold(text,text)')
                AND pg_get_userbyid(proowner)=current_user) THEN RETURN false; END IF;
 EXECUTE 'SELECT public.production_capability_verify_maintenance_hold($1,$2)' INTO h
   USING p->>'incident_id',p->>'owner_id';
 RETURN h IS NOT NULL AND h->>'host'='nt-windows' AND h->>'incident_id'=p->>'incident_id'
 AND h->>'owner_id'=p->>'owner_id' AND h->>'entry_state'='blocked'
 AND h->>'release_policy'='reconcile_only' AND h->>'hold_id'=p->>'hold_id'
 AND h->>'generation'=p->>'generation' AND (h->>'producer_count')::int > 0
 AND (h->>'observed_at')::timestamptz BETWEEN clock_timestamp()-interval '5 seconds' AND clock_timestamp();
END $$;

CREATE FUNCTION public.production_capability_publish_close_containment(p jsonb, observer_name text, sig bytea)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE c public.production_capability_lifecycle_close_attempts%ROWTYPE;
 i public.production_capability_intents%ROWTYPE; r public.production_capability_risk_attestations%ROWTYPE;
BEGIN
 IF p IS NULL OR NOT p ?& ARRAY['close_intent_id','close_claim_id','incident_id','owner_id','host','process_id','process_started_at','session_id','hold_id','generation','risk_id']
 OR p - ARRAY['close_intent_id','close_claim_id','incident_id','owner_id','host','process_id','process_started_at','session_id','hold_id','generation','risk_id'] <> '{}'::jsonb
 OR NOT public.production_capability_outage_signature(p,'ralph:close-containment:v1',observer_name,sig) THEN RETURN false; END IF;
 SELECT * INTO i FROM public.production_capability_intents WHERE intent_id=(p->>'close_intent_id')::uuid FOR UPDATE;
 SELECT * INTO c FROM public.production_capability_lifecycle_close_attempts WHERE close_intent_id=i.intent_id;
 SELECT * INTO r FROM public.production_capability_risk_attestations WHERE risk_attestation_id=i.risk_attestation_id;
 IF i.intent_id IS NULL OR c.close_intent_id IS NULL OR r.risk_attestation_id IS NULL
 OR i.execution_state <> 'claimed' OR i.execution_claim_id::text <> p->>'close_claim_id'
 OR i.execution_claimed_at NOT BETWEEN clock_timestamp()-interval '20 seconds' AND clock_timestamp()
 OR c.observed_at NOT BETWEEN clock_timestamp()-interval '10 seconds' AND clock_timestamp()
 OR public.production_capability_risk_is_current(i.risk_attestation_id,i.incident_id,i.grant_id,i.lease_id,
      i.owner_id,i.scope_digest,i.source_intent_id,i.operation,i.scope) IS DISTINCT FROM true
 OR i.incident_id::text <> p->>'incident_id' OR i.owner_id <> p->>'owner_id'
 OR c.host <> p->>'host' OR c.process_id::text <> p->>'process_id'
 OR c.process_started_at <> (p->>'process_started_at')::timestamptz
 OR (p->>'session_id')::int <= 0 OR (p->>'generation')::bigint <= 0
 OR r.risk_attestation_id <> p->>'risk_id' OR NOT r.flatness_confirmed OR NOT r.working_orders_clear
 OR r.observed_at < clock_timestamp()-interval '60 seconds'
 OR public.production_capability_outage_hold_matches(p) IS DISTINCT FROM true THEN RETURN false; END IF;
 INSERT INTO public.production_capability_close_containment VALUES(i.intent_id,p,observer_name,sig) ON CONFLICT DO NOTHING;
 RETURN FOUND;
END $$;

CREATE FUNCTION public.production_capability_publish_launch_absence(p jsonb, observer_name text, sig bytea)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE c jsonb; i public.production_capability_intents%ROWTYPE; g public.production_capability_grants%ROWTYPE;
 observed timestamptz; existing uuid;
BEGIN
 IF p IS NULL OR NOT p ?& ARRAY['proof_id','grant_id','close_intent_id','close_claim_id','incident_id','owner_id','host','process_id','process_started_at','session_id','hold_id','generation','risk_id','observed_at','absence']
 OR p - ARRAY['proof_id','grant_id','close_intent_id','close_claim_id','incident_id','owner_id','host','process_id','process_started_at','session_id','hold_id','generation','risk_id','observed_at','absence'] <> '{}'::jsonb
 OR p->>'absence' <> 'no_ninjatrader_processes'
 OR NOT public.production_capability_outage_signature(p,'ralph:launch-absence:v1',observer_name,sig) THEN RETURN false; END IF;
 SELECT * INTO i FROM public.production_capability_intents WHERE intent_id=(p->>'close_intent_id')::uuid FOR UPDATE;
 SELECT payload INTO c FROM public.production_capability_close_containment WHERE close_intent_id=i.intent_id;
 SELECT * INTO g FROM public.production_capability_grants WHERE grant_id=(p->>'grant_id')::uuid;
 observed := (p->>'observed_at')::timestamptz;
 IF c IS NULL OR c <> p - ARRAY['proof_id','grant_id','observed_at','absence']
 OR i.execution_state <> 'completed' OR i.execution_claim_id::text <> p->>'close_claim_id'
 OR NOT EXISTS (SELECT 1 FROM public.production_capability_receipts WHERE intent_id=i.intent_id AND result='unknown' AND recorded_at <= observed)
 OR g.grant_id IS NULL OR g.operation <> 'ninjatrader_launch' OR g.grant_state <> 'active'
 OR g.incident_id <> i.incident_id OR g.owner_id <> i.owner_id OR g.scope <> i.scope
 OR g.expires_at <= clock_timestamp() OR observed NOT BETWEEN clock_timestamp()-interval '5 seconds' AND clock_timestamp()
 OR public.production_capability_outage_hold_matches(c) IS DISTINCT FROM true THEN RETURN false; END IF;
 SELECT grant_id INTO existing FROM public.production_capability_launch_bindings WHERE close_intent_id=i.intent_id;
 IF existing IS NOT NULL AND existing <> g.grant_id THEN RETURN false; END IF;
 INSERT INTO public.production_capability_launch_absence VALUES((p->>'proof_id')::uuid,i.intent_id,g.grant_id,observed,p,observer_name,sig) ON CONFLICT DO NOTHING;
 IF NOT FOUND THEN RETURN false; END IF;
 INSERT INTO public.production_capability_launch_bindings VALUES(g.grant_id,i.intent_id,(p->>'proof_id')::uuid) ON CONFLICT DO NOTHING;
 RETURN true;
END $$;

CREATE FUNCTION public.production_capability_launch_outage_current(grant_key uuid, risk_key text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE context jsonb; oldrisk public.production_capability_risk_attestations%ROWTYPE; newrisk public.production_capability_risk_attestations%ROWTYPE;
BEGIN
 SELECT c.payload INTO context FROM public.production_capability_launch_bindings b
 JOIN public.production_capability_close_containment c USING(close_intent_id) WHERE b.grant_id=grant_key;
 IF context IS NULL OR public.production_capability_outage_hold_matches(context) IS DISTINCT FROM true THEN RETURN false; END IF;
 SELECT * INTO oldrisk FROM public.production_capability_risk_attestations WHERE risk_attestation_id=context->>'risk_id';
 SELECT * INTO newrisk FROM public.production_capability_risk_attestations WHERE risk_attestation_id=risk_key AND grant_id=grant_key;
 RETURN oldrisk.risk_attestation_id IS NOT NULL AND newrisk.risk_attestation_id IS NOT NULL
 AND newrisk.observed_at=oldrisk.observed_at
 AND (to_jsonb(newrisk)-ARRAY['risk_attestation_id','grant_id','lease_id','signature']) =
     (to_jsonb(oldrisk)-ARRAY['risk_attestation_id','grant_id','lease_id','signature'])
 AND oldrisk.observed_at BETWEEN clock_timestamp()-interval '60 seconds' AND clock_timestamp()
 AND EXISTS (SELECT 1 FROM public.production_capability_launch_bindings b
 JOIN public.production_capability_grants g USING(grant_id)
 JOIN public.production_capability_preconditions e ON e.proposal_idempotency_key=g.proposal_idempotency_key
 AND e.step_idempotency_key=g.step_idempotency_key AND e.owner_id=g.owner_id
 WHERE b.grant_id=grant_key AND e.evidence_id='absence:'||b.initial_proof_id::text
 AND e.completed_step_idempotency_keys=ARRAY[]::text[])

 AND EXISTS (SELECT 1 FROM public.production_capability_launch_absence WHERE grant_id=grant_key
             AND observed_at BETWEEN clock_timestamp()-interval '5 seconds' AND clock_timestamp());
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_risk_is_current(
  p_risk_attestation_id text, p_incident_id uuid, p_grant_id uuid,
  p_lease_id uuid, p_owner_id text, p_scope_digest text,
  p_source_intent_id text, p_operation text, p_scope jsonb
) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
  SELECT EXISTS (
    SELECT 1
      FROM public.production_capability_risk_attestations risk
      JOIN public.production_capability_leases lease
        ON lease.lease_id = risk.lease_id
       AND lease.grant_id = risk.grant_id
       AND lease.incident_id = risk.incident_id
       AND lease.owner_id = risk.owner_id
     WHERE risk.risk_attestation_id = p_risk_attestation_id
       AND risk.incident_id = p_incident_id
       AND risk.grant_id = p_grant_id
       AND risk.lease_id = p_lease_id
       AND risk.owner_id = p_owner_id
       AND risk.scope_digest = p_scope_digest
       AND public.production_capability_scope_is_canonical(p_scope)
       AND public.production_capability_scope_digest(p_scope) = p_scope_digest
       AND risk.source_intent_id IS NOT DISTINCT FROM p_source_intent_id
       AND risk.observed_at <= clock_timestamp()
       AND risk.observed_at >= clock_timestamp() - interval '60 seconds'
       -- Evidence must have been observed after this lease was acquired. A
       -- fresh wall-clock row from before the lease is not evidence for it.
       AND (risk.observed_at >= lease.acquired_at OR (p_operation='ninjatrader_launch' AND public.production_capability_launch_outage_current(p_grant_id,p_risk_attestation_id)))
       AND lease.lease_state = 'active'
       AND lease.expires_at > clock_timestamp()
       AND (p_operation <> 'ninjatrader_launch' OR public.production_capability_launch_outage_current(p_grant_id,p_risk_attestation_id))
       AND risk.firm_risk_approved
       AND risk.copier_coverage_confirmed
       AND risk.slippage_within_limit
       AND (risk.market_window_open OR p_operation IN ('broker_close_order','broker_flatten'))
       AND (p_operation NOT IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate') OR (risk.flatness_confirmed AND risk.working_orders_clear))
       AND (
         p_operation IN ('broker_place_order','broker_close_order','broker_flatten')
         AND risk.position_quantity IS NOT NULL
         AND risk.position_side IS NOT NULL
         AND EXISTS (
           SELECT 1
             FROM public.production_capability_execution_sources source
            WHERE source.source_intent_id = p_source_intent_id
              AND public.production_capability_source_matches_operation(p_source_intent_id, p_operation, p_scope)
              AND source.requested_action = p_operation
              AND source.canonical_contract = p_scope->>'instrument'
              AND source.source_account = p_scope->>'account_id'
              AND source.quantity = risk.position_quantity
              AND source.side = risk.position_side
              AND (p_operation = 'broker_close_order' AND source.order_id = p_scope->>'order_id'
                   OR p_operation IN ('broker_place_order','broker_flatten') AND p_scope->>'order_id' IS NULL)
         )
         OR
         p_operation NOT IN ('broker_place_order','broker_close_order','broker_flatten')
         AND risk.position_quantity IS NULL
         AND risk.position_side IS NULL
         AND p_source_intent_id IS NULL
       )
       AND risk.working_orders_clear = (risk.working_order_count = 0)
  )
$$;

REVOKE ALL ON TABLE public.production_capability_close_containment, public.production_capability_launch_absence, public.production_capability_launch_bindings FROM PUBLIC, ralph, ralph_production_capability, ralph_production_executor, ralph_production_observer;
REVOKE ALL ON FUNCTION public.production_capability_outage_signature(jsonb,text,text,bytea), public.production_capability_outage_hold_matches(jsonb), public.production_capability_publish_close_containment(jsonb,text,bytea), public.production_capability_publish_launch_absence(jsonb,text,bytea), public.production_capability_launch_outage_current(uuid,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.production_capability_publish_close_containment(jsonb,text,bytea), public.production_capability_publish_launch_absence(jsonb,text,bytea) TO ralph_production_observer;
COMMIT;
