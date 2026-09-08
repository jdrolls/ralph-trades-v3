-- #1616: bind every entry admission to the exact CrossTrade caller marker and
-- request.  Apply after migrate_2026-09-08_nt_maintenance_admission.sql.
\set ON_ERROR_STOP on
SET search_path TO public;
BEGIN;

-- One-time forward migration: refuse unrelated objects rather than adopting
-- their ownership, grants, columns or constraints. A failed attempt rolls back.
DO $guard$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_class WHERE oid=to_regclass('public.nt_entry_admissions')
                 AND relkind='r' AND pg_get_userbyid(relowner)=current_user)
     OR NOT EXISTS (SELECT 1 FROM pg_proc WHERE oid=to_regprocedure('public.nt_acquire_entry_admission(text,text,text)')
                    AND prosecdef AND pg_get_userbyid(proowner)=current_user) THEN
    RAISE EXCEPTION 'reviewed owned maintenance admission prerequisite required';
  END IF;
  IF to_regclass('public.nt_entry_lifecycle_receipts') IS NOT NULL
     OR to_regclass('public.nt_entry_admissions_custom_order_id') IS NOT NULL
     OR EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='public.nt_entry_admissions'::regclass
                AND NOT attisdropped AND attname IN ('account','canonical_contract','requested_action',
                    'requested_quantity','custom_order_id','lifecycle_evidence_digest'))
     OR EXISTS (SELECT 1 FROM pg_proc WHERE pronamespace='public'::regnamespace
                AND (proname='nt_record_entry_lifecycle_receipt'
                     OR proname='nt_acquire_entry_admission'
                        AND oid<>'public.nt_acquire_entry_admission(text,text,text)'::regprocedure)) THEN
    RAISE EXCEPTION 'preexisting lifecycle objects require inspection; refusing adoption or rerun';
  END IF;
END $guard$;

ALTER TABLE public.nt_entry_admissions
  ADD COLUMN account text,
  ADD COLUMN canonical_contract text,
  ADD COLUMN requested_action text,
  ADD COLUMN requested_quantity integer,
  ADD COLUMN custom_order_id text,
  ADD COLUMN lifecycle_evidence_digest text;

-- This is a forward-only migration. An open row created by the retired
-- adapter has no trustworthy request identity and cannot be reconciled safely.
-- Refuse installation so an operator can disposition it before any producer
-- starts; never purge it or fabricate lifecycle proof.
DO $$
BEGIN
  IF EXISTS (
    SELECT 1
      FROM public.nt_entry_admissions
     WHERE state = 'open'
       AND (NULLIF(btrim(account), '') IS NULL
            OR NULLIF(btrim(canonical_contract), '') IS NULL
            OR NULLIF(btrim(requested_action), '') IS NULL
            OR requested_quantity IS NULL OR requested_quantity <= 0
            OR NULLIF(btrim(custom_order_id), '') IS NULL)
  ) THEN
    RAISE EXCEPTION
      'open legacy NT admissions require operator disposition before lifecycle migration'
      USING ERRCODE = '55000';
  END IF;
END $$;

CREATE UNIQUE INDEX nt_entry_admissions_custom_order_id
  ON public.nt_entry_admissions(host, custom_order_id)
  WHERE custom_order_id IS NOT NULL;

CREATE TABLE public.nt_entry_lifecycle_receipts (
  receipt_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  dispatch_id text NOT NULL REFERENCES public.nt_entry_admissions(dispatch_id),
  account text NOT NULL,
  custom_order_id text NOT NULL,
  native_order_id text NOT NULL,
  canonical_contract text NOT NULL,
  action text NOT NULL CHECK (action IN ('Buy', 'Sell')),
  quantity integer NOT NULL CHECK (quantity > 0),
  terminal_state text NOT NULL CHECK (terminal_state IN ('Filled', 'Cancelled', 'Canceled', 'Rejected', 'Expired')),
  observed_at timestamptz NOT NULL,
  payload_digest text NOT NULL CHECK (payload_digest LIKE 'sha256:%'),
  payload jsonb NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (dispatch_id, payload_digest)
);

REVOKE ALL ON public.nt_entry_lifecycle_receipts FROM PUBLIC, ralph, ralph_nt_entry_producer, ralph_nt_evidence_reconciler;
GRANT SELECT ON public.nt_entry_admissions TO ralph_nt_evidence_reconciler;

CREATE FUNCTION public.nt_acquire_entry_admission(
  p_host text, p_producer_id text, p_dispatch_id text, p_account text,
  p_contract text, p_action text, p_quantity integer, p_custom_order_id text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE existing_state text;
BEGIN
  PERFORM public.nt_require_role('ralph_nt_entry_producer');
  IF p_host IS NULL OR p_host = '' OR p_producer_id IS NULL OR p_producer_id = ''
     OR p_dispatch_id IS NULL OR p_dispatch_id = '' OR p_account IS NULL OR p_account = ''
     OR p_contract IS NULL OR p_contract = '' OR p_action IS NULL OR p_action NOT IN ('Buy', 'Sell')
     OR p_quantity IS NULL OR p_quantity <= 0 OR p_custom_order_id IS NULL
     OR p_custom_order_id = '' OR p_custom_order_id ~ '[;=[:space:]]' THEN
    RAISE EXCEPTION 'malformed entry admission context' USING ERRCODE = '22023';
  END IF;
  PERFORM public.nt_host_lock(p_host);
  IF NOT EXISTS (SELECT 1 FROM public.nt_entry_producers WHERE host = p_host AND producer_id = p_producer_id AND producer_role = session_user) THEN
    RAISE EXCEPTION 'producer is not registered for host' USING ERRCODE = '42501';
  END IF;
  SELECT state INTO existing_state FROM public.nt_maintenance_holds WHERE host = p_host AND state <> 'released';
  IF existing_state IS NOT NULL THEN RETURN false; END IF;
  INSERT INTO public.nt_entry_admissions(dispatch_id, host, producer_id, account, canonical_contract, requested_action, requested_quantity, custom_order_id)
    VALUES (p_dispatch_id, p_host, p_producer_id, p_account, p_contract, p_action, p_quantity, p_custom_order_id);
  RETURN true;
EXCEPTION WHEN unique_violation THEN
  RAISE EXCEPTION 'dispatch_id or custom_order_id already used' USING ERRCODE = '23505';
END $$;

CREATE FUNCTION public.nt_record_entry_lifecycle_receipt(
  p_dispatch_id text, p_account text, p_custom_order_id text, p_native_order_id text,
  p_contract text, p_action text, p_quantity integer, p_terminal_state text,
  p_observed_at timestamptz, p_payload jsonb
) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE rid uuid;
DECLARE admission_host text;
DECLARE terminal_event jsonb;
DECLARE latest_epoch numeric;
DECLARE admitted_time timestamptz;
BEGIN
  PERFORM public.nt_require_role('ralph_nt_evidence_reconciler');
  SELECT host, admitted_at INTO admission_host, admitted_time FROM public.nt_entry_admissions WHERE dispatch_id = p_dispatch_id;
  IF admission_host IS NULL THEN
    RAISE EXCEPTION 'admission does not exist' USING ERRCODE = '22023';
  END IF;
  PERFORM public.nt_host_lock(admission_host);
  IF p_payload IS NULL OR jsonb_typeof(p_payload) IS DISTINCT FROM 'object'
     OR p_payload->'success' IS DISTINCT FROM 'true'::jsonb
     OR jsonb_typeof(p_payload->'events') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'malformed lifecycle payload' USING ERRCODE = '22023';
  END IF;
  IF jsonb_typeof(p_payload->'count') IS DISTINCT FROM 'number'
     OR (p_payload->>'count')::numeric IS DISTINCT FROM jsonb_array_length(p_payload->'events')::numeric
     OR jsonb_array_length(p_payload->'events') NOT BETWEEN 1 AND 199 THEN
    RAISE EXCEPTION 'incomplete lifecycle payload' USING ERRCODE = '22023';
  END IF;
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(p_payload->'events') e
             WHERE e->>'source' = 'order_update'
             AND (jsonb_typeof(e->'epoch') IS DISTINCT FROM 'number')) THEN
    RAISE EXCEPTION 'invalid lifecycle ordering' USING ERRCODE = '22023';
  END IF;
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(p_payload->'events') e
             WHERE e->>'source' = 'order_update' AND (e->>'epoch')::numeric <= 0) THEN
    RAISE EXCEPTION 'invalid lifecycle ordering' USING ERRCODE = '22023';
  END IF;
  SELECT max((e->>'epoch')::numeric) INTO latest_epoch
    FROM jsonb_array_elements(p_payload->'events') e WHERE e->>'source' = 'order_update';
  IF latest_epoch IS NULL OR latest_epoch < extract(epoch FROM admitted_time) * 1000 OR (SELECT count(*) FROM jsonb_array_elements(p_payload->'events') e
       WHERE e->>'source' = 'order_update' AND (e->>'epoch')::numeric = latest_epoch) <> 1 THEN
    RAISE EXCEPTION 'ambiguous lifecycle ordering' USING ERRCODE = '22023';
  END IF;
  SELECT e INTO terminal_event FROM jsonb_array_elements(p_payload->'events') e
    WHERE e->>'source' = 'order_update' AND (e->>'epoch')::numeric = latest_epoch;
  IF p_account IS NULL OR p_account = '' OR p_custom_order_id IS NULL OR p_custom_order_id = ''
     OR p_native_order_id IS NULL OR p_native_order_id = '' OR p_native_order_id = p_custom_order_id
     OR p_contract IS NULL OR p_contract = '' OR p_action IS NULL OR p_action NOT IN ('Buy', 'Sell')
     OR p_quantity IS NULL OR p_quantity <= 0
     OR p_payload->>'account' IS DISTINCT FROM p_account
     OR p_payload->>'originalOrderId' IS DISTINCT FROM p_custom_order_id
     OR p_payload->>'orderId' IS DISTINCT FROM p_native_order_id
     OR terminal_event->>'account' IS DISTINCT FROM p_account
     OR terminal_event->>'originalOrderId' IS DISTINCT FROM p_custom_order_id
     OR terminal_event->>'orderId' IS DISTINCT FROM p_native_order_id
     OR terminal_event->>'instrument' IS DISTINCT FROM p_contract
     OR lower(terminal_event->>'orderAction') IS DISTINCT FROM lower(p_action)
     OR terminal_event->'quantity' IS DISTINCT FROM to_jsonb(p_quantity)
     OR terminal_event->>'orderState' IS DISTINCT FROM p_terminal_state
     OR p_terminal_state IS NULL OR p_terminal_state NOT IN ('Filled', 'Cancelled', 'Canceled', 'Rejected', 'Expired')
     OR (p_terminal_state = 'Filled' AND terminal_event->'filled' IS DISTINCT FROM to_jsonb(p_quantity))
     OR p_observed_at IS NULL OR p_observed_at > clock_timestamp()
     OR latest_epoch > extract(epoch FROM p_observed_at) * 1000
     OR p_observed_at < clock_timestamp() - interval '10 seconds' THEN
    RAISE EXCEPTION 'stale or malformed lifecycle receipt' USING ERRCODE = '22023';
  END IF;
  INSERT INTO public.nt_entry_lifecycle_receipts(dispatch_id, account, custom_order_id, native_order_id,
      canonical_contract, action, quantity, terminal_state, observed_at, payload_digest, payload)
    SELECT p_dispatch_id, p_account, p_custom_order_id, p_native_order_id, p_contract, p_action,
      p_quantity, p_terminal_state, p_observed_at,
      'sha256:' || encode(pg_catalog.sha256(convert_to(p_payload::text, 'UTF8')), 'hex'), p_payload
    WHERE EXISTS (SELECT 1 FROM public.nt_entry_admissions a WHERE a.dispatch_id = p_dispatch_id
      AND a.state = 'open' AND a.account = p_account AND a.custom_order_id = p_custom_order_id
      AND a.canonical_contract = p_contract AND a.requested_action = p_action
      AND a.requested_quantity = p_quantity)
    ON CONFLICT (dispatch_id, payload_digest) DO NOTHING
    RETURNING receipt_id INTO rid;
  IF rid IS NULL THEN
    SELECT receipt_id INTO rid FROM public.nt_entry_lifecycle_receipts
      WHERE dispatch_id = p_dispatch_id
        AND payload_digest = 'sha256:' || encode(pg_catalog.sha256(convert_to(p_payload::text, 'UTF8')), 'hex');
    IF rid IS NULL THEN RAISE EXCEPTION 'lifecycle receipt does not match open admission' USING ERRCODE = '22023'; END IF;
  END IF;
  UPDATE public.nt_entry_admissions SET state='resolved', outcome = CASE WHEN p_terminal_state = 'Filled' THEN 'confirmed' ELSE 'cancelled' END,
      resolved_at = clock_timestamp(), evidence_id = 'lifecycle:' || rid::text,
      lifecycle_evidence_digest = 'sha256:' || encode(pg_catalog.sha256(convert_to(p_payload::text, 'UTF8')), 'hex')
    WHERE dispatch_id = p_dispatch_id AND state = 'open';
  RETURN rid;
END $$;

REVOKE EXECUTE ON FUNCTION public.nt_acquire_entry_admission(text,text,text) FROM PUBLIC, ralph_nt_entry_producer;
REVOKE EXECUTE ON FUNCTION public.nt_reconcile_entry_admission(text,text,text) FROM PUBLIC, ralph_nt_evidence_reconciler;
REVOKE EXECUTE ON FUNCTION public.nt_acquire_entry_admission(text,text,text,text,text,text,integer,text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION public.nt_record_entry_lifecycle_receipt(text,text,text,text,text,text,integer,text,timestamptz,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.nt_acquire_entry_admission(text,text,text,text,text,text,integer,text) TO ralph_nt_entry_producer;
GRANT EXECUTE ON FUNCTION public.nt_record_entry_lifecycle_receipt(text,text,text,text,text,text,integer,text,timestamptz,jsonb) TO ralph_nt_evidence_reconciler;

COMMIT;
