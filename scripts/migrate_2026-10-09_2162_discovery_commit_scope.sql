-- #2162: scope discovery publication commit validation to its own attempt,
-- and retire superseded staging attempts so orphans cannot accumulate.
--
-- Root cause: three IF EXISTS validations in ralph_commit_discovery_publication
-- (#1952: malformed items, duplicate item_key, duplicate positive rank) scanned
-- every row of discovery_refresh_staging_batches instead of only p_attempt_id.
-- Failed commits roll back, so their staging payloads were never deleted; by
-- 2026-10-09 54 orphaned attempts (~37k batches, 21 GB) made every commit
-- either collide (duplicate item_key) or exceed the publisher's 120 s timeout.
--
-- Both functions are byte-for-byte the deployed #1952 bodies (verified against
-- pg_get_functiondef on ralph-live, 2026-10-09) except:
--   * commit: the three validation scans add `b.attempt_id = p_attempt_id`
--     (every other staging scan in the function was already scoped);
--   * create: the INSERT path retires older `staging` attempts to `stale` and
--     deletes staging batches of terminal, uncommitted attempts.
-- `stale` is already allowed by discovery_refresh_attempts_status_known, and
-- the identity guard permits staging -> terminal transitions, so no schema
-- change is needed.  Ownership, ACLs, SECURITY DEFINER and proconfig are kept
-- (CREATE OR REPLACE preserves owner/ACL; the grants below re-assert them).
--
-- Apply as `postgres`.  ORDER: run
-- scripts/migrations/2162_cleanup_orphaned_discovery_staging.sql first (or at
-- least before the next refresh attempt is created): otherwise the first new
-- attempt deletes the whole 21 GB backlog inside its create call.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = pg_catalog, public;
SET LOCAL lock_timeout = '5s';

DO $$
BEGIN
    IF to_regprocedure('public.ralph_commit_discovery_publication(uuid,uuid,text,text,jsonb,jsonb,text)') IS NULL
       OR to_regprocedure('public.ralph_create_discovery_refresh_attempt(text,text,text,text,timestamptz,text,integer,integer,jsonb)') IS NULL THEN
        RAISE EXCEPTION '#2162 requires migrate_2026-09-16_1952_discovery_refresh_storage.sql first';
    END IF;
END $$;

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
    prior_cleanup TEXT;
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
    -- #2162: a new attempt supersedes every older attempt that is still
    -- staging.  Only one writer runs at a time (the service wrapper holds a
    -- flock, and every lifecycle call serializes on the advisory lock taken
    -- above), so anything still `staging` here is the residue of a crashed or
    -- timed-out run whose commit rolled back.  Retire those strictly older
    -- attempts to the existing terminal `stale` status (fencing them from any
    -- later stage/commit), then drop the transient staging payloads of every
    -- terminal, uncommitted attempt.  Committed attempts already deleted their
    -- payloads; their immutable batch receipts and manifest are untouched.
    -- The idempotent-resume path above returns before reaching this block, so
    -- resuming the newest run never retires itself.
    UPDATE public.discovery_refresh_attempts a
       SET status = 'stale', finished_at = clock_timestamp(),
           failure_code = 'superseded',
           failure_detail = format('#2162 superseded by refresh attempt %s', created)
     WHERE a.status = 'staging'
       AND a.attempt_id <> created
       AND a.created_at < (SELECT n.created_at FROM public.discovery_refresh_attempts n
                            WHERE n.attempt_id = created);
    prior_cleanup := current_setting('ralph.discovery_storage_cleanup', true);
    PERFORM set_config('ralph.discovery_storage_cleanup', 'on', true);
    DELETE FROM public.discovery_refresh_staging_batches b
     USING public.discovery_refresh_attempts a
     WHERE a.attempt_id = b.attempt_id
       AND a.attempt_id <> created
       AND a.status IN ('failed', 'stale', 'noop');
    PERFORM set_config('ralph.discovery_storage_cleanup', COALESCE(prior_cleanup, ''), true);
    RETURN created;
END;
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
         WHERE b.attempt_id = p_attempt_id
           AND (jsonb_typeof(e.item) <> 'object'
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
            OR e.item->'item'->'strategy'->>'session' IS DISTINCT FROM e.item->'selector'->>'session')
    ) THEN
        RAISE EXCEPTION '#1952 staging contains malformed publication items' USING ERRCODE = '22023';
    END IF;
    IF EXISTS (
        SELECT e.item->>'item_key'
          FROM public.discovery_refresh_staging_batches b
          CROSS JOIN LATERAL jsonb_array_elements(b.items) AS e(item)
         WHERE b.attempt_id = p_attempt_id
         GROUP BY e.item->>'item_key' HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION '#1952 staging contains duplicate item_key values' USING ERRCODE = '22000';
    END IF;
    IF EXISTS (
        SELECT e.item->>'rank'
          FROM public.discovery_refresh_staging_batches b
          CROSS JOIN LATERAL jsonb_array_elements(b.items) AS e(item)
         WHERE b.attempt_id = p_attempt_id
           AND (e.item->>'rank')::INTEGER > 0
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

-- Re-assert the #1952 capability grants.  The publication writer is the only
-- caller; the broad `ralph` application role deliberately has no EXECUTE on
-- these writer entry points (#1952 design), so it is not granted here.
REVOKE ALL ON FUNCTION public.ralph_create_discovery_refresh_attempt(text,text,text,text,timestamptz,text,integer,integer,jsonb),
    public.ralph_commit_discovery_publication(uuid,uuid,text,text,jsonb,jsonb,text)
    FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph_discovery_publication_writer') THEN
        GRANT EXECUTE ON FUNCTION public.ralph_create_discovery_refresh_attempt(text,text,text,text,timestamptz,text,integer,integer,jsonb),
            public.ralph_commit_discovery_publication(uuid,uuid,text,text,jsonb,jsonb,text)
            TO ralph_discovery_publication_writer;
    END IF;
END $$;

-- Catalog proof: still SECURITY DEFINER with the original proconfig, no
-- money-path DML, and no unscoped staging scan left in the commit body.
DO $$
DECLARE fn REGPROCEDURE; src TEXT;
BEGIN
    FOREACH fn IN ARRAY ARRAY[
        'public.ralph_create_discovery_refresh_attempt(text,text,text,text,timestamptz,text,integer,integer,jsonb)'::REGPROCEDURE,
        'public.ralph_commit_discovery_publication(uuid,uuid,text,text,jsonb,jsonb,text)'::REGPROCEDURE
    ] LOOP
        SELECT pg_get_functiondef(fn) INTO src;
        IF NOT EXISTS (SELECT 1 FROM pg_proc WHERE oid = fn AND prosecdef
                       AND 'search_path=pg_catalog, public' = ANY (proconfig)) THEN
            RAISE EXCEPTION '#2162 writer function % lost SECURITY DEFINER/search_path', fn;
        END IF;
        IF src ~* '(insert|update|delete)[[:space:]]+(into[[:space:]]+)?(public\.)?(live_strategies|prop_farm_accounts|orders|live_orders|live_positions|execution_intents|nt_executions|nt_order_events)' THEN
            RAISE EXCEPTION '#2162 writer function % contains a money-path mutation', fn;
        END IF;
    END LOOP;
    SELECT pg_get_functiondef('public.ralph_commit_discovery_publication(uuid,uuid,text,text,jsonb,jsonb,text)'::REGPROCEDURE) INTO src;
    IF src ~ 'FROM public\.discovery_refresh_staging_batches b[[:space:]]+CROSS JOIN LATERAL jsonb_array_elements\(b\.items\) AS e\(item\)[[:space:]]+(WHERE[[:space:]]+\(|WHERE[[:space:]]+jsonb_typeof|GROUP BY)' THEN
        RAISE EXCEPTION '#2162 commit still contains an attempt-unscoped staging scan';
    END IF;
END $$;

COMMIT;
