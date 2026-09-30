-- Close the #1617 observer-key revocation race for transactions using the
-- durable copier execution fence. No data or key material is seeded here.
--
-- cat scripts/migrate_2026-09-30_1617_observation_key_execution_lock.sql | \
--   sudo -n -u postgres psql -X -v ON_ERROR_STOP=1 \
--   -v expected_database=ralph -U postgres -d ralph -f -

\set ON_ERROR_STOP on
\if :{?expected_database}
SELECT current_database() = :'expected_database' AS observer_key_lock_database_matches \gset observer_key_lock_probe_
\if :observer_key_lock_probe_observer_key_lock_database_matches
\else
\echo 'wrong database for copier observer-key execution lock migration'
DO $$ BEGIN RAISE EXCEPTION 'wrong database for copier observer-key execution lock migration'; END $$;
\endif
\else
\echo 'expected_database is mandatory for copier observer-key execution lock migration'
DO $$ BEGIN RAISE EXCEPTION 'expected_database is mandatory for copier observer-key execution lock migration'; END $$;
\endif

DO $$
BEGIN
  IF current_user <> (SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database())
     OR session_user <> current_user THEN
    RAISE EXCEPTION 'copier observer-key execution lock migration requires the database owner session';
  END IF;
END $$;

BEGIN;

-- CREATE OR REPLACE preserves the existing function owner and ACL. Keep all
-- authorization and claim predicates unchanged; the only behavioral addition
-- is a FOR SHARE lock on the exact active key, after the observation claim and
-- observation locks. Key deactivation therefore waits until the surrounding
-- execution_fence transaction commits or rolls back.
CREATE OR REPLACE FUNCTION public.production_capability_revalidate_copier_execution(
  p_durable_intent_id uuid, p_execution_claim_id uuid, p_owner_id text,
  p_observation_id text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  g public.production_capability_grants%ROWTYPE;
  l public.production_capability_leases%ROWTYPE;
  i public.production_capability_intents%ROWTYPE;
  o public.production_capability_copier_observations%ROWTYPE;
  c public.production_capability_copier_observation_claims%ROWTYPE;
  key_active boolean;
  key_observer_id text;
  key_observer_host text;
  key_observer_session_id text;
  key_observation_source text;
  killed boolean;
  now_at timestamptz;
BEGIN
  IF NOT (session_user = current_user
          OR pg_has_role(session_user, 'ralph_production_capability', 'member'))
     OR p_durable_intent_id IS NULL OR p_execution_claim_id IS NULL
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'
     OR p_observation_id IS NULL THEN RETURN false; END IF;
  -- Preserve the original global lock order and re-sample time after waits.
  SELECT is_active INTO killed FROM public.production_capability_kill_switch WHERE singleton FOR UPDATE;
  now_at := clock_timestamp();
  IF NOT FOUND OR killed IS DISTINCT FROM false THEN RETURN false; END IF;
  SELECT * INTO i FROM public.production_capability_intents WHERE intent_id = p_durable_intent_id;
  IF NOT FOUND THEN RETURN false; END IF;
  SELECT * INTO g FROM public.production_capability_grants WHERE grant_id = i.grant_id FOR SHARE;
  now_at := clock_timestamp();
  IF NOT FOUND OR g.grant_state IS DISTINCT FROM 'active'
     OR g.expires_at IS NULL OR g.expires_at <= now_at
     OR g.incident_id IS DISTINCT FROM i.incident_id OR g.owner_id IS DISTINCT FROM p_owner_id
     OR g.operation IS DISTINCT FROM 'copier_repair' OR g.scope_digest IS DISTINCT FROM i.scope_digest
     OR public.production_capability_scope_matches_operation(g.operation, g.scope) IS NOT TRUE
     OR g.source_intent_id IS DISTINCT FROM i.source_intent_id THEN RETURN false; END IF;
  SELECT * INTO l FROM public.production_capability_leases WHERE lease_id = i.lease_id FOR SHARE;
  now_at := clock_timestamp();
  IF NOT FOUND OR l.grant_id IS DISTINCT FROM g.grant_id OR l.incident_id IS DISTINCT FROM g.incident_id
     OR l.owner_id IS DISTINCT FROM p_owner_id OR l.lease_state IS DISTINCT FROM 'active'
     OR l.expires_at IS NULL OR l.expires_at <= now_at THEN RETURN false; END IF;
  SELECT * INTO i FROM public.production_capability_intents WHERE intent_id = p_durable_intent_id FOR SHARE;
  IF NOT FOUND THEN RETURN false; END IF;
  IF i.grant_id IS DISTINCT FROM g.grant_id OR i.lease_id IS DISTINCT FROM l.lease_id
     OR i.incident_id IS DISTINCT FROM g.incident_id
     OR i.owner_id IS DISTINCT FROM p_owner_id
     OR i.scope_digest IS DISTINCT FROM g.scope_digest
     OR i.source_intent_id IS DISTINCT FROM g.source_intent_id
     OR i.scope->>'copier_id' IS NULL
     OR i.execution_state IS DISTINCT FROM 'claimed' OR i.execution_claim_id IS DISTINCT FROM p_execution_claim_id
     OR i.execution_claim_owner IS DISTINCT FROM p_owner_id
     OR i.operation IS DISTINCT FROM 'copier_repair'
     OR EXISTS (SELECT 1 FROM public.production_capability_receipts WHERE intent_id = i.intent_id)
     OR NOT EXISTS (SELECT 1 FROM public.production_capability_receipt_outbox WHERE intent_id = i.intent_id)
     OR COALESCE(public.production_capability_risk_is_current(
          i.risk_attestation_id, g.incident_id, g.grant_id, l.lease_id,
          p_owner_id, g.scope_digest, i.source_intent_id, g.operation, g.scope), false) IS NOT TRUE
     THEN RETURN false; END IF;
  SELECT * INTO c FROM public.production_capability_copier_observation_claims
   WHERE observation_id = p_observation_id FOR SHARE;
  IF NOT FOUND OR c.durable_intent_id IS DISTINCT FROM i.intent_id
     OR c.execution_claim_id IS DISTINCT FROM p_execution_claim_id
     OR c.owner_id IS DISTINCT FROM p_owner_id
     OR c.copier_id IS DISTINCT FROM i.scope->>'copier_id' THEN RETURN false; END IF;
  SELECT * INTO o FROM public.production_capability_copier_observations
   WHERE observation_id = p_observation_id FOR SHARE;
  now_at := clock_timestamp();
  IF NOT FOUND OR o.durable_intent_id IS DISTINCT FROM i.intent_id
     OR o.copier_id IS DISTINCT FROM i.scope->>'copier_id'
     OR o.observation_source IS DISTINCT FROM 'windows_uia'
     OR o.observed_at IS NULL OR o.observed_at > now_at OR o.observed_at < now_at - interval '10 seconds'
     THEN RETURN false; END IF;
  SELECT k.active, k.observer_id, k.observer_host, k.observer_session_id, k.observation_source
    INTO key_active, key_observer_id, key_observer_host, key_observer_session_id, key_observation_source
    FROM public.production_capability_copier_observer_keys k
   WHERE k.key_id = o.observer_key_id FOR SHARE;
  IF NOT FOUND OR key_active IS DISTINCT FROM true
     OR key_observer_id IS DISTINCT FROM o.observer_id
     OR key_observer_host IS DISTINCT FROM o.observer_host
     OR key_observer_session_id IS DISTINCT FROM o.observer_session_id
     OR key_observation_source IS DISTINCT FROM o.observation_source THEN RETURN false; END IF;
  -- The observer-key row may have waited behind an administrator's key
  -- rotation. Recheck every wall-clock predicate after that final lock wait;
  -- the values read above remain protected by their already-held row locks.
  now_at := clock_timestamp();
  IF g.expires_at IS NULL OR g.expires_at <= now_at
     OR l.expires_at IS NULL OR l.expires_at <= now_at
     OR o.observed_at IS NULL OR o.observed_at > now_at
     OR o.observed_at < now_at - interval '10 seconds'
     OR COALESCE(public.production_capability_risk_is_current(
          i.risk_attestation_id, g.incident_id, g.grant_id, l.lease_id,
          p_owner_id, g.scope_digest, i.source_intent_id, g.operation, g.scope), false) IS NOT TRUE
     THEN RETURN false; END IF;
  RETURN true;
END $$;

COMMIT;
