-- #1659 / #1660 Phase 0: source-execution evidence prerequisites.
--
-- Schema only. This migration adds no producer, consumer, reconciler, alert,
-- exporter, or order-path wiring. Copy episodes, follower-leg provenance, route
-- halts, and alerts require their real writers and authority model, so they are
-- intentionally deferred to later phases.
--
-- All UUID identifiers are application-owned. No UUID extension or database
-- generator is required or assumed.
--
-- This is psql/autocommit-only because the active nt_executions index is built
-- concurrently. Stop on the first statement failure; do not wrap this file in
-- an outer transaction.

\set ON_ERROR_STOP on
SET lock_timeout = '3s';
SET search_path TO public;

-- Forward-compatible native execution identity. execution_id remains the
-- legacy identifier until a later exporter/server change populates this field.
ALTER TABLE public.nt_executions
    ADD COLUMN IF NOT EXISTS native_execution_id TEXT;

COMMENT ON COLUMN public.nt_executions.native_execution_id IS
    'Phase 0 #1659/#1660 exact native execution identity. NULL until a later exporter/server phase; legacy execution_id remains unchanged.';

-- A durable intent is written before any CrossTrade or other transport attempt.
CREATE TABLE IF NOT EXISTS public.execution_intents (
    id                  UUID PRIMARY KEY,
    live_order_id       INTEGER NOT NULL,
    source_account      TEXT NOT NULL,
    canonical_contract  TEXT NOT NULL,
    requested_action    TEXT NOT NULL,
    requested_quantity  INTEGER NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL,

    CONSTRAINT execution_intents_live_order_fkey
        FOREIGN KEY (live_order_id) REFERENCES public.live_orders(id) ON DELETE RESTRICT,
    CONSTRAINT execution_intents_live_order_unique
        UNIQUE (live_order_id),
    CONSTRAINT execution_intents_source_account_present
        CHECK (BTRIM(source_account) <> ''),
    CONSTRAINT execution_intents_canonical_contract_present
        CHECK (BTRIM(canonical_contract) <> ''),
    CONSTRAINT execution_intents_requested_action_known
        CHECK (requested_action IN ('Buy', 'Sell')),
    CONSTRAINT execution_intents_requested_quantity_positive
        CHECK (requested_quantity > 0)
);

COMMENT ON TABLE public.execution_intents IS
    'Phase 0 #1660 durable source intent. It precedes transport acceptance, which is never broker-fill evidence.';

-- An attempt cannot be written without a pre-existing intent. Its state records
-- only transport evidence; native execution finality remains a later concern.
CREATE TABLE IF NOT EXISTS public.execution_transport_attempts (
    id                    UUID PRIMARY KEY,
    execution_intent_id   UUID NOT NULL,
    attempt_number        INTEGER NOT NULL,
    transport_name        TEXT NOT NULL,
    attempted_at          TIMESTAMPTZ NOT NULL,
    transport_state       TEXT NOT NULL,
    transport_accepted_at TIMESTAMPTZ,
    completed_at          TIMESTAMPTZ,
    transport_response    JSONB,

    CONSTRAINT execution_transport_attempts_intent_fkey
        FOREIGN KEY (execution_intent_id) REFERENCES public.execution_intents(id) ON DELETE RESTRICT,
    CONSTRAINT execution_transport_attempts_intent_attempt_unique
        UNIQUE (execution_intent_id, attempt_number),
    CONSTRAINT execution_transport_attempts_number_positive
        CHECK (attempt_number > 0),
    CONSTRAINT execution_transport_attempts_transport_present
        CHECK (BTRIM(transport_name) <> ''),
    CONSTRAINT execution_transport_attempts_state_known
        CHECK (transport_state IN ('pending', 'accepted', 'rejected', 'uncertain')),
    CONSTRAINT execution_transport_attempts_acceptance_timestamp
        CHECK (transport_state <> 'accepted' OR transport_accepted_at IS NOT NULL),
    CONSTRAINT execution_transport_attempts_acceptance_time_order
        CHECK (transport_accepted_at IS NULL OR transport_accepted_at >= attempted_at),
    CONSTRAINT execution_transport_attempts_completed_time_order
        CHECK (completed_at IS NULL OR completed_at >= attempted_at),
    CONSTRAINT execution_transport_attempts_completion_after_acceptance
        CHECK (completed_at IS NULL OR transport_accepted_at IS NULL OR completed_at >= transport_accepted_at)
);

CREATE INDEX IF NOT EXISTS idx_execution_transport_attempts_settlement
    ON public.execution_transport_attempts (attempted_at)
    WHERE transport_state IN ('pending', 'uncertain');

-- No privileges are granted here: Phase 0 has no runtime writer. The phase that
-- introduces a writer must grant an explicit least-privilege role and prove its
-- effective ACLs; it must not rely on default privileges.

-- Reject a same-named, invalid residue from an interrupted concurrent build.
SELECT format('DROP INDEX CONCURRENTLY %I.%I', index_ns.nspname, index_rel.relname)
FROM pg_class AS index_rel
JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
JOIN pg_index AS index_state ON index_state.indexrelid = index_rel.oid
WHERE index_rel.relname = 'uq_nt_executions_native_execution_id'
  AND index_rel.relnamespace = 'public'::regnamespace
  AND index_state.indrelid = 'public.nt_executions'::regclass
  AND NOT index_state.indisvalid
\gexec

CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_nt_executions_native_execution_id
    ON public.nt_executions (native_execution_id)
    WHERE native_execution_id IS NOT NULL;

-- CREATE TABLE IF NOT EXISTS must never make a same-named incompatible object
-- look valid. Verify exact retained types, nullability, constraints, and keys.
DO $$
DECLARE
    incompatible TEXT;
BEGIN
    SELECT string_agg(format('%s.%s', table_name, column_name), ', ' ORDER BY table_name, column_name)
      INTO incompatible
      FROM (
        SELECT required.table_name, required.column_name
          FROM (VALUES
            ('nt_executions', 'native_execution_id', 'text', FALSE),
            ('execution_intents', 'id',                    'uuid',                     TRUE),
            ('execution_intents', 'live_order_id',         'integer',                  TRUE),
            ('execution_intents', 'source_account',        'text',                     TRUE),
            ('execution_intents', 'canonical_contract',    'text',                     TRUE),
            ('execution_intents', 'requested_action',      'text',                     TRUE),
            ('execution_intents', 'requested_quantity',    'integer',                  TRUE),
            ('execution_intents', 'created_at',            'timestamp with time zone', TRUE),
            ('execution_transport_attempts', 'id',                    'uuid',                     TRUE),
            ('execution_transport_attempts', 'execution_intent_id',   'uuid',                     TRUE),
            ('execution_transport_attempts', 'attempt_number',        'integer',                  TRUE),
            ('execution_transport_attempts', 'transport_name',        'text',                     TRUE),
            ('execution_transport_attempts', 'attempted_at',          'timestamp with time zone', TRUE),
            ('execution_transport_attempts', 'transport_state',       'text',                     TRUE),
            ('execution_transport_attempts', 'transport_accepted_at', 'timestamp with time zone', FALSE),
            ('execution_transport_attempts', 'completed_at',          'timestamp with time zone', FALSE),
            ('execution_transport_attempts', 'transport_response',    'jsonb',                    FALSE)
          ) AS required(table_name, column_name, expected_type, expected_not_null)
          LEFT JOIN pg_namespace AS namespace
            ON namespace.nspname = 'public'
          LEFT JOIN pg_class AS relation
            ON relation.relnamespace = namespace.oid
           AND relation.relname = required.table_name
          LEFT JOIN pg_attribute AS attribute
            ON attribute.attrelid = relation.oid
           AND attribute.attname = required.column_name
           AND attribute.attnum > 0
           AND NOT attribute.attisdropped
         WHERE attribute.attnum IS NULL
            OR format_type(attribute.atttypid, attribute.atttypmod) <> required.expected_type
            OR attribute.attnotnull IS DISTINCT FROM required.expected_not_null
      ) AS invalid_columns;
    IF incompatible IS NOT NULL THEN
        RAISE EXCEPTION '#1659/#1660 Phase 0 refused: incompatible pre-existing column contract: %', incompatible;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.execution_intents'::regclass
          AND conname = 'execution_intents_live_order_fkey'
          AND contype = 'f'
          AND confrelid = 'public.live_orders'::regclass
          AND confdeltype = 'r'
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.execution_intents'::regclass
          AND conname = 'execution_intents_live_order_unique'
          AND contype = 'u'
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.execution_transport_attempts'::regclass
          AND conname = 'execution_transport_attempts_intent_fkey'
          AND contype = 'f'
          AND confrelid = 'public.execution_intents'::regclass
          AND confdeltype = 'r'
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.execution_transport_attempts'::regclass
          AND conname = 'execution_transport_attempts_intent_attempt_unique'
          AND contype = 'u'
    ) THEN
        RAISE EXCEPTION '#1659/#1660 Phase 0 refused: incompatible pre-existing key contract';
    END IF;

    SELECT string_agg(required.constraint_name, ', ' ORDER BY required.constraint_name)
      INTO incompatible
      FROM (VALUES
        ('execution_intents', 'execution_intents_source_account_present', $check$CHECK((btrim(source_account)<>''::text))$check$),
        ('execution_intents', 'execution_intents_canonical_contract_present', $check$CHECK((btrim(canonical_contract)<>''::text))$check$),
        ('execution_intents', 'execution_intents_requested_action_known', $check$CHECK((requested_action=ANY(ARRAY['Buy'::text,'Sell'::text])))$check$),
        ('execution_intents', 'execution_intents_requested_quantity_positive', $check$CHECK((requested_quantity>0))$check$),
        ('execution_transport_attempts', 'execution_transport_attempts_number_positive', $check$CHECK((attempt_number>0))$check$),
        ('execution_transport_attempts', 'execution_transport_attempts_transport_present', $check$CHECK((btrim(transport_name)<>''::text))$check$),
        ('execution_transport_attempts', 'execution_transport_attempts_state_known', $check$CHECK((transport_state=ANY(ARRAY['pending'::text,'accepted'::text,'rejected'::text,'uncertain'::text])))$check$),
        ('execution_transport_attempts', 'execution_transport_attempts_acceptance_timestamp', $check$CHECK(((transport_state<>'accepted'::text)OR(transport_accepted_atISNOTNULL)))$check$),
        ('execution_transport_attempts', 'execution_transport_attempts_acceptance_time_order', $check$CHECK(((transport_accepted_atISNULL)OR(transport_accepted_at>=attempted_at)))$check$),
        ('execution_transport_attempts', 'execution_transport_attempts_completed_time_order', $check$CHECK(((completed_atISNULL)OR(completed_at>=attempted_at)))$check$),
        ('execution_transport_attempts', 'execution_transport_attempts_completion_after_acceptance', $check$CHECK(((completed_atISNULL)OR(transport_accepted_atISNULL)OR(completed_at>=transport_accepted_at)))$check$)
      ) AS required(table_name, constraint_name, normalized_definition)
      LEFT JOIN pg_constraint AS check_constraint
        ON check_constraint.conrelid = to_regclass('public.' || required.table_name)
       AND check_constraint.conname = required.constraint_name
       AND check_constraint.contype = 'c'
       AND regexp_replace(pg_get_constraintdef(check_constraint.oid), '\s+', '', 'g') = required.normalized_definition
     WHERE check_constraint.oid IS NULL;
    IF incompatible IS NOT NULL THEN
        RAISE EXCEPTION '#1659/#1660 Phase 0 refused: incompatible pre-existing CHECK contract: %', incompatible;
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS index_rel
        JOIN pg_index AS index_state ON index_state.indexrelid = index_rel.oid
        WHERE index_rel.relname = 'uq_nt_executions_native_execution_id'
          AND index_rel.relnamespace = 'public'::regnamespace
          AND index_state.indrelid = 'public.nt_executions'::regclass
          AND index_state.indisunique
          AND index_state.indisvalid
          AND index_state.indisready
          AND index_state.indnkeyatts = 1
          AND index_state.indkey[0] = (
              SELECT attnum
                FROM pg_attribute
               WHERE attrelid = 'public.nt_executions'::regclass
                 AND attname = 'native_execution_id'
                 AND attnum > 0
                 AND NOT attisdropped
          )
          AND pg_get_expr(index_state.indpred, index_state.indrelid) = '(native_execution_id IS NOT NULL)'
    ) THEN
        RAISE EXCEPTION '#1659/#1660 Phase 0 refused: native execution identity index is absent, invalid, or incompatible';
    END IF;
END
$$;

RESET lock_timeout;
