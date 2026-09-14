-- #1899 ordered follow-up (after publication_fence): epoch-keyed score staging for separate computation and
-- publication.  The old winner_firm_scores grain cannot hold two epochs for
-- one candidate, so it is never used as the current publication surface.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = public;

CREATE TABLE IF NOT EXISTS public.winner_firm_score_epoch_results
    (LIKE public.winner_firm_scores INCLUDING DEFAULTS INCLUDING GENERATED);

-- LIKE intentionally does not copy indexes/constraints and may retain the
-- source identity sequence.  Give this cache its own stable row identity so
-- a runtime INSERT cannot consume or collide with the legacy cache sequence.
ALTER TABLE public.winner_firm_score_epoch_results
    ALTER COLUMN id DROP IDENTITY IF EXISTS;
CREATE SEQUENCE IF NOT EXISTS public.winner_firm_score_epoch_results_id_seq;
ALTER SEQUENCE public.winner_firm_score_epoch_results_id_seq
    OWNED BY public.winner_firm_score_epoch_results.id;
ALTER TABLE public.winner_firm_score_epoch_results
    ALTER COLUMN id SET DEFAULT nextval('public.winner_firm_score_epoch_results_id_seq'::regclass),
    ALTER COLUMN id SET NOT NULL,
    ALTER COLUMN economic_epoch_id SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'winner_firm_score_epoch_results_pkey'
           AND conrelid = 'public.winner_firm_score_epoch_results'::regclass
    ) THEN
        ALTER TABLE public.winner_firm_score_epoch_results
            ADD CONSTRAINT winner_firm_score_epoch_results_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'winner_firm_score_epoch_results_winner_fk'
           AND conrelid = 'public.winner_firm_score_epoch_results'::regclass
    ) THEN
        ALTER TABLE public.winner_firm_score_epoch_results
            ADD CONSTRAINT winner_firm_score_epoch_results_winner_fk
            FOREIGN KEY (winner_id) REFERENCES public.winners(id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'winner_firm_score_epoch_results_epoch_fk'
           AND conrelid = 'public.winner_firm_score_epoch_results'::regclass
    ) THEN
        ALTER TABLE public.winner_firm_score_epoch_results
            ADD CONSTRAINT winner_firm_score_epoch_results_epoch_fk
            FOREIGN KEY (economic_epoch_id) REFERENCES public.economic_model_epochs(id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'winner_firm_score_epoch_results_evaluation_fk'
           AND conrelid = 'public.winner_firm_score_epoch_results'::regclass
    ) THEN
        ALTER TABLE public.winner_firm_score_epoch_results
            ADD CONSTRAINT winner_firm_score_epoch_results_evaluation_fk
            FOREIGN KEY (economic_evaluation_id) REFERENCES public.winner_economic_evaluations(id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'winner_firm_score_epoch_results_status_check'
           AND conrelid = 'public.winner_firm_score_epoch_results'::regclass
    ) THEN
        ALTER TABLE public.winner_firm_score_epoch_results
            ADD CONSTRAINT winner_firm_score_epoch_results_status_check
            CHECK (economic_publication_status IN ('legacy_unavailable', 'epoch_unavailable', 'pending', 'deferred', 'error', 'published', 'rolled_back_unavailable'));
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS winner_firm_score_epoch_results_grain
    ON public.winner_firm_score_epoch_results
       (winner_id, firm, account_size, economic_epoch_id);

COMMENT ON TABLE public.winner_firm_score_epoch_results IS
    '#1899 epoch-keyed derived score cache; rows may be computed while another epoch remains active.';

-- The history trigger is SECURITY DEFINER in the parent migration.  Attach it
-- to staging too so replacing a prepared/active cache row retains its prior
-- payload without granting the runtime role history-table mutation.
DROP TRIGGER IF EXISTS winner_firm_score_snapshot_1899_staging
    ON public.winner_firm_score_epoch_results;
CREATE TRIGGER winner_firm_score_snapshot_1899_staging
BEFORE UPDATE OR DELETE ON public.winner_firm_score_epoch_results
FOR EACH ROW EXECUTE FUNCTION public.retain_1899_winner_firm_score_snapshot();

CREATE OR REPLACE FUNCTION public.enforce_1899_epoch_result_fence()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    epoch_state TEXT;
    eval_epoch BIGINT;
    eval_winner UUID;
    eval_firm TEXT;
    eval_account_size INTEGER;
    eval_objective TEXT;
    eval_mode TEXT;
    eval_integrity TEXT;
    declared_winner_mode TEXT;
    eval_evaluated_at TIMESTAMPTZ;
    eval_available_at TIMESTAMPTZ;
    old_payload JSONB;
    new_payload JSONB;
BEGIN
    -- DELETE has no NEW row; inspect the row being removed before applying
    -- the same state fence used by INSERT/UPDATE.
    IF TG_OP = 'DELETE' THEN
        SELECT state INTO epoch_state
          FROM public.economic_model_epoch_current_state
         WHERE id = OLD.economic_epoch_id;
    ELSE
        SELECT state INTO epoch_state
          FROM public.economic_model_epoch_current_state
         WHERE id = NEW.economic_epoch_id;
    END IF;
    IF epoch_state IS NULL OR epoch_state NOT IN ('prepared', 'activated') THEN
        RAISE EXCEPTION '#1899 epoch result requires a prepared or active epoch' USING ERRCODE = '55006';
    END IF;
    IF TG_OP <> 'DELETE' AND NEW.economic_evaluation_id IS NOT NULL THEN
        SELECT epoch_id, winner_id, firm, account_size, objective_identity,
               optimization_mode, integrity_status,
               evaluated_at, available_at
          INTO eval_epoch, eval_winner, eval_firm, eval_account_size, eval_objective,
               eval_mode, eval_integrity,
               eval_evaluated_at, eval_available_at
          FROM public.winner_economic_evaluations
         WHERE id = NEW.economic_evaluation_id;
        IF NOT FOUND OR eval_epoch IS DISTINCT FROM NEW.economic_epoch_id
           OR eval_winner IS DISTINCT FROM NEW.winner_id
           OR eval_firm IS DISTINCT FROM NEW.firm
           OR eval_account_size IS DISTINCT FROM NEW.account_size
           OR eval_objective IS DISTINCT FROM NEW.economic_objective_identity
           OR NEW.economic_evaluated_at IS DISTINCT FROM eval_evaluated_at
           OR NEW.economic_available_at IS DISTINCT FROM eval_available_at THEN
            RAISE EXCEPTION '#1899 epoch result evaluation identity/timestamps do not match' USING ERRCODE = '23514';
        END IF;
        SELECT winner_mode INTO declared_winner_mode
          FROM public.winners
         WHERE id = NEW.winner_id;
        IF NOT FOUND OR eval_mode IS DISTINCT FROM declared_winner_mode THEN
            RAISE EXCEPTION '#1899 epoch result evaluation mode does not match winner mode' USING ERRCODE = '23514';
        END IF;
    END IF;
    IF TG_OP <> 'DELETE' AND NEW.economic_publication_status = 'published' AND (
        NEW.economic_evaluation_id IS NULL OR NEW.economic_objective_identity IS NULL
        OR eval_integrity IS DISTINCT FROM 'valid'
        OR NEW.economic_provenance IS NULL OR jsonb_typeof(NEW.economic_provenance) <> 'object'
        OR NEW.economic_evaluated_at IS NULL OR NEW.economic_available_at IS NULL
        OR NEW.economic_available_at < NEW.economic_evaluated_at
    ) THEN
        RAISE EXCEPTION '#1899 published epoch result requires complete identity' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'UPDATE'
       AND epoch_state = 'activated'
       AND NEW.economic_evaluation_id IS NOT DISTINCT FROM OLD.economic_evaluation_id THEN
        old_payload := to_jsonb(OLD) - ARRAY['economic_publication_status','economic_epoch_id','economic_evaluation_id','economic_objective_identity','economic_provenance','economic_evaluated_at','economic_available_at','scored_at'];
        new_payload := to_jsonb(NEW) - ARRAY['economic_publication_status','economic_epoch_id','economic_evaluation_id','economic_objective_identity','economic_provenance','economic_evaluated_at','economic_available_at','scored_at'];
        IF old_payload IS DISTINCT FROM new_payload THEN
            RAISE EXCEPTION '#1899 active epoch result refresh requires a new immutable evaluation' USING ERRCODE = '55006';
        END IF;
    END IF;
    IF TG_OP = 'DELETE' AND epoch_state = 'activated' THEN
        RAISE EXCEPTION '#1899 active epoch result cannot be deleted' USING ERRCODE = '55006';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS winner_firm_score_epoch_result_fence
    ON public.winner_firm_score_epoch_results;
CREATE TRIGGER winner_firm_score_epoch_result_fence
BEFORE INSERT OR UPDATE OR DELETE ON public.winner_firm_score_epoch_results
FOR EACH ROW EXECUTE FUNCTION public.enforce_1899_epoch_result_fence();

-- Event history is append-only, but an epoch can be retired and later
-- reactivated exactly once per rollback.  Event type alone is not unique.
ALTER TABLE public.economic_model_epoch_events
    DROP CONSTRAINT IF EXISTS economic_model_epoch_events_epoch_id_event_type_key;

CREATE OR REPLACE FUNCTION public.guard_1899_epoch_event()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE prior_state TEXT; active_count INTEGER;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1899-epoch-transition', 0));
    NEW.event_at := clock_timestamp();
    SELECT state INTO prior_state FROM public.economic_model_epoch_current_state WHERE id = NEW.epoch_id;
    IF NEW.event_type = 'prepared' THEN
        IF prior_state IS NOT NULL THEN
            RAISE EXCEPTION '#1899 epoch % already has state %', NEW.epoch_id, prior_state USING ERRCODE = '55006';
        END IF;
    ELSIF NEW.event_type = 'activated' THEN
        IF prior_state NOT IN ('prepared', 'retired') THEN
            RAISE EXCEPTION '#1899 epoch % must be prepared or retired before activation', NEW.epoch_id USING ERRCODE = '55006';
        END IF;
        SELECT COUNT(*) INTO active_count FROM public.economic_active_model_epoch;
        IF active_count <> 0 THEN
            RAISE EXCEPTION '#1899 another epoch is active' USING ERRCODE = '55006';
        END IF;
    ELSIF NEW.event_type IN ('retired', 'rolled_back')
       AND prior_state IS DISTINCT FROM 'activated' THEN
        RAISE EXCEPTION '#1899 epoch % is not active', NEW.epoch_id USING ERRCODE = '55006';
    END IF;
    RETURN NEW;
END;
$$;

-- Keep one active epoch and at most one next epoch in the staging window.
-- Re-preparing the same immutable key is idempotent; a second distinct
-- prepared epoch is rejected rather than creating an ambiguous target.
CREATE OR REPLACE FUNCTION public.ralph_prepare_economic_model_epoch(
    p_epoch_key TEXT, p_objective_identity TEXT, p_model_version TEXT,
    p_cost_model_version TEXT, p_fill_model_version TEXT, p_rule_version TEXT,
    p_source_revision TEXT, p_source_snapshot_id TEXT, p_source_snapshot_hash TEXT,
    p_data_as_of TIMESTAMPTZ, p_effective_at TIMESTAMPTZ DEFAULT clock_timestamp(),
    p_metadata JSONB DEFAULT '{}'::JSONB
) RETURNS BIGINT LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE new_id BIGINT; existing economic_model_epochs%ROWTYPE;
    existing_state TEXT;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1899-epoch-transition', 0));
    IF NULLIF(BTRIM(p_epoch_key), '') IS NULL OR NULLIF(BTRIM(p_objective_identity), '') IS NULL
       OR NULLIF(BTRIM(p_model_version), '') IS NULL OR NULLIF(BTRIM(p_cost_model_version), '') IS NULL
       OR NULLIF(BTRIM(p_fill_model_version), '') IS NULL OR NULLIF(BTRIM(p_rule_version), '') IS NULL
       OR NULLIF(BTRIM(p_source_revision), '') IS NULL OR NULLIF(BTRIM(p_source_snapshot_id), '') IS NULL
       OR NULLIF(BTRIM(p_source_snapshot_hash), '') IS NULL OR p_data_as_of IS NULL THEN
        RAISE EXCEPTION '#1899 prepare requires complete objective/model/source identity';
    END IF;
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
           OR existing.data_as_of IS DISTINCT FROM p_data_as_of THEN
            RAISE EXCEPTION '#1899 epoch key already has a different identity' USING ERRCODE = '22000';
        END IF;
        SELECT state INTO existing_state
          FROM public.economic_model_epoch_current_state
         WHERE id = existing.id;
        IF existing_state IS NOT NULL AND existing_state NOT IN ('prepared', 'activated') THEN
            RAISE EXCEPTION '#1899 epoch key % is no longer preparable (state %)',
                p_epoch_key, existing_state USING ERRCODE = '55006';
        END IF;
        IF existing_state IS NULL THEN
            INSERT INTO public.economic_model_epoch_events (epoch_id, event_type, reason)
            VALUES (existing.id, 'prepared', 'prepared existing immutable epoch');
        END IF;
        RETURN existing.id;
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.economic_model_epoch_current_state
         WHERE state = 'prepared'
    ) THEN
        RAISE EXCEPTION '#1899 only one prepared next epoch is allowed' USING ERRCODE = '55006';
    END IF;
    INSERT INTO public.economic_model_epochs (
        epoch_key, objective_identity, model_version, cost_model_version,
        fill_model_version, rule_version, source_revision, source_snapshot_id,
        source_snapshot_hash, data_as_of, effective_at, metadata
    ) VALUES (
        p_epoch_key, p_objective_identity, p_model_version, p_cost_model_version,
        p_fill_model_version, p_rule_version, p_source_revision, p_source_snapshot_id,
        p_source_snapshot_hash, p_data_as_of, p_effective_at, p_metadata
    ) RETURNING id INTO new_id;
    INSERT INTO public.economic_model_epoch_events (epoch_id, event_type, reason)
    VALUES (new_id, 'prepared', 'prepared for corrected-economics publication');
    RETURN new_id;
END;
$$;

CREATE OR REPLACE FUNCTION public.ralph_activate_economic_model_epoch(
    p_epoch_id BIGINT, p_actor TEXT DEFAULT current_user, p_reason TEXT DEFAULT NULL
) RETURNS BIGINT LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE prior_id BIGINT;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1899-epoch-transition', 0));
    IF NOT EXISTS (SELECT 1 FROM public.economic_model_epoch_current_state WHERE id = p_epoch_id AND state = 'prepared') THEN
        RAISE EXCEPTION '#1899 epoch % is not prepared', p_epoch_id USING ERRCODE = '55006';
    END IF;
    SELECT id INTO prior_id FROM public.economic_active_model_epoch LIMIT 1;
    IF prior_id IS NOT NULL THEN
        INSERT INTO public.economic_model_epoch_events (epoch_id, event_type, actor, reason)
        VALUES (prior_id, 'retired', COALESCE(NULLIF(p_actor, ''), current_user), 'retired by epoch activation');
    END IF;
    INSERT INTO public.economic_model_epoch_events (epoch_id, event_type, actor, reason)
    VALUES (p_epoch_id, 'activated', COALESCE(NULLIF(p_actor, ''), current_user), p_reason);
    -- Do not mutate legacy or retired-epoch rows.  The active-epoch join below
    -- is the visibility fence, and preserving staged rows is what makes
    -- rollback able to restore the immediately prior publication.
    RETURN p_epoch_id;
END;
$$;

CREATE OR REPLACE FUNCTION public.ralph_rollback_economic_model_epoch(
    p_epoch_id BIGINT, p_actor TEXT DEFAULT current_user, p_reason TEXT DEFAULT NULL
) RETURNS BIGINT LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE prior_id BIGINT;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1899-epoch-transition', 0));
    IF NOT EXISTS (SELECT 1 FROM public.economic_active_model_epoch WHERE id = p_epoch_id) THEN
        RAISE EXCEPTION '#1899 epoch % is not active', p_epoch_id USING ERRCODE = '55006';
    END IF;
    SELECT ev.epoch_id INTO prior_id
      FROM public.economic_model_epoch_events ev
      JOIN public.economic_model_epoch_current_state cs ON cs.id = ev.epoch_id
     WHERE cs.state = 'retired' AND ev.event_type = 'retired'
     ORDER BY ev.event_id DESC LIMIT 1;
    INSERT INTO public.economic_model_epoch_events (epoch_id, event_type, actor, reason)
    VALUES (p_epoch_id, 'rolled_back', COALESCE(NULLIF(p_actor, ''), current_user), p_reason);
    -- Preserve staged rows: the active-epoch join hides B after rollback and
    -- reactivation of A makes its immutable rows visible again.  Mutating B
    -- here would both destroy rollback evidence and trip its retired-state
    -- fence in the same transaction.
    IF prior_id IS NOT NULL THEN
        INSERT INTO public.economic_model_epoch_events (epoch_id, event_type, actor, reason)
        VALUES (prior_id, 'activated', COALESCE(NULLIF(p_actor, ''), current_user), 'restored by rollback');
    END IF;
    RETURN p_epoch_id;
END;
$$;

CREATE OR REPLACE VIEW public.winner_firm_scores_current AS
SELECT s.*,
       e.epoch_key AS economic_epoch_key,
       e.objective_identity AS economic_epoch_objective_identity,
       ev.stage AS economic_evaluation_stage,
       ev.optimization_mode AS economic_optimization_mode,
       ev.product_rule_version AS economic_product_rule_version,
       ev.net_received_cash AS pa_net_received_cash
  FROM public.winner_firm_score_epoch_results s
  JOIN public.economic_active_model_epoch e ON e.id = s.economic_epoch_id
  JOIN public.winner_economic_evaluations ev ON ev.id = s.economic_evaluation_id
  JOIN public.winners w ON w.id = s.winner_id
 WHERE s.economic_publication_status = 'published'
   AND e.objective_identity = 'firm-score:eval-pass-plus-pa-net-cash:v1'
   AND e.model_version = 'firm-economic-evaluation-v2'
   AND e.cost_model_version = 'round-trip-cost/v2'
   AND e.fill_model_version = 'explicit-baseline-fill/v3'
   AND e.rule_version = 'firm-simulation-v3-declared-equity-path'
   AND ev.optimization_mode = w.winner_mode
   AND ev.integrity_status = 'valid'
   AND s.economic_evaluation_id IS NOT NULL
   AND s.economic_objective_identity IS NOT NULL
   AND s.economic_provenance IS NOT NULL
   AND s.economic_evaluated_at IS NOT NULL
   AND s.economic_available_at IS NOT NULL
   AND s.economic_available_at <= clock_timestamp()
   AND ev.available_at <= clock_timestamp();

DO $$
DECLARE seq_name TEXT;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
        GRANT SELECT, INSERT, UPDATE ON TABLE public.winner_firm_score_epoch_results TO ralph;
        SELECT pg_get_serial_sequence('public.winner_firm_score_epoch_results', 'id') INTO seq_name;
        IF seq_name IS NOT NULL THEN
            EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %s TO ralph', seq_name);
        END IF;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dora_ro') THEN
        GRANT SELECT ON public.winner_firm_scores_current TO dora_ro;
    END IF;
END $$;

REVOKE EXECUTE ON FUNCTION public.ralph_prepare_economic_model_epoch(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, TIMESTAMPTZ, JSONB) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION public.ralph_activate_economic_model_epoch(BIGINT, TEXT, TEXT) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION public.ralph_rollback_economic_model_epoch(BIGINT, TEXT, TEXT) FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
        REVOKE EXECUTE ON FUNCTION public.ralph_prepare_economic_model_epoch(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, TIMESTAMPTZ, JSONB) FROM ralph;
        REVOKE EXECUTE ON FUNCTION public.ralph_activate_economic_model_epoch(BIGINT, TEXT, TEXT) FROM ralph;
        REVOKE EXECUTE ON FUNCTION public.ralph_rollback_economic_model_epoch(BIGINT, TEXT, TEXT) FROM ralph;
    END IF;
END $$;
COMMIT;
