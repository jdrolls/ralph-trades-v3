-- #1899 follow-up: make the existing economic epoch/evaluation ledger the
-- publication authority.  This is additive to
-- migrate_2026-09-14_1899_economic_epochs.sql; it deliberately does not
-- create a competing economics system and never writes account assignments.
--
-- Existing v9 cache rows remain legacy/unavailable because they have no exact
-- economic epoch/evaluation identity.  Only a prepared or active epoch with
-- complete provenance can enter winner_firm_scores_current.

\set ON_ERROR_STOP on

-- Once the ordered staging migration exists, this migration's final view has
-- already been superseded. A full-sequence retry must be a safe no-op here,
-- not reinstall the transitional legacy-cache view.
SELECT (to_regclass('public.winner_firm_score_epoch_results') IS NULL) AS apply_publication_fence \gset
\if :apply_publication_fence
BEGIN;
SET LOCAL search_path = public;

-- The base ledger originally constrained one result per firm/product grain.
-- Corrected evaluations are immutable snapshots, so a newer data window in the
-- same epoch has a different evaluation_key and must append rather than collide.
ALTER TABLE public.winner_economic_evaluations
    DROP CONSTRAINT IF EXISTS winner_economic_evaluations_identity;

ALTER TABLE public.economic_model_epochs
    ADD COLUMN IF NOT EXISTS objective_identity TEXT;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'economic_model_epochs_objective_identity_check'
           AND conrelid = 'public.economic_model_epochs'::regclass
    ) THEN
        ALTER TABLE public.economic_model_epochs
            ADD CONSTRAINT economic_model_epochs_objective_identity_check
            CHECK (objective_identity IS NULL OR BTRIM(objective_identity) <> '');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'winner_economic_evaluations_available_after_evaluated'
           AND conrelid = 'public.winner_economic_evaluations'::regclass
    ) THEN
        -- NOT VALID preserves any historical anomaly while enforcing the
        -- publication contract for all new and changed rows.
        ALTER TABLE public.winner_economic_evaluations
            ADD CONSTRAINT winner_economic_evaluations_available_after_evaluated
            CHECK (available_at >= evaluated_at) NOT VALID;
    END IF;
END $$;

ALTER TABLE public.winner_economic_evaluations
    ADD COLUMN IF NOT EXISTS objective_identity TEXT,
    ADD COLUMN IF NOT EXISTS optimization_mode TEXT,
    ADD COLUMN IF NOT EXISTS product_rule_version TEXT;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'winner_economic_evaluations_optimization_mode_check'
           AND conrelid = 'public.winner_economic_evaluations'::regclass
    ) THEN
        ALTER TABLE public.winner_economic_evaluations
            ADD CONSTRAINT winner_economic_evaluations_optimization_mode_check
            CHECK (optimization_mode IS NULL OR optimization_mode IN ('eval', 'pa'));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'winner_economic_evaluations_product_rule_version_check'
           AND conrelid = 'public.winner_economic_evaluations'::regclass
    ) THEN
        ALTER TABLE public.winner_economic_evaluations
            ADD CONSTRAINT winner_economic_evaluations_product_rule_version_check
            CHECK (product_rule_version IS NULL OR BTRIM(product_rule_version) <> '');
    END IF;
END $$;

-- Extend the original epoch-identity trigger for the shared target epoch.
-- Candidate objective/mode identity is immutable evaluation metadata; it is
-- intentionally distinct from the composite epoch cutover objective.
CREATE OR REPLACE FUNCTION public.validate_winner_economic_evaluation_epoch()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE epoch public.economic_model_epochs%ROWTYPE;
BEGIN
    SELECT * INTO epoch FROM public.economic_model_epochs WHERE id = NEW.epoch_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'winner_economic_evaluations references missing epoch %', NEW.epoch_id;
    END IF;
    IF NEW.model_version IS DISTINCT FROM epoch.model_version
       OR NEW.cost_model_version IS DISTINCT FROM epoch.cost_model_version
       OR NEW.fill_model_version IS DISTINCT FROM epoch.fill_model_version
       OR NEW.rule_version IS DISTINCT FROM epoch.rule_version
       OR NEW.source_revision IS DISTINCT FROM epoch.source_revision
       OR NEW.source_snapshot_id IS DISTINCT FROM epoch.source_snapshot_id
       OR NEW.source_snapshot_hash IS DISTINCT FROM epoch.source_snapshot_hash THEN
        RAISE EXCEPTION 'winner_economic_evaluations identity does not match economic_model_epochs %', NEW.epoch_id
            USING ERRCODE = '22000';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TABLE IF NOT EXISTS public.economic_model_epoch_events (
    event_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    epoch_id       BIGINT NOT NULL REFERENCES public.economic_model_epochs(id),
    event_type     TEXT NOT NULL CHECK (event_type IN ('prepared', 'activated', 'retired', 'rolled_back')),
    event_at       TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    actor          TEXT NOT NULL DEFAULT current_user,
    reason         TEXT,
    UNIQUE (epoch_id, event_type)
);

CREATE TABLE IF NOT EXISTS public.economic_evaluation_attempts (
    attempt_id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    attempt_key            TEXT NOT NULL,
    epoch_id               BIGINT NOT NULL REFERENCES public.economic_model_epochs(id),
    economic_evaluation_id BIGINT REFERENCES public.winner_economic_evaluations(id),
    winner_id              UUID REFERENCES public.winners(id),
    firm                   TEXT,
    product                TEXT,
    plan                   TEXT,
    stage                  TEXT,
    account_size           INTEGER,
    horizon_days           INTEGER,
    currency               TEXT,
    objective_identity     TEXT,
    optimization_mode      TEXT,
    product_rule_version   TEXT,
    status                 TEXT NOT NULL CHECK (status IN ('completed', 'pending', 'deferred', 'error')),
    reason                 TEXT,
    evaluated_at           TIMESTAMPTZ,
    available_at           TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    provenance             JSONB NOT NULL DEFAULT '{}'::JSONB,
    result                 JSONB NOT NULL DEFAULT '{}'::JSONB,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT economic_evaluation_attempt_key_present CHECK (BTRIM(attempt_key) <> ''),
    CONSTRAINT economic_evaluation_attempt_reason CHECK (
        status = 'completed' OR NULLIF(BTRIM(reason), '') IS NOT NULL
    ),
    CONSTRAINT economic_evaluation_attempt_mode_check CHECK (
        optimization_mode IS NULL OR optimization_mode IN ('eval', 'pa')
    ),
    CONSTRAINT economic_evaluation_attempt_product_rule_check CHECK (
        product_rule_version IS NULL OR BTRIM(product_rule_version) <> ''
    ),
    CONSTRAINT economic_evaluation_attempt_completed_fk CHECK (
        status <> 'completed' OR economic_evaluation_id IS NOT NULL
    ),
    CONSTRAINT economic_evaluation_attempt_time_order CHECK (
        evaluated_at IS NULL OR available_at >= evaluated_at
    ),
    CONSTRAINT economic_evaluation_attempt_json_shapes CHECK (
        jsonb_typeof(provenance) = 'object' AND jsonb_typeof(result) = 'object'
    ),
    -- A logical outcome is recorded once per immutable epoch.  ``available_at``
    -- is evidence time, not retry identity; including it here would make every
    -- retry a distinct row and defeat resume idempotency.
    UNIQUE (epoch_id, attempt_key, status)
);

ALTER TABLE public.economic_evaluation_attempts
    ADD COLUMN IF NOT EXISTS optimization_mode TEXT,
    ADD COLUMN IF NOT EXISTS product_rule_version TEXT;
DO $$
DECLARE stale_constraint NAME;
BEGIN
    SELECT conname INTO stale_constraint
      FROM pg_constraint
     WHERE conrelid = 'public.economic_evaluation_attempts'::regclass
       AND contype = 'u'
       AND pg_get_constraintdef(oid) = 'UNIQUE (attempt_key, status, available_at)'
     LIMIT 1;
    IF stale_constraint IS NOT NULL THEN
        EXECUTE format(
            'ALTER TABLE public.economic_evaluation_attempts DROP CONSTRAINT %I',
            stale_constraint
        );
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'economic_evaluation_attempts_epoch_attempt_status_key'
           AND conrelid = 'public.economic_evaluation_attempts'::regclass
    ) THEN
        ALTER TABLE public.economic_evaluation_attempts
            ADD CONSTRAINT economic_evaluation_attempts_epoch_attempt_status_key
            UNIQUE (epoch_id, attempt_key, status);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'economic_evaluation_attempt_mode_check'
           AND conrelid = 'public.economic_evaluation_attempts'::regclass
    ) THEN
        ALTER TABLE public.economic_evaluation_attempts
            ADD CONSTRAINT economic_evaluation_attempt_mode_check
            CHECK (optimization_mode IS NULL OR optimization_mode IN ('eval', 'pa'));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'economic_evaluation_attempt_product_rule_check'
           AND conrelid = 'public.economic_evaluation_attempts'::regclass
    ) THEN
        ALTER TABLE public.economic_evaluation_attempts
            ADD CONSTRAINT economic_evaluation_attempt_product_rule_check
            CHECK (product_rule_version IS NULL OR BTRIM(product_rule_version) <> '');
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_economic_evaluation_attempts_latest
    ON public.economic_evaluation_attempts (attempt_key, created_at DESC, attempt_id DESC);

CREATE TABLE IF NOT EXISTS public.winner_firm_score_snapshot_history_1899 (
    snapshot_id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    score_row_id            BIGINT NOT NULL,
    winner_id               UUID NOT NULL,
    firm                    TEXT NOT NULL,
    account_size            INTEGER NOT NULL,
    score_version           SMALLINT,
    economic_epoch_id       BIGINT,
    economic_evaluation_id  BIGINT,
    publication_status      TEXT,
    captured_at             TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    source_operation        TEXT NOT NULL CHECK (source_operation IN ('UPDATE', 'DELETE')),
    score_payload           JSONB NOT NULL
);

ALTER TABLE public.winner_firm_scores
    ADD COLUMN IF NOT EXISTS economic_epoch_id BIGINT,
    ADD COLUMN IF NOT EXISTS economic_evaluation_id BIGINT,
    ADD COLUMN IF NOT EXISTS economic_objective_identity TEXT,
    ADD COLUMN IF NOT EXISTS economic_provenance JSONB,
    ADD COLUMN IF NOT EXISTS economic_evaluated_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS economic_available_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS economic_publication_status TEXT NOT NULL DEFAULT 'legacy_unavailable';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'winner_firm_scores_economic_epoch_fk'
          AND conrelid = 'public.winner_firm_scores'::regclass
    ) THEN
        ALTER TABLE public.winner_firm_scores
            ADD CONSTRAINT winner_firm_scores_economic_epoch_fk
            FOREIGN KEY (economic_epoch_id) REFERENCES public.economic_model_epochs(id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'winner_firm_scores_economic_evaluation_fk'
          AND conrelid = 'public.winner_firm_scores'::regclass
    ) THEN
        ALTER TABLE public.winner_firm_scores
            ADD CONSTRAINT winner_firm_scores_economic_evaluation_fk
            FOREIGN KEY (economic_evaluation_id) REFERENCES public.winner_economic_evaluations(id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'winner_firm_scores_economic_publication_status_check'
          AND conrelid = 'public.winner_firm_scores'::regclass
    ) THEN
        ALTER TABLE public.winner_firm_scores
            ADD CONSTRAINT winner_firm_scores_economic_publication_status_check
            CHECK (economic_publication_status IN ('legacy_unavailable', 'epoch_unavailable', 'pending', 'deferred', 'error', 'published', 'rolled_back_unavailable'));
    END IF;
END $$;

COMMENT ON COLUMN public.economic_model_epochs.objective_identity IS
    '#1899 exact objective/mode identity; NULL legacy epochs cannot become current.';
COMMENT ON COLUMN public.winner_firm_scores.economic_epoch_id IS
    '#1899 exact economic epoch; NULL legacy scores are never current.';
COMMENT ON COLUMN public.winner_firm_scores.economic_evaluation_id IS
    '#1899 immutable evaluation evidence that published this cache row.';
COMMENT ON COLUMN public.winner_firm_scores.economic_publication_status IS
    '#1899 explicit publication state; current consumers never fall back to legacy rows.';

CREATE OR REPLACE FUNCTION public.reject_1899_append_only_mutation()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '#1899 append-only relation % cannot be %', TG_TABLE_NAME, TG_OP
        USING ERRCODE = '55006';
END;
$$;

DROP TRIGGER IF EXISTS economic_model_epoch_events_append_only ON public.economic_model_epoch_events;
CREATE TRIGGER economic_model_epoch_events_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON public.economic_model_epoch_events
FOR EACH STATEMENT EXECUTE FUNCTION public.reject_1899_append_only_mutation();
DROP TRIGGER IF EXISTS economic_evaluation_attempts_append_only ON public.economic_evaluation_attempts;
CREATE TRIGGER economic_evaluation_attempts_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON public.economic_evaluation_attempts
FOR EACH STATEMENT EXECUTE FUNCTION public.reject_1899_append_only_mutation();
DROP TRIGGER IF EXISTS winner_firm_score_snapshot_history_1899_append_only ON public.winner_firm_score_snapshot_history_1899;
CREATE TRIGGER winner_firm_score_snapshot_history_1899_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON public.winner_firm_score_snapshot_history_1899
FOR EACH STATEMENT EXECUTE FUNCTION public.reject_1899_append_only_mutation();

CREATE OR REPLACE VIEW public.economic_model_epoch_current_state AS
SELECT DISTINCT ON (e.id)
       e.id, e.epoch_key, e.objective_identity, e.model_version,
       e.cost_model_version, e.fill_model_version, e.rule_version,
       e.source_revision, e.source_snapshot_id, e.source_snapshot_hash,
       e.data_as_of, e.effective_at, ev.event_type AS state,
       ev.event_at, ev.actor, ev.reason
  FROM public.economic_model_epochs e
  JOIN public.economic_model_epoch_events ev ON ev.epoch_id = e.id
 ORDER BY e.id, ev.event_id DESC;

CREATE OR REPLACE VIEW public.economic_active_model_epoch AS
SELECT * FROM public.economic_model_epoch_current_state WHERE state = 'activated';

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
        IF prior_state IS DISTINCT FROM 'prepared' THEN
            RAISE EXCEPTION '#1899 epoch % must be prepared before activation', NEW.epoch_id USING ERRCODE = '55006';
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
DROP TRIGGER IF EXISTS economic_model_epoch_event_guard ON public.economic_model_epoch_events;
CREATE TRIGGER economic_model_epoch_event_guard
BEFORE INSERT ON public.economic_model_epoch_events
FOR EACH ROW EXECUTE FUNCTION public.guard_1899_epoch_event();

CREATE OR REPLACE FUNCTION public.ralph_prepare_economic_model_epoch(
    p_epoch_key TEXT, p_objective_identity TEXT, p_model_version TEXT,
    p_cost_model_version TEXT, p_fill_model_version TEXT, p_rule_version TEXT,
    p_source_revision TEXT, p_source_snapshot_id TEXT, p_source_snapshot_hash TEXT,
    p_data_as_of TIMESTAMPTZ, p_effective_at TIMESTAMPTZ DEFAULT clock_timestamp(),
    p_metadata JSONB DEFAULT '{}'::JSONB
) RETURNS BIGINT LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE new_id BIGINT; existing economic_model_epochs%ROWTYPE;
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
        IF NOT EXISTS (SELECT 1 FROM public.economic_model_epoch_events WHERE epoch_id = existing.id) THEN
            INSERT INTO public.economic_model_epoch_events (epoch_id, event_type, reason)
            VALUES (existing.id, 'prepared', 'prepared existing immutable epoch');
        END IF;
        RETURN existing.id;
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
    RETURN p_epoch_id;
END;
$$;

CREATE OR REPLACE FUNCTION public.ralph_rollback_economic_model_epoch(
    p_epoch_id BIGINT, p_actor TEXT DEFAULT current_user, p_reason TEXT DEFAULT NULL
) RETURNS BIGINT LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1899-epoch-transition', 0));
    IF NOT EXISTS (SELECT 1 FROM public.economic_active_model_epoch WHERE id = p_epoch_id) THEN
        RAISE EXCEPTION '#1899 epoch % is not active', p_epoch_id USING ERRCODE = '55006';
    END IF;
    INSERT INTO public.economic_model_epoch_events (epoch_id, event_type, actor, reason)
    VALUES (p_epoch_id, 'rolled_back', COALESCE(NULLIF(p_actor, ''), current_user), p_reason);
    RETURN p_epoch_id;
END;
$$;

CREATE OR REPLACE FUNCTION public.retain_1899_winner_firm_score_snapshot()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
BEGIN
    INSERT INTO public.winner_firm_score_snapshot_history_1899 (
        score_row_id, winner_id, firm, account_size, score_version,
        economic_epoch_id, economic_evaluation_id, publication_status,
        source_operation, score_payload
    ) VALUES (
        OLD.id, OLD.winner_id, OLD.firm, OLD.account_size, OLD.score_version,
        OLD.economic_epoch_id, OLD.economic_evaluation_id,
        OLD.economic_publication_status, TG_OP, to_jsonb(OLD)
    );
    RETURN OLD;
END;
$$;
DROP TRIGGER IF EXISTS winner_firm_score_snapshot_1899 ON public.winner_firm_scores;
CREATE TRIGGER winner_firm_score_snapshot_1899
BEFORE UPDATE OR DELETE ON public.winner_firm_scores
FOR EACH ROW EXECUTE FUNCTION public.retain_1899_winner_firm_score_snapshot();

CREATE OR REPLACE FUNCTION public.enforce_1899_winner_score_fence()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    active_id BIGINT;
    prepared_id BIGINT;
    required_id BIGINT;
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
    SELECT id INTO active_id FROM public.economic_active_model_epoch LIMIT 1;
    IF TG_OP = 'DELETE' THEN
        IF active_id = OLD.economic_epoch_id THEN
            RAISE EXCEPTION '#1899 active score cannot be deleted; publish an explicit unavailable/replacement state' USING ERRCODE = '55006';
        END IF;
        RETURN OLD;
    END IF;
    IF active_id IS NULL THEN
        SELECT id INTO prepared_id FROM public.economic_model_epoch_current_state
         WHERE state = 'prepared' ORDER BY event_at DESC, id DESC LIMIT 1;
    END IF;
    required_id := COALESCE(active_id, prepared_id);
    IF required_id IS NULL THEN RETURN NEW; END IF;
    IF NEW.economic_epoch_id IS DISTINCT FROM required_id THEN
        RAISE EXCEPTION '#1899 publication fence: epoch % does not match required epoch %',
            COALESCE(NEW.economic_epoch_id::TEXT, 'NULL'), required_id USING ERRCODE = '55006';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.economic_model_epoch_current_state
         WHERE id = NEW.economic_epoch_id AND state IN ('prepared', 'activated')
    ) THEN
        RAISE EXCEPTION '#1899 publication fence: epoch % is not prepared or active', NEW.economic_epoch_id USING ERRCODE = '55006';
    END IF;
    IF NEW.economic_evaluation_id IS NOT NULL THEN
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
           OR eval_account_size IS DISTINCT FROM NEW.account_size THEN
            RAISE EXCEPTION '#1899 score evaluation does not match its epoch/winner/firm/account identity' USING ERRCODE = '23514';
        END IF;
        IF eval_objective IS DISTINCT FROM NEW.economic_objective_identity THEN
            RAISE EXCEPTION '#1899 score objective identity does not match its evaluation' USING ERRCODE = '23514';
        END IF;
        SELECT winner_mode INTO declared_winner_mode
          FROM public.winners
         WHERE id = NEW.winner_id;
        IF NOT FOUND OR eval_mode IS DISTINCT FROM declared_winner_mode THEN
            RAISE EXCEPTION '#1899 score evaluation mode does not match winner mode' USING ERRCODE = '23514';
        END IF;
        IF NEW.economic_evaluated_at IS DISTINCT FROM eval_evaluated_at
           OR NEW.economic_available_at IS DISTINCT FROM eval_available_at THEN
            RAISE EXCEPTION '#1899 score publication timestamps do not match immutable evaluation' USING ERRCODE = '23514';
        END IF;
    END IF;
    IF TG_OP = 'UPDATE' AND active_id = NEW.economic_epoch_id
       AND NEW.economic_evaluation_id IS NOT DISTINCT FROM OLD.economic_evaluation_id THEN
        old_payload := to_jsonb(OLD) - ARRAY['economic_publication_status','economic_epoch_id','economic_evaluation_id','economic_objective_identity','economic_provenance','economic_evaluated_at','economic_available_at','scored_at'];
        new_payload := to_jsonb(NEW) - ARRAY['economic_publication_status','economic_epoch_id','economic_evaluation_id','economic_objective_identity','economic_provenance','economic_evaluated_at','economic_available_at','scored_at'];
        IF old_payload IS DISTINCT FROM new_payload THEN
            RAISE EXCEPTION '#1899 publication fence: active score replacement requires a new immutable evaluation' USING ERRCODE = '55006';
        END IF;
    END IF;
    IF NEW.economic_publication_status = 'published' AND (
        NEW.economic_evaluation_id IS NULL OR NEW.economic_objective_identity IS NULL
        OR eval_integrity IS DISTINCT FROM 'valid'
        OR NEW.economic_provenance IS NULL OR jsonb_typeof(NEW.economic_provenance) <> 'object'
        OR NEW.economic_evaluated_at IS NULL OR NEW.economic_available_at IS NULL
        OR NEW.economic_available_at < NEW.economic_evaluated_at
    ) THEN
        RAISE EXCEPTION '#1899 published score requires complete epoch/evaluation/provenance timestamps' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS winner_firm_score_1899_fence ON public.winner_firm_scores;
CREATE TRIGGER winner_firm_score_1899_fence
BEFORE INSERT OR UPDATE OR DELETE ON public.winner_firm_scores
FOR EACH ROW EXECUTE FUNCTION public.enforce_1899_winner_score_fence();

CREATE OR REPLACE VIEW public.winner_firm_scores_current AS
SELECT wfs.*,
       e.epoch_key AS economic_epoch_key,
       e.objective_identity AS economic_epoch_objective_identity,
       ev.stage AS economic_evaluation_stage,
       ev.optimization_mode AS economic_optimization_mode,
       ev.product_rule_version AS economic_product_rule_version,
       ev.net_received_cash AS pa_net_received_cash
  FROM public.winner_firm_scores wfs
  JOIN public.economic_active_model_epoch e ON e.id = wfs.economic_epoch_id
  JOIN public.winner_economic_evaluations ev ON ev.id = wfs.economic_evaluation_id
  JOIN public.winners w ON w.id = wfs.winner_id
 WHERE wfs.economic_publication_status = 'published'
   AND ev.optimization_mode = w.winner_mode
   AND ev.integrity_status = 'valid'
   AND wfs.economic_evaluation_id IS NOT NULL
   AND wfs.economic_objective_identity IS NOT NULL
   AND wfs.economic_provenance IS NOT NULL
   AND wfs.economic_evaluated_at IS NOT NULL
   AND wfs.economic_available_at IS NOT NULL
   AND wfs.economic_available_at <= clock_timestamp()
   AND ev.available_at <= clock_timestamp();

COMMENT ON VIEW public.winner_firm_scores_current IS
    '#1899 sole no-fallback score surface: exact active epoch, evaluation, provenance, and availability only.';

REVOKE EXECUTE ON FUNCTION public.ralph_prepare_economic_model_epoch(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, TIMESTAMPTZ, JSONB) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION public.ralph_activate_economic_model_epoch(BIGINT, TEXT, TEXT) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION public.ralph_rollback_economic_model_epoch(BIGINT, TEXT, TEXT) FROM PUBLIC;

-- Runtime DCL is intentionally narrow.  The worker reads the prepared target
-- and appends immutable evaluations/attempts; transition functions remain
-- operator-only.  The API/read role sees only the no-fallback current view.
DO $$
DECLARE role_name TEXT;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['ralph', 'dora_ro'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', role_name);
            EXECUTE format('GRANT SELECT ON public.winner_firm_scores_current TO %I', role_name);
            EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE public.economic_model_epochs, public.economic_model_epoch_events, public.winner_economic_evaluations, public.economic_evaluation_attempts, public.winner_firm_score_snapshot_history_1899 FROM %I', role_name);
            EXECUTE format('REVOKE EXECUTE ON FUNCTION public.ralph_prepare_economic_model_epoch(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, TIMESTAMPTZ, JSONB) FROM %I', role_name);
            EXECUTE format('REVOKE EXECUTE ON FUNCTION public.ralph_activate_economic_model_epoch(BIGINT, TEXT, TEXT) FROM %I', role_name);
            EXECUTE format('REVOKE EXECUTE ON FUNCTION public.ralph_rollback_economic_model_epoch(BIGINT, TEXT, TEXT) FROM %I', role_name);
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
        GRANT SELECT ON TABLE public.economic_model_epochs, public.economic_model_epoch_events,
            public.winner_economic_evaluations, public.economic_evaluation_attempts TO ralph;
        GRANT SELECT ON public.economic_model_epoch_current_state, public.economic_active_model_epoch TO ralph;
        GRANT INSERT ON TABLE public.winner_economic_evaluations, public.economic_evaluation_attempts TO ralph;
        REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE public.winner_economic_evaluations, public.economic_evaluation_attempts FROM ralph;
        GRANT USAGE, SELECT ON SEQUENCE public.winner_economic_evaluations_id_seq, public.economic_evaluation_attempts_attempt_id_seq TO ralph;
    END IF;
END $$;

COMMIT;
\else
\echo '#1899 publication_fence already superseded by publication_staging; no-op'
\endif
