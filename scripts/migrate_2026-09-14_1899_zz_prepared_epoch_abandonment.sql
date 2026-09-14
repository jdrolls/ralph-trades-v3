-- #1899: allow an operator to abandon a prepared epoch that never activated.
-- This is required when a failed cutover gate is fixed by a new source revision:
-- immutable epoch identity must not be rewritten and incomplete coverage must not
-- be activated merely to clear the single-prepared-epoch fence.
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE public.economic_model_epoch_events
    DROP CONSTRAINT IF EXISTS economic_model_epoch_events_event_type_check;
ALTER TABLE public.economic_model_epoch_events
    ADD CONSTRAINT economic_model_epoch_events_event_type_check
    CHECK (event_type IN (
        'prepared', 'activated', 'retired', 'rolled_back', 'abandoned'
    ));

CREATE OR REPLACE FUNCTION public.guard_1899_epoch_event()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE prior_state TEXT; active_count INTEGER;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1899-epoch-transition', 0));
    NEW.event_at := clock_timestamp();
    SELECT state INTO prior_state
      FROM public.economic_model_epoch_current_state
     WHERE id = NEW.epoch_id;
    IF NEW.event_type = 'prepared' THEN
        IF prior_state IS NOT NULL THEN
            RAISE EXCEPTION '#1899 epoch % already has state %', NEW.epoch_id, prior_state
                USING ERRCODE = '55006';
        END IF;
    ELSIF NEW.event_type = 'activated' THEN
        IF prior_state NOT IN ('prepared', 'retired') THEN
            RAISE EXCEPTION '#1899 epoch % must be prepared or retired before activation',
                NEW.epoch_id USING ERRCODE = '55006';
        END IF;
        SELECT COUNT(*) INTO active_count FROM public.economic_active_model_epoch;
        IF active_count <> 0 THEN
            RAISE EXCEPTION '#1899 another epoch is active' USING ERRCODE = '55006';
        END IF;
    ELSIF NEW.event_type = 'abandoned' THEN
        IF prior_state IS DISTINCT FROM 'prepared' THEN
            RAISE EXCEPTION '#1899 epoch % is not prepared', NEW.epoch_id
                USING ERRCODE = '55006';
        END IF;
        IF NULLIF(BTRIM(NEW.reason), '') IS NULL THEN
            RAISE EXCEPTION '#1899 abandoning a prepared epoch requires a reason'
                USING ERRCODE = '22023';
        END IF;
    ELSIF NEW.event_type IN ('retired', 'rolled_back')
       AND prior_state IS DISTINCT FROM 'activated' THEN
        RAISE EXCEPTION '#1899 epoch % is not active', NEW.epoch_id
            USING ERRCODE = '55006';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS economic_model_epoch_event_guard
    ON public.economic_model_epoch_events;
CREATE TRIGGER economic_model_epoch_event_guard
BEFORE INSERT ON public.economic_model_epoch_events
FOR EACH ROW EXECUTE FUNCTION public.guard_1899_epoch_event();

CREATE OR REPLACE FUNCTION public.ralph_abandon_prepared_economic_model_epoch(
    p_epoch_key TEXT,
    p_actor TEXT DEFAULT current_user,
    p_reason TEXT DEFAULT NULL
) RETURNS BIGINT LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE prepared_id BIGINT;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1899-epoch-transition', 0));
    IF NULLIF(BTRIM(p_reason), '') IS NULL THEN
        RAISE EXCEPTION '#1899 abandoning a prepared epoch requires a reason'
            USING ERRCODE = '22023';
    END IF;
    SELECT id INTO prepared_id
      FROM public.economic_model_epoch_current_state
     WHERE epoch_key = p_epoch_key
       AND state = 'prepared';
    IF prepared_id IS NULL THEN
        RAISE EXCEPTION '#1899 epoch % is not prepared', p_epoch_key
            USING ERRCODE = '55006';
    END IF;
    INSERT INTO public.economic_model_epoch_events (
        epoch_id, event_type, actor, reason
    ) VALUES (prepared_id, 'abandoned', p_actor, p_reason);
    RETURN prepared_id;
END;
$$;

COMMENT ON FUNCTION public.ralph_abandon_prepared_economic_model_epoch(TEXT, TEXT, TEXT) IS
    '#1899 operator-only terminal transition for an unactivated prepared epoch; never activates staged scores.';

REVOKE EXECUTE ON FUNCTION public.ralph_abandon_prepared_economic_model_epoch(TEXT, TEXT, TEXT)
    FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
        REVOKE EXECUTE ON FUNCTION public.ralph_abandon_prepared_economic_model_epoch(TEXT, TEXT, TEXT)
            FROM ralph;
    END IF;
END;
$$;

COMMIT;
