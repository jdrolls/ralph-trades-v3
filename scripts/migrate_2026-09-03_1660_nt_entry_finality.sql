-- #1660: authoritative local finality from persisted native NT evidence.
--
-- Apply after migrate_2026-09-02_1659_1660_execution_evidence_foundation.sql.
-- Transport acceptance remains transport evidence only. This migration contains no
-- historical rejection backfill: native rejection details are captured forward-only.
\set ON_ERROR_STOP on
SET search_path TO public;

ALTER TABLE public.execution_intents
    ADD COLUMN IF NOT EXISTS finality_state text NOT NULL DEFAULT 'pending',
    ADD COLUMN IF NOT EXISTS finality_reason text,
    ADD COLUMN IF NOT EXISTS finalized_at timestamptz,
    -- Nullable until the source transport exposes the NT-native ID. It is never
    -- inferred from account/contract/action/quantity/time tuple matching.
    ADD COLUMN IF NOT EXISTS native_order_id text;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.execution_intents'::regclass
           AND conname = 'execution_intents_finality_state_known'
    ) THEN
        ALTER TABLE public.execution_intents
            ADD CONSTRAINT execution_intents_finality_state_known
            CHECK (finality_state IN ('pending', 'partial', 'filled', 'rejected', 'uncertain', 'ambiguous')) NOT VALID;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.execution_intents'::regclass
           AND conname = 'execution_intents_finality_timestamp_invariant'
    ) THEN
        ALTER TABLE public.execution_intents
            ADD CONSTRAINT execution_intents_finality_timestamp_invariant
            CHECK ((finality_state IN ('filled', 'rejected')) = (finalized_at IS NOT NULL)) NOT VALID;
    END IF;
END $$;

CREATE OR REPLACE FUNCTION public.execution_intents_finality_transition_guard()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.finality_state IN ('filled', 'rejected')
       AND NEW.finality_state IS DISTINCT FROM OLD.finality_state THEN
        RAISE EXCEPTION '#1660 terminal finality cannot be overwritten: % -> %',
            OLD.finality_state, NEW.finality_state;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_execution_intents_finality_transition ON public.execution_intents;
CREATE TRIGGER trg_execution_intents_finality_transition
BEFORE UPDATE OF finality_state ON public.execution_intents
FOR EACH ROW EXECUTE FUNCTION public.execution_intents_finality_transition_guard();

COMMENT ON COLUMN public.execution_intents.native_order_id IS
    '#1660 optional exact NT-native source-order link. It must be written only from an authoritative transport/native response, never inferred from a tuple.';

-- NT OrderUpdate supplies the native rejection payload and optional durable
-- source decision fingerprint. TEXT plus explicit checks avoids CHAR padding.
ALTER TABLE public.nt_order_events
    ADD COLUMN IF NOT EXISTS native_reason text,
    ADD COLUMN IF NOT EXISTS decision_fingerprint text;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.nt_order_events'::regclass
           AND conname = 'nt_order_events_decision_fingerprint_hex'
    ) THEN
        ALTER TABLE public.nt_order_events
            ADD CONSTRAINT nt_order_events_decision_fingerprint_hex
            CHECK (
                decision_fingerprint IS NULL
                OR (length(decision_fingerprint) = 64
                    AND decision_fingerprint ~ '^[0-9a-f]{64}$')
            ) NOT VALID;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.execution_finality_events (
    id bigserial PRIMARY KEY,
    execution_intent_id uuid NOT NULL REFERENCES public.execution_intents(id) ON DELETE RESTRICT,
    finality_state text NOT NULL,
    native_reason text,
    evidence_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
    evidence_fingerprint text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT execution_finality_events_state_known
        CHECK (finality_state IN ('partial', 'filled', 'rejected', 'uncertain', 'ambiguous')),
    CONSTRAINT execution_finality_events_evidence_ids_array
        CHECK (jsonb_typeof(evidence_ids) = 'array'),
    CONSTRAINT execution_finality_events_fingerprint_hex
        CHECK (length(evidence_fingerprint) = 64 AND evidence_fingerprint ~ '^[0-9a-f]{64}$'),
    CONSTRAINT execution_finality_events_idempotent
        UNIQUE (execution_intent_id, evidence_fingerprint)
);

COMMENT ON TABLE public.execution_finality_events IS
    '#1660 append-only local finality evidence from persisted native NT events or bounded uncertainty; never CrossTrade acceptance as fill proof.';

CREATE INDEX IF NOT EXISTS idx_execution_finality_events_retention
    ON public.execution_finality_events (created_at, id);
CREATE INDEX IF NOT EXISTS idx_nt_executions_account_time_finality
    ON public.nt_executions (account, nt_time DESC);
CREATE INDEX IF NOT EXISTS idx_nt_order_events_rejections_finality
    ON public.nt_order_events (account, nt_time DESC)
    WHERE order_state IN ('Rejected', 'Reject');

-- The nt-webhook reconciler is the local runtime writer/reader. These grants are
-- explicit so the new tables never depend on default privileges. Retention cleanup
-- intentionally relies on DELETE's row locking rather than SELECT FOR UPDATE, so
-- this append-only audit table must not grant ralph UPDATE privilege.
GRANT SELECT, UPDATE ON TABLE public.execution_intents, public.live_orders TO ralph;
GRANT SELECT ON TABLE public.nt_executions, public.nt_order_events,
    public.live_strategies, public.sim_accounts TO ralph;
GRANT SELECT, INSERT, DELETE ON TABLE public.execution_finality_events TO ralph;
-- Make the no-UPDATE contract rerunnable even if an earlier attempted remediation
-- granted it directly to ralph. (Privileges inherited through another role remain
-- an operator-owned role-membership concern.)
REVOKE UPDATE ON TABLE public.execution_finality_events FROM ralph;
GRANT USAGE, SELECT ON SEQUENCE public.execution_finality_events_id_seq TO ralph;
GRANT EXECUTE ON FUNCTION public.execution_intents_finality_transition_guard() TO ralph;

-- CREATE/ALTER ... IF NOT EXISTS is not a contract by itself: an interrupted or
-- divergent prior attempt can leave same-named, wrong-shaped objects behind.
-- Verify the runtime-facing column, constraint, and trigger surfaces without a
-- historical row scan or backfill.
DO $$
DECLARE
    incompatible text;
BEGIN
    SELECT string_agg(format('%s.%s', invalid_columns.table_name, invalid_columns.column_name), ', '
                      ORDER BY invalid_columns.table_name, invalid_columns.column_name)
      INTO incompatible
      FROM (
        SELECT required.table_name, required.column_name
          FROM (VALUES
            ('execution_intents', 'finality_state',       'text',                     true),
            ('execution_intents', 'finality_reason',      'text',                     false),
            ('execution_intents', 'finalized_at',         'timestamp with time zone', false),
            ('execution_intents', 'native_order_id',      'text',                     false),
            ('nt_order_events', 'native_reason',          'text',                     false),
            ('nt_order_events', 'decision_fingerprint',   'text',                     false),
            ('execution_finality_events', 'id',                      'bigint',                   true),
            ('execution_finality_events', 'execution_intent_id',     'uuid',                     true),
            ('execution_finality_events', 'finality_state',          'text',                     true),
            ('execution_finality_events', 'native_reason',           'text',                     false),
            ('execution_finality_events', 'evidence_ids',            'jsonb',                    true),
            ('execution_finality_events', 'evidence_fingerprint',    'text',                     true),
            ('execution_finality_events', 'created_at',              'timestamp with time zone', true)
          ) AS required(table_name, column_name, expected_type, expected_not_null)
          LEFT JOIN pg_attribute AS attribute
            ON attribute.attrelid = to_regclass('public.' || required.table_name)
           AND attribute.attname = required.column_name
           AND attribute.attnum > 0
           AND NOT attribute.attisdropped
         WHERE attribute.attnum IS NULL
            OR format_type(attribute.atttypid, attribute.atttypmod) <> required.expected_type
            OR attribute.attnotnull IS DISTINCT FROM required.expected_not_null
      ) AS invalid_columns;
    IF incompatible IS NOT NULL THEN
        RAISE EXCEPTION '#1660 finality refused: incompatible column contract: %', incompatible;
    END IF;

    SELECT string_agg(required.constraint_name, ', ' ORDER BY required.constraint_name)
      INTO incompatible
      FROM (VALUES
        ('execution_intents', 'execution_intents_finality_state_known', 'c'),
        ('execution_intents', 'execution_intents_finality_timestamp_invariant', 'c'),
        ('nt_order_events', 'nt_order_events_decision_fingerprint_hex', 'c'),
        ('execution_finality_events', 'execution_finality_events_state_known', 'c'),
        ('execution_finality_events', 'execution_finality_events_evidence_ids_array', 'c'),
        ('execution_finality_events', 'execution_finality_events_fingerprint_hex', 'c'),
        ('execution_finality_events', 'execution_finality_events_idempotent', 'u')
      ) AS required(table_name, constraint_name, expected_type)
      LEFT JOIN pg_constraint AS constraint_row
        ON constraint_row.conrelid = to_regclass('public.' || required.table_name)
       AND constraint_row.conname = required.constraint_name
       AND constraint_row.contype::text = required.expected_type
     WHERE constraint_row.oid IS NULL;
    IF incompatible IS NOT NULL THEN
        RAISE EXCEPTION '#1660 finality refused: missing or incompatible constraint contract: %', incompatible;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
         WHERE tgrelid = 'public.execution_intents'::regclass
           AND tgname = 'trg_execution_intents_finality_transition'
           AND NOT tgisinternal
    ) THEN
        RAISE EXCEPTION '#1660 finality refused: transition trigger is absent';
    END IF;
END
$$;
