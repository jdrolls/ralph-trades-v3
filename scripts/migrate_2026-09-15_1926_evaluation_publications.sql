-- #1926: immutable, closed evaluation-selection publications.
-- Evaluation publications coexist with the active PA epoch. They are not
-- prepared/activated economic epochs and therefore never retire PA evidence.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = public;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS public.evaluation_publications (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    epoch_id BIGINT NOT NULL UNIQUE REFERENCES public.economic_model_epochs(id),
    published_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    inventory JSONB NOT NULL,
    inventory_hash TEXT NOT NULL,
    declared_candidate_count INTEGER NOT NULL,
    economic_context TEXT NOT NULL,
    platform TEXT NOT NULL,
    fee_context JSONB NOT NULL DEFAULT '{}'::JSONB,
    status TEXT NOT NULL DEFAULT 'closed',
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT evaluation_publications_inventory_array CHECK (jsonb_typeof(inventory) = 'array'),
    CONSTRAINT evaluation_publications_hash_present CHECK (inventory_hash ~ '^[a-f0-9]{64}$'),
    CONSTRAINT evaluation_publications_count_positive CHECK (declared_candidate_count > 0),
    CONSTRAINT evaluation_publications_context_known CHECK (economic_context IN ('new_purchase','purchased_untouched')),
    CONSTRAINT evaluation_publications_status_closed CHECK (status = 'closed'),
    CONSTRAINT evaluation_publications_fee_object CHECK (jsonb_typeof(fee_context) = 'object')
);

CREATE OR REPLACE FUNCTION public.guard_1926_evaluation_publication()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION '#1926 evaluation publications are append-only' USING ERRCODE = '55006';
    END IF;
    IF NEW.published_at < clock_timestamp() - INTERVAL '1 second' THEN
        -- Historical backfills are allowed; the timestamp is still immutable.
        NULL;
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS evaluation_publications_append_only ON public.evaluation_publications;
CREATE TRIGGER evaluation_publications_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON public.evaluation_publications
FOR EACH STATEMENT EXECUTE FUNCTION public.guard_1926_evaluation_publication();

CREATE OR REPLACE FUNCTION public.guard_1926_evaluation_row_after_close()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
  PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1926-evaluation-publication', 0));
  IF EXISTS (SELECT 1 FROM public.evaluation_publications p WHERE p.epoch_id = NEW.epoch_id) THEN
    RAISE EXCEPTION '#1926 cannot append evaluations after publication closure' USING ERRCODE = '55006';
  END IF;
  RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS winner_economic_evaluations_1926_closed_fence ON public.winner_economic_evaluations;
CREATE TRIGGER winner_economic_evaluations_1926_closed_fence
BEFORE INSERT ON public.winner_economic_evaluations
FOR EACH ROW EXECUTE FUNCTION public.guard_1926_evaluation_row_after_close();

-- Creates an evaluation epoch without touching the PA prepared/active state
-- machine. Metadata is part of the immutable epoch identity.
CREATE OR REPLACE FUNCTION public.ralph_create_evaluation_epoch(
    p_epoch_key TEXT, p_objective_identity TEXT, p_model_version TEXT,
    p_cost_model_version TEXT, p_fill_model_version TEXT, p_rule_version TEXT,
    p_source_revision TEXT, p_source_snapshot_id TEXT, p_source_snapshot_hash TEXT,
    p_data_as_of TIMESTAMPTZ, p_metadata JSONB,
    p_effective_at TIMESTAMPTZ DEFAULT clock_timestamp()
) RETURNS BIGINT LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE new_id BIGINT; existing public.economic_model_epochs%ROWTYPE;
BEGIN
    IF p_metadata IS NULL OR COALESCE(p_metadata->>'publication_kind','') <> 'evaluation-selection-v1'
       OR NULLIF(BTRIM(p_metadata->>'firm'),'') IS NULL
       OR NULLIF(BTRIM(p_metadata->>'product'),'') IS NULL
       OR NULLIF(BTRIM(p_metadata->>'plan'),'') IS NULL
       OR NULLIF(BTRIM(p_metadata->>'economic_context'),'') IS NULL
       OR NULLIF(BTRIM(p_metadata->>'platform'),'') IS NULL
       OR COALESCE(jsonb_typeof(p_metadata->'fee_context'), '') <> 'object'
       OR COALESCE(p_metadata->>'account_size', '') !~ '^[1-9][0-9]*$'
       OR COALESCE(p_metadata->>'horizon_days', '') !~ '^[1-9][0-9]*$' THEN
        RAISE EXCEPTION '#1926 evaluation epoch metadata is incomplete' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1926-evaluation-publication', 0));
    SELECT * INTO existing FROM public.economic_model_epochs WHERE epoch_key = p_epoch_key;
    IF FOUND THEN
        IF existing.objective_identity IS DISTINCT FROM p_objective_identity
           OR existing.model_version IS DISTINCT FROM p_model_version
           OR existing.cost_model_version IS DISTINCT FROM p_cost_model_version
           OR existing.fill_model_version IS DISTINCT FROM p_fill_model_version
           OR existing.rule_version IS DISTINCT FROM p_rule_version
           OR existing.source_revision IS DISTINCT FROM p_source_revision
           OR existing.source_snapshot_id IS DISTINCT FROM p_source_snapshot_id
           OR existing.source_snapshot_hash IS DISTINCT FROM p_source_snapshot_hash
           OR existing.data_as_of IS DISTINCT FROM p_data_as_of
           OR existing.metadata IS DISTINCT FROM p_metadata THEN
            RAISE EXCEPTION '#1926 epoch key already has a different identity' USING ERRCODE = '22000';
        END IF;
        RETURN existing.id;
    END IF;
    INSERT INTO public.economic_model_epochs
      (epoch_key, objective_identity, model_version, cost_model_version,
       fill_model_version, rule_version, source_revision, source_snapshot_id,
       source_snapshot_hash, data_as_of, effective_at, metadata)
    VALUES (p_epoch_key, p_objective_identity, p_model_version, p_cost_model_version,
       p_fill_model_version, p_rule_version, p_source_revision, p_source_snapshot_id,
       p_source_snapshot_hash, p_data_as_of, p_effective_at, p_metadata)
    RETURNING id INTO new_id;
    RETURN new_id;
END;
$$;

-- Close an epoch only after its manifest reconciles exactly with immutable
-- evaluation rows. inventory entries are {winner_id,evaluation_key,status,reason};
-- status=evaluated requires a row, while status=excluded requires a reason.
CREATE OR REPLACE FUNCTION public.ralph_close_evaluation_publication(
    p_epoch_id BIGINT,
    p_inventory JSONB,
    p_inventory_hash TEXT,
    p_declared_candidate_count INTEGER,
    p_economic_context TEXT,
    p_platform TEXT,
    p_fee_context JSONB DEFAULT '{}'::JSONB
) RETURNS BIGINT LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    e public.economic_model_epochs%ROWTYPE;
    prior public.evaluation_publications%ROWTYPE;
    item JSONB;
    evaluated_count INTEGER;
    excluded_count INTEGER;
    row_count INTEGER;
    duplicate_count INTEGER;
    extra_count INTEGER;
BEGIN
    IF COALESCE(jsonb_typeof(p_inventory), '') <> 'array' OR COALESCE(p_declared_candidate_count, 0) <= 0
       OR jsonb_array_length(p_inventory) <> p_declared_candidate_count
       OR COALESCE(p_inventory_hash, '') !~ '^[a-f0-9]{64}$'
       OR COALESCE(p_economic_context, '') NOT IN ('new_purchase','purchased_untouched')
       OR NULLIF(BTRIM(p_platform), '') IS NULL
       OR COALESCE(jsonb_typeof(p_fee_context), '') <> 'object' THEN
        RAISE EXCEPTION '#1926 close requires complete manifest identity' USING ERRCODE = '22023';
    END IF;
    IF encode(digest(convert_to(p_inventory::TEXT, 'UTF8'), 'sha256'), 'hex') IS DISTINCT FROM p_inventory_hash THEN
        RAISE EXCEPTION '#1926 inventory_hash is not the server-computed manifest digest' USING ERRCODE = '22000';
    END IF;
    SELECT * INTO e FROM public.economic_model_epochs WHERE id = p_epoch_id FOR SHARE;
    IF NOT FOUND OR COALESCE(e.metadata ->> 'publication_kind', '') <> 'evaluation-selection-v1' THEN
        RAISE EXCEPTION '#1926 epoch is not an evaluation-selection epoch' USING ERRCODE = '55006';
    END IF;
    IF e.metadata ->> 'economic_context' IS DISTINCT FROM p_economic_context
       OR e.metadata ->> 'platform' IS DISTINCT FROM p_platform THEN
        RAISE EXCEPTION '#1926 epoch context does not match publication manifest' USING ERRCODE = '22000';
    END IF;
    IF EXISTS (SELECT 1 FROM public.economic_model_epoch_events ev WHERE ev.epoch_id = p_epoch_id) THEN
        RAISE EXCEPTION '#1926 evaluation epochs must have no PA state events' USING ERRCODE = '22000';
    END IF;
    IF e.metadata -> 'fee_context' IS DISTINCT FROM p_fee_context THEN
        RAISE EXCEPTION '#1926 fee context does not match immutable epoch metadata' USING ERRCODE = '22000';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1926-evaluation-publication', 0));
    SELECT * INTO prior FROM public.evaluation_publications WHERE epoch_id = p_epoch_id;
    IF FOUND THEN
        IF prior.inventory_hash IS DISTINCT FROM p_inventory_hash OR prior.inventory IS DISTINCT FROM p_inventory
           OR prior.economic_context IS DISTINCT FROM p_economic_context OR prior.platform IS DISTINCT FROM p_platform THEN
            RAISE EXCEPTION '#1926 epoch already closed with a different manifest' USING ERRCODE = '22000';
        END IF;
        RETURN prior.id;
    END IF;
    SELECT COUNT(*) FILTER (WHERE value->>'status' = 'evaluated'),
           COUNT(*) FILTER (WHERE value->>'status' = 'excluded'),
           COUNT(DISTINCT value->>'winner_id')
      INTO evaluated_count, excluded_count, duplicate_count
      FROM jsonb_array_elements(p_inventory) AS x(value);
    IF duplicate_count <> p_declared_candidate_count THEN
        RAISE EXCEPTION '#1926 publication manifest contains duplicate winner IDs' USING ERRCODE = '22000';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM jsonb_array_elements(p_inventory) x(value)
          LEFT JOIN public.winners win ON win.id = (value->>'winner_id')::UUID
         WHERE win.id IS NULL
    ) THEN
        RAISE EXCEPTION '#1926 publication manifest references a nonexistent winner' USING ERRCODE = '22000';
    END IF;
    IF evaluated_count + excluded_count <> p_declared_candidate_count THEN
        RAISE EXCEPTION '#1926 manifest entries must be evaluated or excluded' USING ERRCODE = '22023';
    END IF;
    IF EXISTS (SELECT 1 FROM jsonb_array_elements(p_inventory) x(value)
               WHERE value->>'winner_id' IS NULL OR value->>'evaluation_key' IS NULL
                  OR (value->>'status' = 'excluded' AND NULLIF(BTRIM(value->>'reason'), '') IS NULL)) THEN
        RAISE EXCEPTION '#1926 publication manifest entry is malformed' USING ERRCODE = '22023';
    END IF;
    SELECT COUNT(*) INTO row_count
      FROM public.winner_economic_evaluations w
      JOIN public.winners win ON win.id = w.winner_id
      JOIN public.runs run ON run.id = win.run_id AND run.optimization_mode = win.winner_mode
     WHERE w.epoch_id = p_epoch_id AND w.stage = 'new_eval_attempt'
       AND w.optimization_mode IN ('eval','pa') AND w.optimization_mode = win.winner_mode
       AND w.firm = e.metadata ->> 'firm'
       AND w.product = e.metadata ->> 'product' AND w.plan = e.metadata ->> 'plan'
       AND w.account_size = (e.metadata ->> 'account_size')::INTEGER
       AND w.horizon_days = (e.metadata ->> 'horizon_days')::INTEGER
       AND w.currency = 'USD' AND w.integrity_status = 'valid'
       AND w.objective_identity = e.objective_identity
       AND w.source_snapshot_id = e.source_snapshot_id AND w.source_snapshot_hash = e.source_snapshot_hash
       AND w.model_version = e.model_version AND w.cost_model_version = e.cost_model_version
       AND w.fill_model_version = e.fill_model_version AND w.rule_version = e.rule_version
       AND w.provenance ->> 'economic_context' = p_economic_context
       AND w.provenance ->> 'platform' = p_platform
       AND w.provenance -> 'fee_context' = p_fee_context
       AND w.source_completeness IS NOT NULL AND w.source_completeness >= 1;
    IF EXISTS (SELECT 1 FROM public.winner_economic_evaluations w
               WHERE w.epoch_id = p_epoch_id AND (w.source_completeness IS NULL OR w.source_completeness < 1)) THEN
        RAISE EXCEPTION '#1926 all evaluation rows require complete source coverage' USING ERRCODE = '22000';
    END IF;
    IF row_count <> evaluated_count THEN
        RAISE EXCEPTION '#1926 manifest/evaluation row count mismatch (% vs %)', evaluated_count, row_count USING ERRCODE = '22000';
    END IF;
    IF (SELECT COUNT(*) FROM public.winner_economic_evaluations WHERE epoch_id = p_epoch_id) <> evaluated_count THEN
        RAISE EXCEPTION '#1926 publication contains rows outside the declared product and stage' USING ERRCODE = '22000';
    END IF;
    SELECT COUNT(*) INTO extra_count
      FROM public.winner_economic_evaluations w
     WHERE w.epoch_id = p_epoch_id AND w.stage = 'new_eval_attempt' AND w.optimization_mode IN ('eval','pa')
       AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(p_inventory) x(value)
                       WHERE value->>'status' = 'evaluated' AND value->>'evaluation_key' = w.evaluation_key
                         AND value->>'winner_id' = w.winner_id::TEXT);
    IF extra_count <> 0 THEN
        RAISE EXCEPTION '#1926 publication has evaluation rows absent from manifest' USING ERRCODE = '22000';
    END IF;
    INSERT INTO public.evaluation_publications
      (epoch_id, inventory, inventory_hash, declared_candidate_count,
       economic_context, platform, fee_context)
    VALUES (p_epoch_id, p_inventory, p_inventory_hash, p_declared_candidate_count,
            p_economic_context, p_platform, p_fee_context)
    RETURNING id INTO prior.id;
    RETURN prior.id;
END;
$$;

CREATE OR REPLACE VIEW public.opportunity_readable_epochs AS
SELECT e.id,e.epoch_key,e.objective_identity,e.model_version,e.cost_model_version,
       e.fill_model_version,e.rule_version,e.source_revision,e.source_snapshot_id,
       e.source_snapshot_hash,e.data_as_of,e.effective_at,e.created_at,e.metadata,
       s.state,s.event_at,s.actor,s.reason,
       'active_pa'::TEXT AS publication_state, NULL::BIGINT AS publication_id,
       NULL::TIMESTAMPTZ AS published_at, NULL::JSONB AS inventory,
       NULL::TEXT AS inventory_hash, NULL::INTEGER AS declared_candidate_count,
       NULL::TEXT AS economic_context, NULL::TEXT AS platform
  FROM public.economic_active_model_epoch s
  JOIN public.economic_model_epochs e ON e.id = s.id
UNION ALL
SELECT e.id,e.epoch_key,e.objective_identity,e.model_version,e.cost_model_version,
       e.fill_model_version,e.rule_version,e.source_revision,e.source_snapshot_id,
       e.source_snapshot_hash,e.data_as_of,
       GREATEST(e.effective_at,p.published_at) AS effective_at,e.created_at,e.metadata,
       NULL::TEXT, NULL::TIMESTAMPTZ, NULL::TEXT, NULL::TEXT,
       'closed_evaluation'::TEXT, p.id, p.published_at, p.inventory,
       p.inventory_hash, p.declared_candidate_count, p.economic_context, p.platform
  FROM public.economic_model_epochs e
  JOIN public.evaluation_publications p ON p.epoch_id = e.id
 WHERE p.status = 'closed' AND p.published_at <= clock_timestamp();

REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON public.evaluation_publications FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION public.ralph_close_evaluation_publication(BIGINT, JSONB, TEXT, INTEGER, TEXT, TEXT, JSONB) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION public.ralph_create_evaluation_epoch(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, JSONB, TIMESTAMPTZ) FROM PUBLIC;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
    GRANT SELECT ON public.evaluation_publications, public.opportunity_readable_epochs TO ralph;
    GRANT EXECUTE ON FUNCTION public.ralph_close_evaluation_publication(BIGINT, JSONB, TEXT, INTEGER, TEXT, TEXT, JSONB) TO ralph;
    GRANT EXECUTE ON FUNCTION public.ralph_create_evaluation_epoch(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, JSONB, TIMESTAMPTZ) TO ralph;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dora_ro') THEN
    GRANT SELECT ON public.evaluation_publications, public.opportunity_readable_epochs TO dora_ro;
  END IF;
END $$;

DO $$
BEGIN
  IF to_regclass('public.evaluation_publications') IS NULL
     OR to_regclass('public.opportunity_readable_epochs') IS NULL
     OR to_regprocedure('public.ralph_create_evaluation_epoch(text,text,text,text,text,text,text,text,text,timestamp with time zone,jsonb,timestamp with time zone)') IS NULL
     OR to_regprocedure('public.ralph_close_evaluation_publication(bigint,jsonb,text,integer,text,text,jsonb)') IS NULL THEN
    RAISE EXCEPTION '#1926 verification failed: publication lifecycle objects are missing';
  END IF;
END $$;
COMMIT;
