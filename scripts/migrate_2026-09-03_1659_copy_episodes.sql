-- #1659 durable source/follower copy episodes. Forward migration; do NOT amend
-- 2026-09-02's deployed execution-evidence foundation.
-- psql/autocommit only: the index is built concurrently.
\set ON_ERROR_STOP on
SET lock_timeout = '3s';
SET search_path TO public;

CREATE TABLE IF NOT EXISTS public.follower_copy_episodes (
    id                      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account          TEXT NOT NULL,
    follower_account        TEXT NOT NULL,
    canonical_contract      TEXT NOT NULL,
    source_trade_id         TEXT NOT NULL,
    source_entry_at         TIMESTAMPTZ NOT NULL,
    source_entry_id         TEXT,
    source_exit_at          TIMESTAMPTZ,
    source_exit_id          TEXT,
    follower_entry_at       TIMESTAMPTZ,
    follower_entry_id       TEXT,
    follower_exit_at        TIMESTAMPTZ,
    follower_exit_id        TEXT,
    follower_window_start   TIMESTAMPTZ NOT NULL,
    follower_window_end     TIMESTAMPTZ,
    state                   TEXT NOT NULL,
    causal_classification   TEXT,
    evidence                JSONB NOT NULL,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT follower_copy_episodes_route_present CHECK (
        BTRIM(source_account) <> '' AND BTRIM(follower_account) <> ''
        AND BTRIM(canonical_contract) <> '' AND BTRIM(source_trade_id) <> ''
    ),
    CONSTRAINT follower_copy_episodes_state_known CHECK (
        state IN ('open', 'copy_pass', 'follower_missed_roundtrip')
    ),
    CONSTRAINT follower_copy_episodes_terminal_evidence CHECK (
        state = 'open' OR source_exit_at IS NOT NULL
    ),
    CONSTRAINT follower_copy_episodes_missed_causal CHECK (
        state <> 'follower_missed_roundtrip'
        OR causal_classification = 'source_open_follower_flat_then_source_exit_without_follower_entry'
    ),
    CONSTRAINT follower_copy_episodes_time_order CHECK (
        (source_exit_at IS NULL OR source_exit_at >= source_entry_at)
        AND (follower_entry_at IS NULL OR follower_entry_at >= follower_window_start)
        AND (follower_exit_at IS NULL OR follower_entry_at IS NOT NULL)
        AND (follower_exit_at IS NULL OR follower_exit_at >= follower_entry_at)
        AND (follower_window_end IS NULL OR follower_window_end >= follower_window_start)
    ),
    CONSTRAINT follower_copy_episodes_identity UNIQUE (
        source_account, follower_account, canonical_contract, source_trade_id, source_entry_at
    )
);

COMMENT ON TABLE public.follower_copy_episodes IS
    '#1659 settled source/follower copy evidence. terminal follower_missed_roundtrip rows are immutable audit evidence and must never be generically resolved by later flat reads.';

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_follower_copy_episodes_open_route
    ON public.follower_copy_episodes (source_account, follower_account, canonical_contract, source_entry_at)
    WHERE state = 'open';

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_follower_copy_episodes_missed_created
    ON public.follower_copy_episodes (created_at DESC)
    WHERE state = 'follower_missed_roundtrip';

-- Fail loudly if an old interrupted deployment left a same-named object with an
-- incompatible shape. CREATE TABLE IF NOT EXISTS is not validation.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.follower_copy_episodes'::regclass
          AND conname = 'follower_copy_episodes_identity' AND contype = 'u'
    ) THEN
        RAISE EXCEPTION '#1659 refused: follower_copy_episodes identity constraint missing';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'follower_copy_episodes'
          AND column_name = 'evidence' AND data_type = 'jsonb' AND is_nullable = 'NO'
    ) THEN
        RAISE EXCEPTION '#1659 refused: follower_copy_episodes.evidence must be NOT NULL jsonb';
    END IF;
END
$$;

-- A halt is route-scoped rather than source-trade-scoped: a missed source trade
-- must continue to block the next ENTRY on that exact route after a restart.
-- It is append/update-only for the executor role; only a verified rearm changes
-- the active state, and that evidence remains durable.
CREATE TABLE IF NOT EXISTS public.follower_copy_route_halts (
    source_account        TEXT NOT NULL,
    follower_account      TEXT NOT NULL,
    canonical_contract    TEXT NOT NULL,
    source_trade_id       TEXT NOT NULL,
    source_entry_at       TIMESTAMPTZ NOT NULL,
    reason                TEXT NOT NULL,
    evidence              JSONB NOT NULL,
    halted_at             TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    rearmed_at            TIMESTAMPTZ,
    rearmed_by            TEXT,
    rearm_evidence        TEXT,
    -- The active-row design reactivates a verified route atomically on a
    -- later incident.  Keep each verification in append-only JSON history so
    -- reactivation never destroys the prior rearm audit.
    rearm_history         JSONB NOT NULL DEFAULT '[]'::jsonb,

    CONSTRAINT follower_copy_route_halts_pkey PRIMARY KEY (
        source_account, follower_account, canonical_contract
    ),
    CONSTRAINT follower_copy_route_halts_route_present CHECK (
        BTRIM(source_account) <> '' AND BTRIM(follower_account) <> ''
        AND BTRIM(canonical_contract) <> '' AND BTRIM(source_trade_id) <> ''
    ),
    CONSTRAINT follower_copy_route_halts_reason_known CHECK (
        reason = 'source_open_follower_flat_then_source_exit_without_follower_entry'
    ),
    CONSTRAINT follower_copy_route_halts_verified_rearm CHECK (
        (rearmed_at IS NULL AND rearmed_by IS NULL AND rearm_evidence IS NULL)
        OR (
            rearmed_at IS NOT NULL AND BTRIM(rearmed_by) <> ''
            AND BTRIM(rearm_evidence) <> ''
        )
    ),
    CONSTRAINT follower_copy_route_halts_rearm_history_array CHECK (
        jsonb_typeof(rearm_history) = 'array'
    )
);

COMMENT ON TABLE public.follower_copy_route_halts IS
    '#1659 durable exact source/follower/contract ENTRY halt. Flat reads and alert acknowledgement cannot clear it; only a documented verified rearm can.';

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_follower_copy_route_halts_active
    ON public.follower_copy_route_halts (source_account, follower_account, canonical_contract)
    WHERE rearmed_at IS NULL;

-- The executor persists/loads its own audit evidence but has neither DDL nor
-- DELETE authority. ralph is the deployed executor database role.
DO $runtime_grant$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
        RAISE EXCEPTION '#1659 refused: executor role ralph does not exist for route-halt DCL';
    END IF;
    IF to_regclass('public.follower_copy_episodes_id_seq') IS NULL THEN
        RAISE EXCEPTION '#1659 refused: follower_copy_episodes identity sequence is missing';
    END IF;
    GRANT USAGE ON SCHEMA public TO ralph;
    REVOKE ALL PRIVILEGES ON TABLE public.follower_copy_episodes, public.follower_copy_route_halts FROM ralph;
    REVOKE ALL PRIVILEGES ON SEQUENCE public.follower_copy_episodes_id_seq FROM ralph;
    GRANT SELECT, INSERT, UPDATE ON TABLE public.follower_copy_episodes, public.follower_copy_route_halts TO ralph;
    -- Identity inserts require sequence USAGE in addition to table INSERT.
    GRANT USAGE, SELECT ON SEQUENCE public.follower_copy_episodes_id_seq TO ralph;
END
$runtime_grant$;

-- Validate re-application against the complete durable halt contract. The
-- validation deliberately checks the primary key scope and verified-rearm
-- check, not just table existence.
DO $validate_halts$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.follower_copy_route_halts'::regclass
           AND conname = 'follower_copy_route_halts_pkey' AND contype = 'p'
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.follower_copy_route_halts'::regclass
           AND conname = 'follower_copy_route_halts_verified_rearm' AND contype = 'c'
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.follower_copy_route_halts'::regclass
           AND conname = 'follower_copy_route_halts_rearm_history_array' AND contype = 'c'
    ) THEN
        RAISE EXCEPTION '#1659 refused: route halt key or verified-rearm constraint missing';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM (VALUES
              ('source_trade_id', 'text', true),
              ('source_entry_at', 'timestamp with time zone', true),
              ('reason', 'text', true),
              ('evidence', 'jsonb', true),
              ('rearmed_at', 'timestamp with time zone', false),
              ('rearmed_by', 'text', false),
              ('rearm_evidence', 'text', false),
              ('rearm_history', 'jsonb', true)
          ) AS required(column_name, expected_type, expected_not_null)
          LEFT JOIN pg_attribute attribute
            ON attribute.attrelid = 'public.follower_copy_route_halts'::regclass
           AND attribute.attname = required.column_name
           AND attribute.attnum > 0 AND NOT attribute.attisdropped
         WHERE attribute.attnum IS NULL
            OR format_type(attribute.atttypid, attribute.atttypmod) <> required.expected_type
            OR attribute.attnotnull IS DISTINCT FROM required.expected_not_null
    ) THEN
        RAISE EXCEPTION '#1659 refused: durable route-halt column contract is incompatible';
    END IF;
END
$validate_halts$;

RESET lock_timeout;
