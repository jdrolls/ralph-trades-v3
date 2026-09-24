\set ON_ERROR_STOP on
SET search_path TO public;

BEGIN;

-- #2013 follow-up: future-only containment observations.  These rows are
-- best-effort application receipts, not proof that a pre-enqueue/crash-lost
-- transition did not occur.  Operational halt tables remain authoritative.
CREATE TABLE IF NOT EXISTS public.containment_events (
    id BIGSERIAL PRIMARY KEY,
    schema_version SMALLINT NOT NULL CHECK (schema_version = 1),
    process_epoch UUID NOT NULL,
    sequence BIGINT NOT NULL CHECK (sequence > 0),
    observed_at TIMESTAMPTZ NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    event_kind TEXT NOT NULL CHECK (char_length(event_kind) BETWEEN 1 AND 96),
    outcome TEXT NOT NULL CHECK (char_length(outcome) BETWEEN 1 AND 48),
    strategy_id BIGINT,
    source_account TEXT,
    follower_account TEXT,
    canonical_contract TEXT,
    before_state JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(before_state) = 'object'),
    after_state JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(after_state) = 'object'),
    policy_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(policy_snapshot) = 'object'),
    receipt_hash CHAR(64) NOT NULL CHECK (receipt_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT containment_events_epoch_sequence_unique UNIQUE (process_epoch, sequence)
);

CREATE INDEX IF NOT EXISTS idx_containment_events_observed_at
    ON public.containment_events (observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_containment_events_strategy_observed_at
    ON public.containment_events (strategy_id, observed_at DESC);

CREATE OR REPLACE FUNCTION prevent_containment_event_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'containment_events is append-only';
END $$;

DROP TRIGGER IF EXISTS containment_events_immutable ON public.containment_events;
CREATE TRIGGER containment_events_immutable
    BEFORE UPDATE OR DELETE ON public.containment_events
    FOR EACH ROW EXECUTE FUNCTION public.prevent_containment_event_mutation();
DROP TRIGGER IF EXISTS containment_events_no_truncate ON public.containment_events;
CREATE TRIGGER containment_events_no_truncate
    BEFORE TRUNCATE ON public.containment_events
    FOR EACH STATEMENT EXECUTE FUNCTION public.prevent_containment_event_mutation();

-- The runtime ledger reader/writer is deliberately append-only.  Retention or
-- administration must use a separately reviewed owner role, never the runtime
-- role.  The follow-up isolated-DB verifier checks effective privileges too.
REVOKE ALL ON TABLE public.containment_events FROM ralph;
GRANT SELECT, INSERT ON TABLE public.containment_events TO ralph;
GRANT USAGE, SELECT ON SEQUENCE public.containment_events_id_seq TO ralph;
REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.containment_events FROM ralph;

COMMENT ON TABLE public.containment_events IS
    'Issue #2013 future-only best-effort containment receipts. This is neither retroactive nor continuous/tamper-proof evidence; external SQL halt mutations (including scripts/ops/contain_2000_copy_route.sql) are not captured.';

COMMIT;
