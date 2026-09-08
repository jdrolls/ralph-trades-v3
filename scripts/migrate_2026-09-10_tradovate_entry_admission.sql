-- #1616 F1: typed provider admission and independently read native single-order
-- evidence. Run after nt_entry_lifecycle_correlation. No provider proof is seeded.
\set ON_ERROR_STOP on
BEGIN;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_class WHERE oid=to_regclass('public.nt_entry_admissions')
                 AND relkind='r' AND pg_get_userbyid(relowner)=current_user)
     OR NOT EXISTS (SELECT 1 FROM pg_proc WHERE oid=to_regprocedure('public.nt_acquire_entry_admission(text,text,text,text,text,text,integer,text)')
                    AND prosecdef AND pg_get_userbyid(proowner)=current_user)
     OR NOT EXISTS (SELECT 1 FROM pg_class WHERE oid=to_regclass('public.nt_entry_lifecycle_receipts')
                    AND relkind='r' AND pg_get_userbyid(relowner)=current_user) THEN
    RAISE EXCEPTION 'owned lifecycle admission prerequisite required';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='public.nt_entry_admissions'::regclass
             AND NOT attisdropped AND attname IN ('provider','native_account_id','native_contract_id','entry_kind'))
     OR to_regclass('public.nt_tradovate_entry_receipts') IS NOT NULL
     OR EXISTS (SELECT 1 FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname IN
         ('nt_acquire_tradovate_entry_admission','nt_record_tradovate_entry_receipt','nt_provider_evidence_guard')) THEN
    RAISE EXCEPTION 'preexisting provider objects require inspection; refusing adoption or rerun';
  END IF;
END $$;
ALTER TABLE public.nt_entry_admissions
  ADD COLUMN provider text NOT NULL DEFAULT 'crosstrade' CHECK(provider IN ('crosstrade','tradovate')),
  ADD COLUMN native_account_id bigint,
  ADD COLUMN native_contract_id bigint,
  ADD COLUMN entry_kind text,
  ADD CONSTRAINT nt_entry_provider_identity CHECK (
    (provider='crosstrade' AND native_account_id IS NULL AND native_contract_id IS NULL AND entry_kind IS NULL)
    OR (provider='tradovate' AND native_account_id IS NOT NULL AND native_account_id>0
        AND native_contract_id IS NOT NULL AND native_contract_id>0 AND entry_kind IS NOT NULL
        AND entry_kind IN ('single','bracket')));
CREATE TABLE public.nt_tradovate_entry_receipts (
  receipt_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  dispatch_id text NOT NULL UNIQUE REFERENCES public.nt_entry_admissions(dispatch_id),
  native_order_id bigint NOT NULL UNIQUE CHECK(native_order_id>0),
  observed_at timestamptz NOT NULL,
  payload jsonb NOT NULL,
  payload_digest text NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
REVOKE ALL ON public.nt_tradovate_entry_receipts FROM PUBLIC, ralph, ralph_nt_entry_producer, ralph_nt_evidence_reconciler;

-- Prevent existing CrossTrade or producer completion APIs from resolving a
-- Tradovate admission. Existing CrossTrade receipt semantics remain untouched.
CREATE FUNCTION public.nt_provider_evidence_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
  IF TG_TABLE_NAME='nt_entry_lifecycle_receipts' THEN
    IF NOT EXISTS (SELECT 1 FROM public.nt_entry_admissions WHERE dispatch_id=NEW.dispatch_id AND provider='crosstrade') THEN
      RAISE EXCEPTION 'CrossTrade evidence cannot resolve another provider';
    END IF;
  ELSIF TG_TABLE_NAME='nt_tradovate_entry_receipts' THEN
    RAISE EXCEPTION 'provider receipts are append only';
  ELSE
    IF (NEW.provider,NEW.native_account_id,NEW.native_contract_id,NEW.entry_kind,
        NEW.account,NEW.canonical_contract,NEW.requested_action,NEW.requested_quantity,NEW.custom_order_id,
        NEW.host,NEW.producer_id,NEW.dispatch_id,NEW.admitted_at)
       IS DISTINCT FROM
       (OLD.provider,OLD.native_account_id,OLD.native_contract_id,OLD.entry_kind,
        OLD.account,OLD.canonical_contract,OLD.requested_action,OLD.requested_quantity,OLD.custom_order_id,
        OLD.host,OLD.producer_id,OLD.dispatch_id,OLD.admitted_at) THEN
      RAISE EXCEPTION 'admission identity is immutable';
    END IF;
    IF NEW.provider='tradovate' AND NEW.state='resolved' AND NOT EXISTS (
      SELECT 1 FROM public.nt_tradovate_entry_receipts r WHERE r.dispatch_id=NEW.dispatch_id
       AND NEW.evidence_id='tradovate:'||r.receipt_id::text AND NEW.lifecycle_evidence_digest=r.payload_digest) THEN
      RAISE EXCEPTION 'Tradovate completion requires its native receipt';
    END IF;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER nt_ct_provider_guard BEFORE INSERT ON public.nt_entry_lifecycle_receipts
  FOR EACH ROW EXECUTE FUNCTION public.nt_provider_evidence_guard();
CREATE TRIGGER nt_admission_provider_guard BEFORE UPDATE ON public.nt_entry_admissions
  FOR EACH ROW EXECUTE FUNCTION public.nt_provider_evidence_guard();
CREATE TRIGGER nt_tv_receipt_append_only BEFORE UPDATE OR DELETE ON public.nt_tradovate_entry_receipts
  FOR EACH ROW EXECUTE FUNCTION public.nt_provider_evidence_guard();

CREATE TRIGGER nt_tv_receipt_no_truncate BEFORE TRUNCATE ON public.nt_tradovate_entry_receipts
  FOR EACH STATEMENT EXECUTE FUNCTION public.nt_provider_evidence_guard();

CREATE FUNCTION public.nt_acquire_tradovate_entry_admission(
  p_host text,p_producer text,p_dispatch text,p_account text,p_contract text,p_action text,
  p_quantity integer,p_marker text,p_account_id bigint,p_contract_id bigint,p_kind text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
  PERFORM public.nt_require_role('ralph_nt_entry_producer');
  IF p_host IS NULL OR p_host='' OR p_producer IS NULL OR p_producer=''
     OR p_dispatch IS NULL OR p_dispatch='' OR p_account IS NULL OR p_account=''
     OR p_contract IS NULL OR p_contract='' OR p_action IS NULL OR p_action NOT IN ('Buy','Sell')
     OR p_quantity IS NULL OR p_quantity<=0 OR p_marker IS NULL OR p_marker=''
     OR length(p_marker)>64 OR p_marker ~ '[;=[:space:]]'
     OR p_account_id IS NULL OR p_account_id<=0 OR p_contract_id IS NULL OR p_contract_id<=0
     OR p_kind IS NULL OR p_kind NOT IN ('single','bracket') THEN
    RAISE EXCEPTION 'malformed Tradovate admission' USING ERRCODE='22023';
  END IF;
  PERFORM public.nt_host_lock(p_host);
  IF NOT EXISTS (SELECT 1 FROM public.nt_entry_producers WHERE host=p_host
                 AND producer_id=p_producer AND producer_role=session_user) THEN
    RAISE EXCEPTION 'producer is not registered for host' USING ERRCODE='42501';
  END IF;
  IF EXISTS(SELECT 1 FROM public.nt_maintenance_holds WHERE host=p_host AND state<>'released') THEN RETURN false; END IF;
  INSERT INTO public.nt_entry_admissions(dispatch_id,host,producer_id,account,canonical_contract,
    requested_action,requested_quantity,custom_order_id,provider,native_account_id,native_contract_id,entry_kind)
  VALUES(p_dispatch,p_host,p_producer,p_account,p_contract,p_action,p_quantity,p_marker,'tradovate',p_account_id,p_contract_id,p_kind);
  RETURN true;
END $$;

-- The reconciler fetches exact documented entities itself. SQL independently
-- checks the same relationships. Strategy UUID/link interpretation is not yet
-- proven against an actual provider response, so bracket evidence is refused.
CREATE FUNCTION public.nt_record_tradovate_entry_receipt(p_dispatch text,p_observed timestamptz,p_payload jsonb)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE a public.nt_entry_admissions%ROWTYPE; c jsonb; o jsonb; v jsonb; e jsonb;
        rid uuid; digest text; oid bigint; latest timestamptz;
BEGIN
  PERFORM public.nt_require_role('ralph_nt_evidence_reconciler');
  SELECT * INTO a FROM public.nt_entry_admissions WHERE dispatch_id=p_dispatch;
  IF NOT FOUND THEN RAISE EXCEPTION 'admission not found'; END IF;
  PERFORM public.nt_host_lock(a.host);
  SELECT * INTO a FROM public.nt_entry_admissions WHERE dispatch_id=p_dispatch FOR UPDATE;
  IF a.provider<>'tradovate' OR a.entry_kind<>'single' THEN RAISE EXCEPTION 'unsupported native evidence kind'; END IF;
  IF p_observed IS NULL OR p_observed>clock_timestamp() OR p_observed<clock_timestamp()-interval '10 seconds'
     OR jsonb_typeof(p_payload) IS DISTINCT FROM 'object' OR octet_length(p_payload::text)>262144
     OR (SELECT array_agg(k ORDER BY k) FROM jsonb_object_keys(p_payload) k)
         IS DISTINCT FROM ARRAY['command','order','reports','version']::text[] THEN
    RAISE EXCEPTION 'stale or malformed native evidence';
  END IF;
  c:=p_payload->'command'; o:=p_payload->'order'; v:=p_payload->'version';
  IF jsonb_typeof(c) IS DISTINCT FROM 'object' OR jsonb_typeof(o) IS DISTINCT FROM 'object'
     OR jsonb_typeof(v) IS DISTINCT FROM 'object' OR jsonb_typeof(p_payload->'reports') IS DISTINCT FROM 'array'
     OR jsonb_array_length(p_payload->'reports') NOT BETWEEN 1 AND 199 THEN
    RAISE EXCEPTION 'incomplete native evidence';
  END IF;
  oid:=(o->>'id')::bigint;
  IF oid IS NULL OR oid<=0 OR o->'id' IS DISTINCT FROM to_jsonb(oid)
     OR v->'id' IS NULL OR jsonb_typeof(v->'id') IS DISTINCT FROM 'number' OR (v->>'id')::bigint<=0
     OR v->'id' IS DISTINCT FROM to_jsonb((v->>'id')::bigint)
     OR c->'id' IS DISTINCT FROM to_jsonb((c->>'id')::bigint)
     OR c->>'clOrdId' IS DISTINCT FROM a.custom_order_id
     OR c->>'commandType' IS DISTINCT FROM 'New'
     OR jsonb_typeof(c->'id') IS DISTINCT FROM 'number' OR (c->>'id')::bigint<=0
     OR c->'orderId' IS DISTINCT FROM to_jsonb(oid) OR v->'orderId' IS DISTINCT FROM to_jsonb(oid)
     OR v->'orderQty' IS DISTINCT FROM to_jsonb(a.requested_quantity)
     OR o->'accountId' IS DISTINCT FROM to_jsonb(a.native_account_id)
     OR o->'contractId' IS DISTINCT FROM to_jsonb(a.native_contract_id)
     OR o->>'action' IS DISTINCT FROM a.requested_action
     OR c->>'timestamp' !~ '(Z|[+-][0-9]{2}:[0-9]{2})$'
     OR o->>'timestamp' !~ '(Z|[+-][0-9]{2}:[0-9]{2})$'
     OR (c->>'timestamp')::timestamptz IS NULL OR (c->>'timestamp')::timestamptz<a.admitted_at
     OR (c->>'timestamp')::timestamptz>p_observed
     OR (o->>'timestamp')::timestamptz IS NULL OR (o->>'timestamp')::timestamptz<a.admitted_at
     OR (o->>'timestamp')::timestamptz>p_observed
     OR o->>'ordStatus' IS NULL OR o->>'ordStatus' NOT IN ('Filled','Canceled','Rejected','Expired') THEN
    RAISE EXCEPTION 'native request identity mismatch';
  END IF;
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(p_payload->'reports') r WHERE
       r->'commandId' IS DISTINCT FROM c->'id' OR r->'orderId' IS DISTINCT FROM to_jsonb(oid)
       OR r->'accountId' IS DISTINCT FROM to_jsonb(a.native_account_id)
       OR r->'contractId' IS DISTINCT FROM to_jsonb(a.native_contract_id)
       OR r->>'action' IS DISTINCT FROM a.requested_action
       OR r->>'timestamp' IS NULL OR r->>'timestamp' !~ '(Z|[+-][0-9]{2}:[0-9]{2})$' OR (r->>'timestamp')::timestamptz<a.admitted_at
       OR (r->>'timestamp')::timestamptz>p_observed) THEN
    RAISE EXCEPTION 'unbound execution reports';
  END IF;
  SELECT max((r->>'timestamp')::timestamptz) INTO latest FROM jsonb_array_elements(p_payload->'reports') r;
  IF (SELECT count(*) FROM jsonb_array_elements(p_payload->'reports') r WHERE (r->>'timestamp')::timestamptz=latest)<>1 THEN
    RAISE EXCEPTION 'ambiguous report ordering';
  END IF;
  SELECT r INTO e FROM jsonb_array_elements(p_payload->'reports') r WHERE (r->>'timestamp')::timestamptz=latest;
  IF e->>'ordStatus' IS DISTINCT FROM o->>'ordStatus'
     OR (o->>'ordStatus'='Filled' AND e->'cumQty' IS DISTINCT FROM to_jsonb(a.requested_quantity)) THEN
    RAISE EXCEPTION 'terminal native order not proven';
  END IF;
  digest:='sha256:'||encode(pg_catalog.sha256(convert_to(p_payload::text,'UTF8')),'hex');
  SELECT receipt_id INTO rid FROM public.nt_tradovate_entry_receipts WHERE dispatch_id=p_dispatch AND payload_digest=digest;
  IF rid IS NOT NULL THEN RETURN rid; END IF;
  IF a.state<>'open' THEN RAISE EXCEPTION 'admission is already resolved'; END IF;
  INSERT INTO public.nt_tradovate_entry_receipts(dispatch_id,native_order_id,observed_at,payload,payload_digest)
    VALUES(p_dispatch,oid,p_observed,p_payload,digest) RETURNING receipt_id INTO rid;
  UPDATE public.nt_entry_admissions SET state='resolved',
    outcome=CASE WHEN o->>'ordStatus'='Filled' THEN 'confirmed' ELSE 'cancelled' END,
    resolved_at=clock_timestamp(),evidence_id='tradovate:'||rid::text,lifecycle_evidence_digest=digest WHERE dispatch_id=p_dispatch;
  RETURN rid;
END $$;
REVOKE ALL ON FUNCTION public.nt_provider_evidence_guard() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.nt_acquire_tradovate_entry_admission(text,text,text,text,text,text,integer,text,bigint,bigint,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.nt_record_tradovate_entry_receipt(text,timestamptz,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.nt_acquire_tradovate_entry_admission(text,text,text,text,text,text,integer,text,bigint,bigint,text) TO ralph_nt_entry_producer;
GRANT EXECUTE ON FUNCTION public.nt_record_tradovate_entry_receipt(text,timestamptz,jsonb) TO ralph_nt_evidence_reconciler;
COMMIT;
