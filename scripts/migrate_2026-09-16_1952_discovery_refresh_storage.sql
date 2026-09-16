-- #1952: bounded, append-only storage for the daily discovery publication.
--
-- This migration deliberately does not write winners, scores, assignments, or
-- any execution/account table.  Discovery workers receive one narrowly scoped
-- NOLOGIN capability: they can create an attempt, append bounded JSONB batches,
-- and ask the database to reconcile and atomically commit one publication.
-- They cannot insert into or update any table directly.
\set ON_ERROR_STOP on
BEGIN;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
SET LOCAL search_path = pg_catalog, public;
SET LOCAL lock_timeout = '3s';

DO $$
BEGIN
    IF to_regclass('public.discovery_evidence_publications') IS NULL THEN
        RAISE EXCEPTION '#1952 requires migrate_2026-09-15_1930_discovery_publication.sql first';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.discovery_refresh_attempts (
    attempt_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    idempotency_key TEXT NOT NULL UNIQUE,
    source_revision TEXT NOT NULL,
    source_snapshot_id TEXT NOT NULL,
    source_snapshot_hash TEXT NOT NULL,
    data_as_of TIMESTAMPTZ NOT NULL,
    inventory_hash TEXT NOT NULL,
    expected_item_count INTEGER NOT NULL,
    expected_batch_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'staging',
    requested_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    started_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    finished_at TIMESTAMPTZ,
    committed_publication_id UUID,
    failure_code TEXT,
    failure_detail TEXT,
    metadata JSONB NOT NULL DEFAULT '{}'::JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT discovery_refresh_attempts_source_hash_hex
        CHECK (source_snapshot_hash ~ '^[a-f0-9]{64}$'),
    CONSTRAINT discovery_refresh_attempts_inventory_hash_hex
        CHECK (inventory_hash ~ '^[a-f0-9]{64}$'),
    CONSTRAINT discovery_refresh_attempts_item_count_nonnegative
        CHECK (expected_item_count >= 0),
    CONSTRAINT discovery_refresh_attempts_batch_count_nonnegative
        CHECK (expected_batch_count >= 0),
    CONSTRAINT discovery_refresh_attempts_metadata_object
        CHECK (jsonb_typeof(metadata) = 'object'),
    CONSTRAINT discovery_refresh_attempts_status_known
        CHECK (status IN ('staging', 'committed', 'failed', 'stale', 'noop')),
    CONSTRAINT discovery_refresh_attempts_finished_state
        CHECK ((status = 'staging' AND finished_at IS NULL)
            OR (status <> 'staging' AND finished_at IS NOT NULL)),
    CONSTRAINT discovery_refresh_attempts_commit_identity
        CHECK ((status = 'committed') = (committed_publication_id IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS public.discovery_refresh_staging_batches (
    batch_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    attempt_id UUID NOT NULL
        REFERENCES public.discovery_refresh_attempts(attempt_id) ON DELETE RESTRICT,
    batch_no INTEGER NOT NULL,
    items JSONB NOT NULL,
    item_count INTEGER NOT NULL,
    batch_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT discovery_refresh_staging_batches_no_positive
        CHECK (batch_no > 0),
    CONSTRAINT discovery_refresh_staging_batches_items_array
        CHECK (jsonb_typeof(items) = 'array'),
    CONSTRAINT discovery_refresh_staging_batches_count_matches
        CHECK (item_count = jsonb_array_length(items)),
    CONSTRAINT discovery_refresh_staging_batches_hash_hex
        CHECK (batch_hash ~ '^[a-f0-9]{64}$'),
    CONSTRAINT discovery_refresh_staging_batches_attempt_batch_unique
        UNIQUE (attempt_id, batch_no)
);

-- Retryable capture/publish/retention failures are an append-only event
-- surface.  Recording an event must never transition the resumable staging
-- attempt to a terminal status; the refresh worker can resume the same
-- attempt after the underlying fault is repaired.
CREATE TABLE IF NOT EXISTS public.discovery_refresh_failures (
    failure_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    attempt_id UUID
        REFERENCES public.discovery_refresh_attempts(attempt_id) ON DELETE RESTRICT,
    run_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    failure_code TEXT NOT NULL,
    failure_detail TEXT,
    retryable BOOLEAN NOT NULL DEFAULT true,
    metadata JSONB NOT NULL DEFAULT '{}'::JSONB,
    failed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT discovery_refresh_failures_run_id_bounded
        CHECK (length(btrim(run_id)) BETWEEN 1 AND 256),
    CONSTRAINT discovery_refresh_failures_stage_known
        CHECK (stage IN ('capture', 'publish', 'retention')),
    CONSTRAINT discovery_refresh_failures_code_bounded
        CHECK (length(btrim(failure_code)) BETWEEN 1 AND 128),
    CONSTRAINT discovery_refresh_failures_detail_bounded
        CHECK (failure_detail IS NULL OR length(failure_detail) <= 8192),
    CONSTRAINT discovery_refresh_failures_metadata_object
        CHECK (jsonb_typeof(metadata) = 'object'),
    CONSTRAINT discovery_refresh_failures_metadata_bounded
        CHECK (pg_column_size(metadata) <= 65536)
);
CREATE INDEX IF NOT EXISTS discovery_refresh_failures_failed_at_idx
    ON public.discovery_refresh_failures (failed_at DESC, failure_id DESC);
CREATE INDEX IF NOT EXISTS discovery_refresh_failures_run_id_idx
    ON public.discovery_refresh_failures (run_id, failed_at DESC, failure_id DESC);
CREATE INDEX IF NOT EXISTS discovery_refresh_failures_attempt_idx
    ON public.discovery_refresh_failures (attempt_id, failed_at DESC, failure_id DESC);

-- A normalized read surface is retained beside the legacy whole-payload table.
-- `item` is the immutable contract row; selector columns are deliberately
-- duplicated for indexed filtering and deterministic pagination.
CREATE TABLE IF NOT EXISTS public.discovery_publication_items (
    publication_id UUID NOT NULL
        REFERENCES public.discovery_evidence_publications(publication_id) ON DELETE RESTRICT,
    item_key TEXT NOT NULL,
    winner_id TEXT,
    selector_firm TEXT,
    selector_goal TEXT,
    selector_product TEXT,
    selector_plan TEXT,
    selector_account_type TEXT,
    selector_drawdown_type TEXT,
    selector_platform TEXT,
    selector_instrument TEXT,
    selector_session TEXT,
    selector_account_size INTEGER,
    rank INTEGER NOT NULL,
    item_hash TEXT NOT NULL,
    item JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (publication_id, item_key),
    CONSTRAINT discovery_publication_items_key_nonempty
        CHECK (length(btrim(item_key)) > 0),
    CONSTRAINT discovery_publication_items_rank_nonnegative
        CHECK (rank >= 0),
    CONSTRAINT discovery_publication_items_hash_hex
        CHECK (item_hash ~ '^[a-f0-9]{64}$'),
    CONSTRAINT discovery_publication_items_object
        CHECK (jsonb_typeof(item) = 'object')
);
ALTER TABLE public.discovery_publication_items
    ADD COLUMN IF NOT EXISTS selector_goal TEXT;
DROP INDEX IF EXISTS public.discovery_publication_items_selector_idx;
CREATE INDEX IF NOT EXISTS discovery_publication_items_rank_idx
    ON public.discovery_publication_items (publication_id, rank, item_key);
CREATE INDEX IF NOT EXISTS discovery_publication_items_selector_idx
    ON public.discovery_publication_items
       (publication_id, selector_firm, selector_goal, selector_product, selector_plan, rank, item_key);
CREATE INDEX IF NOT EXISTS discovery_publication_items_winner_idx
    ON public.discovery_publication_items (winner_id, publication_id, rank);
-- One winner may appear for many products, but a publication may not contain
-- two rows for the same winner/product identity.  COALESCE makes this
-- defensive against legacy NULLs as well as new rows (new rows are validated
-- by the commit function).
CREATE UNIQUE INDEX IF NOT EXISTS discovery_publication_items_winner_product_uniq
    ON public.discovery_publication_items
       (publication_id, COALESCE(winner_id, ''), COALESCE(selector_firm, ''),
        COALESCE(selector_product, ''), COALESCE(selector_plan, ''),
        COALESCE(selector_account_size, 0));

CREATE TABLE IF NOT EXISTS public.discovery_publication_commits (
    publication_id UUID PRIMARY KEY
        REFERENCES public.discovery_evidence_publications(publication_id) ON DELETE RESTRICT,
    attempt_id UUID NOT NULL UNIQUE
        REFERENCES public.discovery_refresh_attempts(attempt_id) ON DELETE RESTRICT,
    source_as_of TIMESTAMPTZ NOT NULL,
    source_snapshot_hash TEXT NOT NULL,
    item_count INTEGER NOT NULL,
    manifest_hash TEXT NOT NULL,
    committed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT discovery_publication_commits_source_hash_hex
        CHECK (source_snapshot_hash ~ '^[a-f0-9]{64}$'),
    CONSTRAINT discovery_publication_commits_manifest_hash_hex
        CHECK (manifest_hash ~ '^[a-f0-9]{64}$'),
    CONSTRAINT discovery_publication_commits_item_count_nonnegative
        CHECK (item_count >= 0)
);
CREATE INDEX IF NOT EXISTS discovery_publication_commits_latest_idx
    ON public.discovery_publication_commits (source_as_of DESC, committed_at DESC, publication_id DESC);

CREATE TABLE IF NOT EXISTS public.discovery_refresh_batch_receipts (
    batch_id UUID NOT NULL,
    attempt_id UUID NOT NULL
        REFERENCES public.discovery_refresh_attempts(attempt_id) ON DELETE RESTRICT,
    batch_no INTEGER NOT NULL,
    item_count INTEGER NOT NULL,
    batch_hash TEXT NOT NULL,
    staged_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (attempt_id, batch_no),
    CONSTRAINT discovery_refresh_batch_receipts_count_positive CHECK (item_count >= 0),
    CONSTRAINT discovery_refresh_batch_receipts_hash_hex CHECK (batch_hash ~ '^[a-f0-9]{64}$')
);
ALTER TABLE public.discovery_refresh_batch_receipts
    ADD COLUMN IF NOT EXISTS batch_id UUID;
-- The column backfill below is a one-time schema upgrade; the immutable
-- trigger is recreated with the canonical definition below.
DROP TRIGGER IF EXISTS discovery_refresh_batch_receipts_immutable ON public.discovery_refresh_batch_receipts;
DO $$
BEGIN
    -- Receipts created by an earlier #1952 draft had no batch_id.  Their
    -- staging payload is already gone, so an original UUID cannot be
    -- reconstructed; assign a one-time immutable lineage ID rather than
    -- making an otherwise safe migration reapply fail forever.
    UPDATE public.discovery_refresh_batch_receipts
       SET batch_id = gen_random_uuid()
     WHERE batch_id IS NULL;
    ALTER TABLE public.discovery_refresh_batch_receipts ALTER COLUMN batch_id SET NOT NULL;
END $$;

CREATE TABLE IF NOT EXISTS public.discovery_publication_archive_receipts (
    publication_id UUID PRIMARY KEY
        REFERENCES public.discovery_evidence_publications(publication_id) ON DELETE RESTRICT,
    item_count INTEGER NOT NULL,
    manifest_hash TEXT NOT NULL,
    artifact_sha256 TEXT NOT NULL,
    archived_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    reason TEXT NOT NULL DEFAULT 'hot-tier-retention-v1',
    CONSTRAINT discovery_publication_archive_count_nonnegative CHECK (item_count >= 0),
    CONSTRAINT discovery_publication_archive_manifest_hex CHECK (manifest_hash ~ '^[a-f0-9]{64}$'),
    CONSTRAINT discovery_publication_archive_artifact_hex CHECK (artifact_sha256 ~ '^[a-f0-9]{64}$')
);

COMMENT ON TABLE public.discovery_refresh_attempts IS
    '#1952 immutable run identity and lifecycle for one frozen discovery inventory.';
COMMENT ON TABLE public.discovery_refresh_staging_batches IS
    '#1952 append-only bounded batches; workers never receive direct table INSERT privilege.';
COMMENT ON TABLE public.discovery_refresh_failures IS
    '#1952 append-only retryable capture/publish/retention failure events; never terminalizes a resumable attempt.';
COMMENT ON TABLE public.discovery_publication_items IS
    '#1952 normalized immutable publication rows with indexed selector and rank columns.';
COMMENT ON TABLE public.discovery_publication_commits IS
    '#1952 one atomic publication commit per attempt; source freshness is checked at commit time.';
COMMENT ON TABLE public.discovery_refresh_batch_receipts IS
    '#1952 immutable batch lineage retained after transient staging payload cleanup.';
COMMENT ON TABLE public.discovery_publication_archive_receipts IS
    '#1952 append-only receipt for normalized rows moved out of the two-publication hot tier.';

CREATE OR REPLACE FUNCTION public.reject_1952_publication_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
BEGIN
    IF TG_OP = 'DELETE'
       AND current_setting('ralph.discovery_storage_cleanup', true) = 'on'
       AND TG_TABLE_NAME IN ('discovery_refresh_staging_batches', 'discovery_publication_items') THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION '#1952 publication storage is append-only: % on % is forbidden',
        TG_OP, TG_TABLE_NAME USING ERRCODE = '55006';
END;
$$;

DROP TRIGGER IF EXISTS discovery_refresh_staging_batches_immutable ON public.discovery_refresh_staging_batches;
CREATE TRIGGER discovery_refresh_staging_batches_immutable
    BEFORE UPDATE OR DELETE ON public.discovery_refresh_staging_batches
    FOR EACH ROW EXECUTE FUNCTION public.reject_1952_publication_mutation();
DROP TRIGGER IF EXISTS discovery_refresh_staging_batches_no_truncate ON public.discovery_refresh_staging_batches;
CREATE TRIGGER discovery_refresh_staging_batches_no_truncate
    BEFORE TRUNCATE ON public.discovery_refresh_staging_batches
    FOR EACH STATEMENT EXECUTE FUNCTION public.reject_1952_publication_mutation();

DROP TRIGGER IF EXISTS discovery_refresh_failures_immutable ON public.discovery_refresh_failures;
CREATE TRIGGER discovery_refresh_failures_immutable
    BEFORE UPDATE OR DELETE ON public.discovery_refresh_failures
    FOR EACH ROW EXECUTE FUNCTION public.reject_1952_publication_mutation();
DROP TRIGGER IF EXISTS discovery_refresh_failures_no_truncate ON public.discovery_refresh_failures;
CREATE TRIGGER discovery_refresh_failures_no_truncate
    BEFORE TRUNCATE ON public.discovery_refresh_failures
    FOR EACH STATEMENT EXECUTE FUNCTION public.reject_1952_publication_mutation();

DROP TRIGGER IF EXISTS discovery_publication_items_immutable ON public.discovery_publication_items;
CREATE TRIGGER discovery_publication_items_immutable
    BEFORE UPDATE OR DELETE ON public.discovery_publication_items
    FOR EACH ROW EXECUTE FUNCTION public.reject_1952_publication_mutation();
DROP TRIGGER IF EXISTS discovery_publication_items_no_truncate ON public.discovery_publication_items;
CREATE TRIGGER discovery_publication_items_no_truncate
    BEFORE TRUNCATE ON public.discovery_publication_items
    FOR EACH STATEMENT EXECUTE FUNCTION public.reject_1952_publication_mutation();

DROP TRIGGER IF EXISTS discovery_publication_commits_immutable ON public.discovery_publication_commits;
CREATE TRIGGER discovery_publication_commits_immutable
    BEFORE UPDATE OR DELETE ON public.discovery_publication_commits
    FOR EACH ROW EXECUTE FUNCTION public.reject_1952_publication_mutation();
DROP TRIGGER IF EXISTS discovery_publication_commits_no_truncate ON public.discovery_publication_commits;
CREATE TRIGGER discovery_publication_commits_no_truncate
    BEFORE TRUNCATE ON public.discovery_publication_commits
    FOR EACH STATEMENT EXECUTE FUNCTION public.reject_1952_publication_mutation();

DROP TRIGGER IF EXISTS discovery_refresh_batch_receipts_immutable ON public.discovery_refresh_batch_receipts;
CREATE TRIGGER discovery_refresh_batch_receipts_immutable
    BEFORE UPDATE OR DELETE ON public.discovery_refresh_batch_receipts
    FOR EACH ROW EXECUTE FUNCTION public.reject_1952_publication_mutation();
DROP TRIGGER IF EXISTS discovery_refresh_batch_receipts_no_truncate ON public.discovery_refresh_batch_receipts;
CREATE TRIGGER discovery_refresh_batch_receipts_no_truncate
    BEFORE TRUNCATE ON public.discovery_refresh_batch_receipts
    FOR EACH STATEMENT EXECUTE FUNCTION public.reject_1952_publication_mutation();
DROP TRIGGER IF EXISTS discovery_publication_archive_receipts_immutable ON public.discovery_publication_archive_receipts;
CREATE TRIGGER discovery_publication_archive_receipts_immutable
    BEFORE UPDATE OR DELETE ON public.discovery_publication_archive_receipts
    FOR EACH ROW EXECUTE FUNCTION public.reject_1952_publication_mutation();
DROP TRIGGER IF EXISTS discovery_publication_archive_receipts_no_truncate ON public.discovery_publication_archive_receipts;
CREATE TRIGGER discovery_publication_archive_receipts_no_truncate
    BEFORE TRUNCATE ON public.discovery_publication_archive_receipts
    FOR EACH STATEMENT EXECUTE FUNCTION public.reject_1952_publication_mutation();

-- Attempts are mutable only through their lifecycle function. Identity and
-- source fields cannot be changed, and terminal attempts cannot be reopened.
CREATE OR REPLACE FUNCTION public.guard_1952_refresh_attempt_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION '#1952 refresh attempts are append-only' USING ERRCODE = '55006';
    END IF;
    IF NEW.attempt_id IS DISTINCT FROM OLD.attempt_id
       OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
       OR NEW.source_revision IS DISTINCT FROM OLD.source_revision
       OR NEW.source_snapshot_id IS DISTINCT FROM OLD.source_snapshot_id
       OR NEW.source_snapshot_hash IS DISTINCT FROM OLD.source_snapshot_hash
       OR NEW.data_as_of IS DISTINCT FROM OLD.data_as_of
       OR NEW.inventory_hash IS DISTINCT FROM OLD.inventory_hash
       OR NEW.expected_item_count IS DISTINCT FROM OLD.expected_item_count
       OR NEW.expected_batch_count IS DISTINCT FROM OLD.expected_batch_count
       OR NEW.requested_at IS DISTINCT FROM OLD.requested_at
       OR NEW.started_at IS DISTINCT FROM OLD.started_at
       OR NEW.created_at IS DISTINCT FROM OLD.created_at
       OR NEW.metadata IS DISTINCT FROM OLD.metadata THEN
        RAISE EXCEPTION '#1952 refresh attempt identity is immutable' USING ERRCODE = '55006';
    END IF;
    IF OLD.status <> 'staging' THEN
        RAISE EXCEPTION '#1952 terminal refresh attempt cannot be changed' USING ERRCODE = '55006';
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS discovery_refresh_attempts_identity_guard ON public.discovery_refresh_attempts;
CREATE TRIGGER discovery_refresh_attempts_identity_guard
    BEFORE UPDATE OR DELETE ON public.discovery_refresh_attempts
    FOR EACH ROW EXECUTE FUNCTION public.guard_1952_refresh_attempt_mutation();

-- Trigger functions are owner-owned implementation details, never callable
-- capabilities.  Keep PostgreSQL's default PUBLIC EXECUTE off explicitly.
REVOKE ALL ON FUNCTION public.reject_1952_publication_mutation() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.guard_1952_refresh_attempt_mutation() FROM PUBLIC;

CREATE OR REPLACE FUNCTION public.ralph_create_discovery_refresh_attempt(
    p_idempotency_key TEXT,
    p_source_revision TEXT,
    p_source_snapshot_id TEXT,
    p_source_snapshot_hash TEXT,
    p_data_as_of TIMESTAMPTZ,
    p_inventory_hash TEXT,
    p_expected_item_count INTEGER,
    p_expected_batch_count INTEGER DEFAULT 0,
    p_metadata JSONB DEFAULT '{}'::JSONB
) RETURNS UUID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
SET statement_timeout = '30s'
AS $$
DECLARE
    existing public.discovery_refresh_attempts%ROWTYPE;
    created UUID;
BEGIN
    IF NULLIF(btrim(p_idempotency_key), '') IS NULL
       OR NULLIF(btrim(p_source_revision), '') IS NULL
       OR NULLIF(btrim(p_source_snapshot_id), '') IS NULL
       OR p_source_snapshot_hash !~ '^[a-f0-9]{64}$'
       OR p_inventory_hash !~ '^[a-f0-9]{64}$'
       OR p_data_as_of IS NULL
       OR p_expected_item_count IS NULL OR p_expected_item_count < 0
       OR p_expected_batch_count IS NULL OR p_expected_batch_count < 0
       OR p_metadata IS NULL OR jsonb_typeof(p_metadata) <> 'object' THEN
        RAISE EXCEPTION '#1952 refresh attempt identity is incomplete' USING ERRCODE = '22023';
    END IF;
    IF p_expected_item_count > 2000000 OR p_expected_batch_count > 10000 THEN
        RAISE EXCEPTION '#1952 refresh attempt exceeds bounded publication limits' USING ERRCODE = '22000';
    END IF;
    IF pg_column_size(p_metadata) > 1048576 THEN
        RAISE EXCEPTION '#1952 refresh attempt metadata exceeds the 1 MiB bound' USING ERRCODE = '22000';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1952-discovery-refresh', 0));
    SELECT * INTO existing
      FROM public.discovery_refresh_attempts
     WHERE idempotency_key = p_idempotency_key
     FOR UPDATE;
    IF FOUND THEN
        IF existing.source_revision IS DISTINCT FROM p_source_revision
           OR existing.source_snapshot_id IS DISTINCT FROM p_source_snapshot_id
           OR existing.source_snapshot_hash IS DISTINCT FROM p_source_snapshot_hash
           OR existing.data_as_of IS DISTINCT FROM p_data_as_of
           OR existing.inventory_hash IS DISTINCT FROM p_inventory_hash
           OR existing.expected_item_count IS DISTINCT FROM p_expected_item_count
           OR existing.expected_batch_count IS DISTINCT FROM p_expected_batch_count
           OR existing.metadata IS DISTINCT FROM p_metadata THEN
            RAISE EXCEPTION '#1952 idempotency key already has a different attempt identity' USING ERRCODE = '22000';
        END IF;
        RETURN existing.attempt_id;
    END IF;
    INSERT INTO public.discovery_refresh_attempts
      (idempotency_key, source_revision, source_snapshot_id, source_snapshot_hash,
       data_as_of, inventory_hash, expected_item_count, expected_batch_count, metadata)
    VALUES
      (p_idempotency_key, p_source_revision, p_source_snapshot_id, p_source_snapshot_hash,
       p_data_as_of, p_inventory_hash, p_expected_item_count, p_expected_batch_count, p_metadata)
    RETURNING attempt_id INTO created;
    RETURN created;
END;
$$;

CREATE OR REPLACE FUNCTION public.ralph_stage_discovery_refresh_batch(
    p_attempt_id UUID,
    p_batch_no INTEGER,
    p_items JSONB
) RETURNS UUID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
SET statement_timeout = '30s'
AS $$
DECLARE
    attempt public.discovery_refresh_attempts%ROWTYPE;
    prior public.discovery_refresh_staging_batches%ROWTYPE;
    n INTEGER;
    staged INTEGER;
    computed_batch_hash TEXT;
    result UUID;
BEGIN
    IF p_attempt_id IS NULL OR p_batch_no IS NULL OR p_batch_no <= 0
       OR p_items IS NULL OR jsonb_typeof(p_items) <> 'array' THEN
        RAISE EXCEPTION '#1952 staging batch requires a positive number and JSONB array' USING ERRCODE = '22023';
    END IF;
    n := jsonb_array_length(p_items);
    IF n > 500 THEN
        RAISE EXCEPTION '#1952 staging batch exceeds the 500-item bound' USING ERRCODE = '22000';
    END IF;
    IF pg_column_size(p_items) > 33554432 THEN
        RAISE EXCEPTION '#1952 staging batch exceeds the 32 MiB byte bound' USING ERRCODE = '22000';
    END IF;
    computed_batch_hash := encode(digest(p_items::TEXT, 'sha256'), 'hex');
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1952-discovery-refresh', 0));
    SELECT * INTO attempt FROM public.discovery_refresh_attempts
     WHERE attempt_id = p_attempt_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION '#1952 unknown refresh attempt %', p_attempt_id USING ERRCODE = '22023';
    END IF;
    IF attempt.status <> 'staging' THEN
        IF attempt.status = 'committed' AND EXISTS (
            SELECT 1 FROM public.discovery_refresh_batch_receipts r
             WHERE r.attempt_id = p_attempt_id AND r.batch_no = p_batch_no
               AND r.item_count = n AND r.batch_hash = computed_batch_hash
        ) THEN
            SELECT r.batch_id INTO result
              FROM public.discovery_refresh_batch_receipts r
             WHERE r.attempt_id = p_attempt_id AND r.batch_no = p_batch_no;
            RETURN result;
        END IF;
        RAISE EXCEPTION '#1952 refresh attempt % is not staging (status %)', p_attempt_id, attempt.status USING ERRCODE = '55006';
    END IF;
    SELECT * INTO prior FROM public.discovery_refresh_staging_batches
     WHERE attempt_id = p_attempt_id AND batch_no = p_batch_no;
    IF FOUND THEN
        IF prior.batch_hash IS DISTINCT FROM computed_batch_hash OR prior.items IS DISTINCT FROM p_items THEN
            RAISE EXCEPTION '#1952 batch % is already staged with different content', p_batch_no USING ERRCODE = '22000';
        END IF;
        RETURN prior.batch_id;
    END IF;
    SELECT COALESCE(sum(item_count), 0)::INTEGER INTO staged
      FROM public.discovery_refresh_staging_batches WHERE attempt_id = p_attempt_id;
    IF staged + n > attempt.expected_item_count THEN
        RAISE EXCEPTION '#1952 staged item count % exceeds expected count %', staged + n, attempt.expected_item_count USING ERRCODE = '22000';
    END IF;
    INSERT INTO public.discovery_refresh_staging_batches
      (attempt_id, batch_no, items, item_count, batch_hash)
    VALUES (p_attempt_id, p_batch_no, p_items, n, computed_batch_hash)
    RETURNING batch_id INTO result;
    RETURN result;
END;
$$;

CREATE OR REPLACE FUNCTION public.ralph_fail_discovery_refresh_attempt(
    p_attempt_id UUID, p_failure_code TEXT, p_failure_detail TEXT DEFAULT NULL
) RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
SET statement_timeout = '30s'
AS $$
BEGIN
    IF NULLIF(btrim(p_failure_code), '') IS NULL THEN
        RAISE EXCEPTION '#1952 failure code is required' USING ERRCODE = '22023';
    END IF;
    UPDATE public.discovery_refresh_attempts
       SET status = 'failed', finished_at = clock_timestamp(),
           failure_code = p_failure_code, failure_detail = p_failure_detail
     WHERE attempt_id = p_attempt_id AND status = 'staging';
    RETURN FOUND;
END;
$$;

CREATE OR REPLACE FUNCTION public.ralph_record_discovery_refresh_failure(
    p_attempt_id UUID,
    p_run_id TEXT,
    p_stage TEXT,
    p_failure_code TEXT,
    p_failure_detail TEXT DEFAULT NULL,
    p_retryable BOOLEAN DEFAULT true,
    p_metadata JSONB DEFAULT '{}'::JSONB
) RETURNS UUID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
SET statement_timeout = '30s'
AS $$
DECLARE
    recorded UUID;
BEGIN
    IF p_attempt_id IS NOT NULL
       AND NOT EXISTS (
           SELECT 1 FROM public.discovery_refresh_attempts
            WHERE attempt_id = p_attempt_id
       ) THEN
        RAISE EXCEPTION '#1952 failure event references an unknown refresh attempt %', p_attempt_id
            USING ERRCODE = '22023';
    END IF;
    IF NULLIF(btrim(p_run_id), '') IS NULL OR length(p_run_id) > 256
       OR p_stage NOT IN ('capture', 'publish', 'retention')
       OR NULLIF(btrim(p_failure_code), '') IS NULL OR length(p_failure_code) > 128
       OR (p_failure_detail IS NOT NULL AND length(p_failure_detail) > 8192)
       OR p_retryable IS NULL
       OR p_metadata IS NULL OR jsonb_typeof(p_metadata) <> 'object'
       OR pg_column_size(p_metadata) > 65536 THEN
        RAISE EXCEPTION '#1952 failure event exceeds a bounded field or metadata contract'
            USING ERRCODE = '22023';
    END IF;
    INSERT INTO public.discovery_refresh_failures
        (attempt_id, run_id, stage, failure_code, failure_detail, retryable, metadata)
    VALUES
        (p_attempt_id, btrim(p_run_id), p_stage, btrim(p_failure_code),
         p_failure_detail, p_retryable, p_metadata)
    RETURNING failure_id INTO recorded;
    RETURN recorded;
END;
$$;

CREATE OR REPLACE FUNCTION public.ralph_discovery_refresh_manifest(
    p_attempt_id UUID
) RETURNS TEXT
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, public
SET statement_timeout = '30s'
AS $$
    -- Each batch hash covers its JSONB array.  The ordered envelope covers
    -- batch position and item count without assembling a multi-gigabyte JSON
    -- payload in memory merely to hash it.
    SELECT COALESCE(
      (SELECT encode(digest(string_agg(
          b.batch_no::TEXT || ':' || b.item_count::TEXT || ':' || b.batch_hash,
          E'\n' ORDER BY b.batch_no), 'sha256'), 'hex')
         FROM public.discovery_refresh_staging_batches b
        WHERE b.attempt_id = p_attempt_id
       HAVING count(*) > 0),
      (SELECT c.manifest_hash FROM public.discovery_publication_commits c
        WHERE c.attempt_id = p_attempt_id),
      encode(digest('', 'sha256'), 'hex'))
$$;

CREATE OR REPLACE FUNCTION public.ralph_commit_discovery_publication(
    p_attempt_id UUID,
    p_publication_id UUID,
    p_contract_version TEXT,
    p_policy_version TEXT,
    p_policy JSONB,
    p_population JSONB,
    p_manifest_hash TEXT
) RETURNS UUID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
SET statement_timeout = '60s'
AS $$
DECLARE
    attempt public.discovery_refresh_attempts%ROWTYPE;
    prior_commit public.discovery_publication_commits%ROWTYPE;
    prior_source_as_of TIMESTAMPTZ;
    prior_source_hash TEXT;
    batch_count INTEGER;
    staged_count INTEGER;
    n INTEGER;
    expected_population_count INTEGER;
    population_inventory_count INTEGER;
    population_published_count INTEGER;
    population_excluded_count INTEGER;
    population_accounted_count INTEGER;
    population_scenario_excluded_count INTEGER;
    population_product_count INTEGER;
    population_failed_count INTEGER;
    population_unprocessed_count INTEGER;
    calculated_hash TEXT;
BEGIN
    IF p_attempt_id IS NULL OR p_publication_id IS NULL
       OR p_contract_version <> 'discovery-evidence/v2'
       OR p_policy_version <> 'account-fit-profitability/v1'
       OR p_policy IS NULL OR jsonb_typeof(p_policy) <> 'object'
       OR p_population IS NULL OR jsonb_typeof(p_population) <> 'object'
       OR p_manifest_hash !~ '^[a-f0-9]{64}$' THEN
        RAISE EXCEPTION '#1952 publication commit identity is incomplete' USING ERRCODE = '22023';
    END IF;
    IF p_policy->>'version' IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION '#1952 policy payload/version mismatch' USING ERRCODE = '22023';
    END IF;
    IF pg_column_size(p_policy) > 1048576 OR pg_column_size(p_population) > 1048576 THEN
        RAISE EXCEPTION '#1952 publication metadata exceeds the 1 MiB bound' USING ERRCODE = '22000';
    END IF;
    IF COALESCE(p_population->>'candidate_count', '') !~ '^[0-9]+$'
       OR COALESCE(p_population->>'winner_inventory_count', '') !~ '^[0-9]+$'
       OR COALESCE(p_population->>'published_winner_count', '') !~ '^[0-9]+$'
       OR COALESCE(p_population->>'winner_excluded_count', '') !~ '^[0-9]+$'
       OR COALESCE(p_population->>'accounted_winner_count', '') !~ '^[0-9]+$'
       OR COALESCE(p_population->>'scenario_excluded_count', '') !~ '^[0-9]+$'
       OR COALESCE(p_population->>'product_catalog_count', '') !~ '^[0-9]+$'
       OR COALESCE(p_population->>'failed_count', '') !~ '^[0-9]+$'
       OR COALESCE(p_population->>'unprocessed_count', '') !~ '^[0-9]+$' THEN
        RAISE EXCEPTION '#1952 population reconciliation fields are required' USING ERRCODE = '22023';
    END IF;
    expected_population_count := (p_population->>'candidate_count')::INTEGER;
    population_inventory_count := (p_population->>'winner_inventory_count')::INTEGER;
    population_published_count := (p_population->>'published_winner_count')::INTEGER;
    population_excluded_count := (p_population->>'winner_excluded_count')::INTEGER;
    population_accounted_count := (p_population->>'accounted_winner_count')::INTEGER;
    population_scenario_excluded_count := (p_population->>'scenario_excluded_count')::INTEGER;
    population_product_count := (p_population->>'product_catalog_count')::INTEGER;
    population_failed_count := (p_population->>'failed_count')::INTEGER;
    population_unprocessed_count := (p_population->>'unprocessed_count')::INTEGER;
    IF population_published_count + population_excluded_count <> population_inventory_count
       OR population_accounted_count <> population_inventory_count
       OR population_product_count < 1 OR population_product_count > 100
       OR expected_population_count::BIGINT + population_scenario_excluded_count::BIGINT
            <> (population_published_count::BIGINT * population_product_count::BIGINT)
       OR population_failed_count <> 0 OR population_unprocessed_count <> 0 THEN
        RAISE EXCEPTION '#1952 population winner/product reconciliation failed' USING ERRCODE = '22000';
    END IF;
    IF jsonb_typeof(p_population->'product_candidate_counts') <> 'object' THEN
        RAISE EXCEPTION '#1952 product catalog candidate counts are required' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1952-discovery-refresh', 0));
    SELECT * INTO attempt FROM public.discovery_refresh_attempts
     WHERE attempt_id = p_attempt_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION '#1952 unknown refresh attempt %', p_attempt_id USING ERRCODE = '22023';
    END IF;
    SELECT * INTO prior_commit FROM public.discovery_publication_commits
     WHERE attempt_id = p_attempt_id;
    IF FOUND THEN
        IF prior_commit.publication_id IS DISTINCT FROM p_publication_id
           OR prior_commit.manifest_hash IS DISTINCT FROM p_manifest_hash THEN
            RAISE EXCEPTION '#1952 attempt already committed with a different publication identity' USING ERRCODE = '22000';
        END IF;
        RETURN prior_commit.publication_id;
    END IF;
    IF attempt.status <> 'staging' THEN
        RAISE EXCEPTION '#1952 refresh attempt % is not staging (status %)', p_attempt_id, attempt.status USING ERRCODE = '55006';
    END IF;
    IF attempt.metadata->>'publication_id' IS DISTINCT FROM p_publication_id::TEXT THEN
        RAISE EXCEPTION '#1952 publication id does not match the frozen attempt' USING ERRCODE = '22000';
    END IF;
    -- Bootstrap deliberately fences only against v2 commits.  Legacy v1
    -- publications have an older as_of meaning (capture/publication time),
    -- not the immutable source generation identity used by this writer; they
    -- must not prevent the first normalized v2 publication from landing.
    SELECT c.source_as_of, c.source_snapshot_hash
      INTO prior_source_as_of, prior_source_hash
      FROM public.discovery_publication_commits c
     ORDER BY c.source_as_of DESC, c.committed_at DESC, c.publication_id DESC
     LIMIT 1;
    IF prior_source_as_of IS NOT NULL
       AND (attempt.data_as_of < prior_source_as_of
         OR (attempt.data_as_of = prior_source_as_of AND attempt.source_snapshot_hash IS DISTINCT FROM prior_source_hash)) THEN
        RAISE EXCEPTION '#1952 stale discovery writer: source %/% is older than committed source %/%',
            attempt.data_as_of, attempt.source_snapshot_hash, prior_source_as_of, prior_source_hash USING ERRCODE = '55006';
    END IF;
    SELECT count(*)::INTEGER, COALESCE(sum(item_count), 0)::INTEGER
      INTO batch_count, staged_count
      FROM public.discovery_refresh_staging_batches WHERE attempt_id = p_attempt_id;
    IF batch_count <> attempt.expected_batch_count
       OR staged_count <> attempt.expected_item_count
       OR expected_population_count <> attempt.expected_item_count THEN
        RAISE EXCEPTION '#1952 staging reconciliation failed: batches %/% items %/% population %',
            batch_count, attempt.expected_batch_count, staged_count, attempt.expected_item_count, expected_population_count USING ERRCODE = '22000';
    END IF;
    IF EXISTS (
        SELECT 1 FROM generate_series(1, attempt.expected_batch_count) AS expected(batch_no)
        WHERE NOT EXISTS (
            SELECT 1 FROM public.discovery_refresh_staging_batches b
             WHERE b.attempt_id = p_attempt_id AND b.batch_no = expected.batch_no
        )
    ) THEN
        RAISE EXCEPTION '#1952 staging batches are not contiguous' USING ERRCODE = '22000';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM public.discovery_refresh_staging_batches b
          CROSS JOIN LATERAL jsonb_array_elements(b.items) AS e(item)
         WHERE jsonb_typeof(e.item) <> 'object'
            OR NULLIF(btrim(e.item->>'item_key'), '') IS NULL
            OR NULLIF(btrim(e.item->>'winner_id'), '') IS NULL
            OR COALESCE(e.item->>'rank', '') !~ '^[0-9]+$'
            OR jsonb_typeof(e.item->'selector') <> 'object'
            OR jsonb_typeof(e.item->'item') <> 'object'
            OR COALESCE(e.item->'selector'->>'account_size', '') !~ '^[1-9][0-9]*$'
            OR NULLIF(btrim(e.item->'selector'->>'firm'), '') IS NULL
            OR NULLIF(btrim(e.item->'selector'->>'goal'), '') IS NULL
            OR NULLIF(btrim(e.item->'selector'->>'product'), '') IS NULL
            OR NULLIF(btrim(e.item->'selector'->>'plan'), '') IS NULL
            OR NULLIF(btrim(e.item->'selector'->>'account_type'), '') IS NULL
            OR NULLIF(btrim(e.item->'selector'->>'drawdown_type'), '') IS NULL
            OR NULLIF(btrim(e.item->'selector'->>'platform'), '') IS NULL
            OR NULLIF(btrim(e.item->'selector'->>'instrument'), '') IS NULL
            OR NULLIF(btrim(e.item->'selector'->>'session'), '') IS NULL
            OR e.item->'item'->>'candidate_id' IS DISTINCT FROM e.item->>'item_key'
            OR e.item->'item'->>'winner_id' IS DISTINCT FROM e.item->>'winner_id'
            OR jsonb_typeof(e.item->'item'->'objective'->'positive') <> 'boolean'
            OR e.item->'item'->'product'->>'firm' IS DISTINCT FROM e.item->'selector'->>'firm'
            OR e.item->'item'->'product'->>'goal' IS DISTINCT FROM e.item->'selector'->>'goal'
            OR e.item->'item'->'product'->>'product' IS DISTINCT FROM e.item->'selector'->>'product'
            OR e.item->'item'->'product'->>'plan' IS DISTINCT FROM e.item->'selector'->>'plan'
            OR e.item->'item'->'product'->>'account_type' IS DISTINCT FROM e.item->'selector'->>'account_type'
            OR e.item->'item'->'product'->>'drawdown_type' IS DISTINCT FROM e.item->'selector'->>'drawdown_type'
            OR e.item->'item'->'product'->>'platform' IS DISTINCT FROM e.item->'selector'->>'platform'
            OR e.item->'item'->'strategy'->>'instrument' IS DISTINCT FROM e.item->'selector'->>'instrument'
            OR e.item->'item'->'strategy'->>'session' IS DISTINCT FROM e.item->'selector'->>'session'
    ) THEN
        RAISE EXCEPTION '#1952 staging contains malformed publication items' USING ERRCODE = '22023';
    END IF;
    IF EXISTS (
        SELECT e.item->>'item_key'
          FROM public.discovery_refresh_staging_batches b
          CROSS JOIN LATERAL jsonb_array_elements(b.items) AS e(item)
         GROUP BY e.item->>'item_key' HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION '#1952 staging contains duplicate item_key values' USING ERRCODE = '22000';
    END IF;
    IF EXISTS (
        SELECT e.item->>'rank'
          FROM public.discovery_refresh_staging_batches b
          CROSS JOIN LATERAL jsonb_array_elements(b.items) AS e(item)
         WHERE (e.item->>'rank')::INTEGER > 0
         GROUP BY e.item->>'rank' HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION '#1952 staging contains duplicate positive ranks' USING ERRCODE = '22000';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM jsonb_each_text(p_population->'product_candidate_counts') AS expected(firm, expected_count)
         WHERE expected.expected_count !~ '^[0-9]+$'
            OR expected.expected_count::INTEGER <> (
                SELECT count(*)::INTEGER
                  FROM public.discovery_refresh_staging_batches b
                  CROSS JOIN LATERAL jsonb_array_elements(b.items) AS e(item)
                 WHERE b.attempt_id = p_attempt_id
                   AND e.item->'selector'->>'firm' = expected.firm
            )
    ) OR EXISTS (
        SELECT 1
          FROM public.discovery_refresh_staging_batches b
          CROSS JOIN LATERAL jsonb_array_elements(b.items) AS e(item)
         WHERE b.attempt_id = p_attempt_id
           AND NOT (p_population->'product_candidate_counts' ? (e.item->'selector'->>'firm'))
    ) THEN
        RAISE EXCEPTION '#1952 product catalog candidate counts do not reconcile with staged rows' USING ERRCODE = '22000';
    END IF;
    SELECT count(*)::INTEGER INTO n
      FROM (
        SELECT DISTINCT e.item->'selector'->>'firm', e.item->'selector'->>'product',
               e.item->'selector'->>'plan', e.item->'selector'->>'account_size'
          FROM public.discovery_refresh_staging_batches b
          CROSS JOIN LATERAL jsonb_array_elements(b.items) AS e(item)
         WHERE b.attempt_id = p_attempt_id
      ) AS product_identities;
    IF n > population_product_count THEN
        RAISE EXCEPTION '#1952 staged product identities exceed declared product catalog' USING ERRCODE = '22000';
    END IF;
    SELECT public.ralph_discovery_refresh_manifest(p_attempt_id)
      INTO calculated_hash;
    IF calculated_hash IS DISTINCT FROM p_manifest_hash THEN
        RAISE EXCEPTION '#1952 manifest hash does not reconcile with staged items' USING ERRCODE = '22000';
    END IF;
    INSERT INTO public.discovery_evidence_publications
      (publication_id, contract_version, policy_version, published_at, as_of,
       source_revision, source_snapshot_id, source_snapshot_hash, candidate_count, payload)
    VALUES
      (p_publication_id, p_contract_version, p_policy_version, clock_timestamp(), attempt.data_as_of,
       attempt.source_revision, attempt.source_snapshot_id, attempt.source_snapshot_hash,
       attempt.expected_item_count,
       jsonb_build_object(
         'contract_version', p_contract_version,
         'publication_id', p_publication_id::TEXT,
         'as_of', attempt.data_as_of,
         'source', COALESCE(attempt.metadata->'source', '{}'::jsonb)
                   || jsonb_build_object('revision', attempt.source_revision,
                                         'snapshot_id', attempt.source_snapshot_id,
                                         'snapshot_hash', attempt.source_snapshot_hash),
         'policy', p_policy,
         'population', p_population,
         'refresh', COALESCE(attempt.metadata->'refresh', '{}'::jsonb),
         'storage', jsonb_build_object('kind', 'normalized_rows/v1',
                                       'manifest_hash', calculated_hash)
       ));
    INSERT INTO public.discovery_publication_items
      (publication_id, item_key, winner_id, selector_firm, selector_goal, selector_product,
       selector_plan, selector_account_type, selector_drawdown_type,
       selector_platform, selector_instrument, selector_session,
       selector_account_size, rank, item_hash, item)
    SELECT p_publication_id, e.item->>'item_key', e.item->>'winner_id',
           e.item->'selector'->>'firm', e.item->'selector'->>'goal', e.item->'selector'->>'product',
           e.item->'selector'->>'plan', e.item->'selector'->>'account_type',
           e.item->'selector'->>'drawdown_type', e.item->'selector'->>'platform',
           e.item->'selector'->>'instrument', e.item->'selector'->>'session',
           NULLIF(e.item->'selector'->>'account_size', '')::INTEGER,
           (e.item->>'rank')::INTEGER,
           encode(digest((e.item->'item')::TEXT, 'sha256'), 'hex'), e.item->'item'
      FROM public.discovery_refresh_staging_batches b
      CROSS JOIN LATERAL jsonb_array_elements(b.items) AS e(item)
     WHERE b.attempt_id = p_attempt_id;
    INSERT INTO public.discovery_publication_commits
      (publication_id, attempt_id, source_as_of, source_snapshot_hash,
       item_count, manifest_hash)
    VALUES
      (p_publication_id, p_attempt_id, attempt.data_as_of, attempt.source_snapshot_hash,
       attempt.expected_item_count, p_manifest_hash);
    INSERT INTO public.discovery_refresh_batch_receipts
      (batch_id, attempt_id, batch_no, item_count, batch_hash, staged_at)
    SELECT batch_id, attempt_id, batch_no, item_count, batch_hash, created_at
      FROM public.discovery_refresh_staging_batches
     WHERE attempt_id = p_attempt_id
     ORDER BY batch_no;
    UPDATE public.discovery_refresh_attempts
       SET status = 'committed', finished_at = clock_timestamp(),
           committed_publication_id = p_publication_id
     WHERE attempt_id = p_attempt_id;
    -- Staging payloads are transient by design.  Their ordered identities are
    -- now immutable in batch receipts and the commit manifest; normalized rows
    -- and the checksummed gzip artifact hold the query/audit evidence.
    PERFORM set_config('ralph.discovery_storage_cleanup', 'on', true);
    DELETE FROM public.discovery_refresh_staging_batches WHERE attempt_id = p_attempt_id;
    RETURN p_publication_id;
END;
$$;

DROP FUNCTION IF EXISTS public.ralph_prune_discovery_publication_hot_tier();
CREATE OR REPLACE FUNCTION public.ralph_prune_discovery_publication_hot_tier(
    p_publication_id UUID,
    p_artifact_sha256 TEXT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
SET statement_timeout = '5min'
AS $$
DECLARE
    candidate RECORD;
    prior public.discovery_publication_archive_receipts%ROWTYPE;
    retained_count CONSTANT INTEGER := 2;
    actual_count INTEGER;
BEGIN
    IF p_publication_id IS NULL OR p_artifact_sha256 !~ '^[a-f0-9]{64}$' THEN
        RAISE EXCEPTION '#1952 archive target and artifact SHA256 are required' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('ralph-1952-discovery-refresh', 0));
    SELECT * INTO prior
      FROM public.discovery_publication_archive_receipts
     WHERE publication_id = p_publication_id;
    IF FOUND THEN
        IF prior.artifact_sha256 IS DISTINCT FROM p_artifact_sha256 THEN
            RAISE EXCEPTION '#1952 archive retry artifact hash does not match prior receipt' USING ERRCODE = '22000';
        END IF;
        RETURN true;
    END IF;
    WITH hot AS (
        SELECT recent.publication_id
          FROM public.discovery_evidence_publications recent
          JOIN public.discovery_publication_commits recent_commit USING (publication_id)
         ORDER BY recent.published_at DESC, recent.publication_id DESC
         LIMIT retained_count
    )
    SELECT p.publication_id, c.item_count, c.manifest_hash,
           a.status, a.committed_publication_id,
           a.metadata->'source'->>'artifact_sha256' AS source_artifact_sha256,
           a.metadata->'refresh'->>'artifact_sha256' AS refresh_artifact_sha256,
           (hot.publication_id IS NOT NULL) AS is_hot
      INTO candidate
      FROM public.discovery_evidence_publications p
      JOIN public.discovery_publication_commits c USING (publication_id)
      JOIN public.discovery_refresh_attempts a ON a.attempt_id = c.attempt_id
      LEFT JOIN hot ON hot.publication_id = p.publication_id
     WHERE p.publication_id = p_publication_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION '#1952 archive target % is not a committed v2 publication' , p_publication_id USING ERRCODE = '22023';
    END IF;
    IF candidate.status <> 'committed'
       OR candidate.committed_publication_id IS DISTINCT FROM p_publication_id THEN
        RAISE EXCEPTION '#1952 archive target % is not a completed publication' , p_publication_id USING ERRCODE = '22000';
    END IF;
    IF candidate.is_hot THEN
        RAISE EXCEPTION '#1952 archive target % is within the two-publication hot tier' , p_publication_id USING ERRCODE = '55006';
    END IF;
    IF candidate.source_artifact_sha256 IS DISTINCT FROM p_artifact_sha256
       OR candidate.refresh_artifact_sha256 IS DISTINCT FROM p_artifact_sha256 THEN
        RAISE EXCEPTION '#1952 supplied artifact SHA256 does not match the frozen publication metadata' USING ERRCODE = '22000';
    END IF;
    SELECT count(*)::INTEGER INTO actual_count
      FROM public.discovery_publication_items
     WHERE publication_id = p_publication_id;
    IF actual_count <> candidate.item_count THEN
        RAISE EXCEPTION '#1952 archive count mismatch for publication %: %/%',
            p_publication_id, actual_count, candidate.item_count USING ERRCODE = '22000';
    END IF;
    INSERT INTO public.discovery_publication_archive_receipts
      (publication_id, item_count, manifest_hash, artifact_sha256)
    VALUES
      (p_publication_id, candidate.item_count, candidate.manifest_hash, p_artifact_sha256);
    PERFORM set_config('ralph.discovery_storage_cleanup', 'on', true);
    DELETE FROM public.discovery_publication_items
     WHERE publication_id = p_publication_id;
    RETURN true;
END;
$$;

-- The capability role is intentionally not a login, owner, superuser, or
-- membership source.  A deployment may grant this capability to a dedicated
-- service identity separately; this migration never grants it to the money
-- path's broad application role.
DO $$
DECLARE
    role_oid OID;
    retention_role_oid OID;
    bad_owner TEXT;
BEGIN
    SELECT oid INTO role_oid FROM pg_roles WHERE rolname = 'ralph_discovery_publication_writer';
    IF role_oid IS NULL THEN
        CREATE ROLE ralph_discovery_publication_writer
            NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
        SELECT oid INTO role_oid FROM pg_roles WHERE rolname = 'ralph_discovery_publication_writer';
    ELSE
        IF EXISTS (SELECT 1 FROM pg_roles WHERE oid = role_oid
                   AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                        OR rolinherit OR rolreplication OR rolbypassrls)) THEN
            RAISE EXCEPTION '#1952 existing capability role has unsafe attributes';
        END IF;
    END IF;
    SELECT c.relname INTO bad_owner
      FROM pg_class c
     WHERE c.relowner = role_oid
       AND c.relname IN ('live_strategies','prop_farm_accounts','orders','live_orders','live_positions','execution_intents')
     LIMIT 1;
    IF bad_owner IS NOT NULL THEN
        RAISE EXCEPTION '#1952 capability role owns money-path table %', bad_owner;
    END IF;
    SELECT oid INTO retention_role_oid FROM pg_roles WHERE rolname = 'ralph_discovery_retention_writer';
    IF retention_role_oid IS NULL THEN
        CREATE ROLE ralph_discovery_retention_writer
            NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
        SELECT oid INTO retention_role_oid FROM pg_roles WHERE rolname = 'ralph_discovery_retention_writer';
    ELSE
        IF EXISTS (SELECT 1 FROM pg_roles WHERE oid = retention_role_oid
                   AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                        OR rolinherit OR rolreplication OR rolbypassrls)) THEN
            RAISE EXCEPTION '#1952 existing retention role has unsafe attributes';
        END IF;
    END IF;
    SELECT c.relname INTO bad_owner
      FROM pg_class c
     WHERE c.relowner = retention_role_oid
       AND c.relname IN ('live_strategies','prop_farm_accounts','orders','live_orders','live_positions','execution_intents')
     LIMIT 1;
    IF bad_owner IS NOT NULL THEN
        RAISE EXCEPTION '#1952 retention role owns money-path table %', bad_owner;
    END IF;
END $$;

REVOKE ALL ON TABLE public.discovery_refresh_attempts,
    public.discovery_refresh_staging_batches, public.discovery_publication_items,
    public.discovery_publication_commits, public.discovery_refresh_batch_receipts,
    public.discovery_publication_archive_receipts, public.discovery_refresh_failures
    FROM PUBLIC, ralph_discovery_publication_writer, ralph_discovery_retention_writer;
REVOKE ALL ON FUNCTION public.ralph_create_discovery_refresh_attempt(text,text,text,text,timestamptz,text,integer,integer,jsonb),
    public.ralph_stage_discovery_refresh_batch(uuid,integer,jsonb),
    public.ralph_fail_discovery_refresh_attempt(uuid,text,text),
    public.ralph_record_discovery_refresh_failure(uuid,text,text,text,text,boolean,jsonb),
    public.ralph_discovery_refresh_manifest(uuid),
    public.ralph_commit_discovery_publication(uuid,uuid,text,text,jsonb,jsonb,text)
    FROM PUBLIC, ralph_discovery_publication_writer, ralph_discovery_retention_writer;
REVOKE ALL ON FUNCTION public.ralph_record_discovery_refresh_failure(uuid,text,text,text,text,boolean,jsonb)
    FROM PUBLIC;
REVOKE ALL ON FUNCTION public.ralph_prune_discovery_publication_hot_tier(uuid,text)
    FROM PUBLIC, ralph_discovery_publication_writer, ralph_discovery_retention_writer;
GRANT USAGE ON SCHEMA public TO ralph_discovery_publication_writer, ralph_discovery_retention_writer;
GRANT EXECUTE ON FUNCTION public.ralph_create_discovery_refresh_attempt(text,text,text,text,timestamptz,text,integer,integer,jsonb),
    public.ralph_stage_discovery_refresh_batch(uuid,integer,jsonb),
    public.ralph_fail_discovery_refresh_attempt(uuid,text,text),
    public.ralph_record_discovery_refresh_failure(uuid,text,text,text,text,boolean,jsonb),
    public.ralph_discovery_refresh_manifest(uuid),
    public.ralph_commit_discovery_publication(uuid,uuid,text,text,jsonb,jsonb,text)
    TO ralph_discovery_publication_writer;
GRANT EXECUTE ON FUNCTION public.ralph_prune_discovery_publication_hot_tier(uuid,text)
    TO ralph_discovery_retention_writer;

-- Readers may query the normalized surface; the writer still has no SELECT or
-- table privilege and can only use the five SECURITY DEFINER entry points.
DO $$
DECLARE role_name TEXT;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['ralph', 'dora_ro'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format('GRANT SELECT ON public.discovery_refresh_attempts, public.discovery_publication_items, public.discovery_publication_commits, public.discovery_refresh_batch_receipts, public.discovery_publication_archive_receipts, public.discovery_refresh_failures TO %I', role_name);
        END IF;
    END LOOP;
END $$;

-- Explicit negative grants are a defense-in-depth check for a future role
-- membership mistake.  No capability role may mutate money-path tables.
DO $$
DECLARE table_name TEXT;
    role_name TEXT;
    has_mutation BOOLEAN;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['ralph_discovery_publication_writer', 'ralph_discovery_retention_writer'] LOOP
      FOREACH table_name IN ARRAY ARRAY[
        'live_strategies','prop_farm_accounts','orders','live_orders',
        'live_positions','execution_intents','nt_executions','nt_order_events'
    ] LOOP
        IF to_regclass('public.' || table_name) IS NOT NULL THEN
            EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE public.%I FROM %I', table_name, role_name);
            EXECUTE format('SELECT has_table_privilege(%L, %L, %L)',
                role_name, 'public.' || table_name, 'INSERT,UPDATE,DELETE,TRUNCATE') INTO has_mutation;
            IF has_mutation THEN
                RAISE EXCEPTION '#1952 capability role retains mutation privilege on money-path table % for %', table_name, role_name;
            END IF;
        END IF;
      END LOOP;
    END LOOP;
END $$;

-- The failure event is writable only through its SECURITY DEFINER recorder;
-- neither capability role may bypass its bounds/triggers with direct DML.
DO $$
DECLARE role_name TEXT;
    has_mutation BOOLEAN;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['ralph_discovery_publication_writer', 'ralph_discovery_retention_writer'] LOOP
        EXECUTE format('SELECT has_table_privilege(%L, %L, %L)',
            role_name, 'public.discovery_refresh_failures',
            'INSERT,UPDATE,DELETE,TRUNCATE') INTO has_mutation;
        IF has_mutation THEN
            RAISE EXCEPTION '#1952 capability role retains direct failure-event DML privilege for %', role_name;
        END IF;
    END LOOP;
END $$;

-- Prove that all writer entry points are SECURITY DEFINER and that their
-- definitions do not contain a money-path write.  This catches accidental
-- broadening during a future CREATE OR REPLACE edit.
DO $$
DECLARE fn REGPROCEDURE; src TEXT;
BEGIN
    FOREACH fn IN ARRAY ARRAY[
        'public.ralph_create_discovery_refresh_attempt(text,text,text,text,timestamptz,text,integer,integer,jsonb)'::REGPROCEDURE,
        'public.ralph_stage_discovery_refresh_batch(uuid,integer,jsonb)'::REGPROCEDURE,
        'public.ralph_fail_discovery_refresh_attempt(uuid,text,text)'::REGPROCEDURE,
        'public.ralph_record_discovery_refresh_failure(uuid,text,text,text,text,boolean,jsonb)'::REGPROCEDURE,
        'public.ralph_discovery_refresh_manifest(uuid)'::REGPROCEDURE,
        'public.ralph_commit_discovery_publication(uuid,uuid,text,text,jsonb,jsonb,text)'::REGPROCEDURE,
        'public.ralph_prune_discovery_publication_hot_tier(uuid,text)'::REGPROCEDURE
    ] LOOP
        SELECT pg_get_functiondef(fn) INTO src;
        IF NOT EXISTS (SELECT 1 FROM pg_proc WHERE oid = fn AND prosecdef) THEN
            RAISE EXCEPTION '#1952 writer function % is not SECURITY DEFINER', fn;
        END IF;
        IF src ~* '(insert|update|delete)[[:space:]]+(into[[:space:]]+)?(public\.)?(live_strategies|prop_farm_accounts|orders|live_orders|live_positions|execution_intents|nt_executions|nt_order_events)' THEN
            RAISE EXCEPTION '#1952 writer function % contains a money-path mutation', fn;
        END IF;
    END LOOP;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'public.discovery_refresh_staging_batches'::regclass AND tgname = 'discovery_refresh_staging_batches_immutable')
       OR NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'public.discovery_publication_items'::regclass AND tgname = 'discovery_publication_items_immutable')
       OR NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'public.discovery_publication_commits'::regclass AND tgname = 'discovery_publication_commits_immutable')
       OR NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'public.discovery_refresh_batch_receipts'::regclass AND tgname = 'discovery_refresh_batch_receipts_immutable')
       OR NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'public.discovery_refresh_failures'::regclass AND tgname = 'discovery_refresh_failures_immutable')
       OR NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'public.discovery_publication_archive_receipts'::regclass AND tgname = 'discovery_publication_archive_receipts_immutable')
       OR NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'public.discovery_refresh_attempts'::regclass AND tgname = 'discovery_refresh_attempts_identity_guard') THEN
        RAISE EXCEPTION '#1952 immutable publication/attempt triggers are missing';
    END IF;
END $$;

COMMIT;
