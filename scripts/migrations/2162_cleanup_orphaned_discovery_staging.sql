-- #2162 one-time cleanup: retire orphaned #1952 discovery staging attempts and
-- delete their transient staging payloads (2026-10-09: 54 attempts, ~37k
-- batches, 21 GB).
--
-- Run on ralph-live as postgres, ideally while ralph-discovery-evidence-refresh
-- is between attempts (the flock'd wrapper is not mid-commit):
--
--   sudo -n -u postgres psql -d ralph -v ON_ERROR_STOP=1 \
--        -v dry_run=1 -f 2162_cleanup_orphaned_discovery_staging.sql   # report only
--   sudo -n -u postgres psql -d ralph -v ON_ERROR_STOP=1 \
--        -f 2162_cleanup_orphaned_discovery_staging.sql                # apply + VACUUM
--
-- Optional: -v min_idle="'12 hours'" (default '6 hours').
--
-- Safety: an attempt is retired only if it is still `staging`, is NOT the
-- newest attempt, was created more than :min_idle ago, AND has no staging batch
-- written within :min_idle.  The in-progress attempt is therefore never
-- touched.  Payloads are then deleted only for terminal, uncommitted attempts
-- (failed/stale/noop); committed attempts already dropped theirs, and their
-- immutable batch receipts / commits / manifests are never modified.  Attempt
-- rows themselves are append-only and kept as the audit record.
--
-- VACUUM runs after COMMIT (it cannot run inside a transaction).  Plain VACUUM
-- makes the space reusable but does not shrink the file; to return the 21 GB to
-- the OS run `VACUUM FULL public.discovery_refresh_staging_batches;` in a quiet
-- window -- it takes ACCESS EXCLUSIVE, so a concurrent refresh stage call would
-- wait on it.
\set ON_ERROR_STOP on
\if :{?min_idle}
\else
\set min_idle '''6 hours'''
\endif

BEGIN;
SET LOCAL search_path = pg_catalog, public;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30min';

CREATE TEMP TABLE _2162_retire ON COMMIT DROP AS
SELECT a.attempt_id
  FROM public.discovery_refresh_attempts a
 WHERE a.status = 'staging'
   AND a.created_at < (SELECT max(n.created_at) FROM public.discovery_refresh_attempts n)
   AND a.created_at < clock_timestamp() - :min_idle::interval
   AND NOT EXISTS (
       SELECT 1 FROM public.discovery_refresh_staging_batches b
        WHERE b.attempt_id = a.attempt_id
          AND b.created_at >= clock_timestamp() - :min_idle::interval);

\echo '#2162 before:'
SELECT a.status, count(DISTINCT a.attempt_id) AS attempts, count(b.batch_id) AS batches,
       count(DISTINCT a.attempt_id) FILTER (WHERE r.attempt_id IS NOT NULL) AS to_retire
  FROM public.discovery_refresh_attempts a
  LEFT JOIN public.discovery_refresh_staging_batches b USING (attempt_id)
  LEFT JOIN _2162_retire r USING (attempt_id)
 GROUP BY a.status ORDER BY a.status;

UPDATE public.discovery_refresh_attempts a
   SET status = 'stale', finished_at = clock_timestamp(),
       failure_code = 'superseded',
       failure_detail = '#2162 one-time orphaned staging cleanup'
  FROM _2162_retire r
 WHERE a.attempt_id = r.attempt_id
   AND a.status = 'staging';

SELECT set_config('ralph.discovery_storage_cleanup', 'on', true) AS cleanup_flag \gset
DELETE FROM public.discovery_refresh_staging_batches b
 USING public.discovery_refresh_attempts a
 WHERE a.attempt_id = b.attempt_id
   AND a.status IN ('failed', 'stale', 'noop');

\echo '#2162 after:'
SELECT a.status, count(DISTINCT a.attempt_id) AS attempts, count(b.batch_id) AS batches
  FROM public.discovery_refresh_attempts a
  LEFT JOIN public.discovery_refresh_staging_batches b USING (attempt_id)
 GROUP BY a.status ORDER BY a.status;

\if :{?dry_run}
\echo '#2162 dry run: rolling back'
ROLLBACK;
\else
COMMIT;
VACUUM (VERBOSE, ANALYZE) public.discovery_refresh_staging_batches;
\endif
