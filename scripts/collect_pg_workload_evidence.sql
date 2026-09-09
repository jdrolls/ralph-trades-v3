-- collect_pg_workload_evidence.sql — workload evidence snapshot (issue #1824).
--
-- Run as the postgres superuser AFTER pg_stat_statements
-- is enabled via scripts/enable_pg_stat_statements.sh. Gotcha #99: pipe this
-- file on stdin — the postgres OS user cannot read /home/ubuntu paths:
--   sudo -n -u postgres psql -d ralph -X -v ON_ERROR_STOP=1 -f - \
--     < scripts/collect_pg_workload_evidence.sql
--
-- Re-run periodically (weekly is enough). pg_stat_statements statistics reset
-- on every server restart AND via pg_stat_statements_reset(), so each restart
-- zeroes the counters — note pg_postmaster_start_time() in section 2 when
-- interpreting a short window.
--
-- This is the instrument for the "workload evidence BEFORE any
-- shared_buffers/work_mem change" criterion: collect >= 7 days of snapshots
-- before proposing a memory change. See DATABASE_REFERENCE.md
-- "Workload Observability & Memory Tuning Rationale" for the tuning rules.

\set ON_ERROR_STOP on

\echo '=== 1. Settings snapshot ==='
SELECT name, setting, unit
FROM pg_settings
WHERE name IN ('shared_buffers','work_mem','maintenance_work_mem',
               'max_connections','shared_preload_libraries','track_io_timing',
               'effective_cache_size','max_parallel_workers_per_gather')
ORDER BY name;

\echo '=== 2. Postmaster start time + stats reset (current database) ==='
SELECT pg_postmaster_start_time() AS postmaster_start_time,
       current_database()         AS database;
-- stats_reset for this database: zeroed on server restart and pg_stat_reset.
SELECT datname, stats_reset
FROM pg_stat_database
WHERE datname = current_database();

\echo '=== 3. Top 20 statements by total_exec_time ==='
SELECT round(total_exec_time::numeric, 1) AS total_exec_ms,
       calls,
       rows,
       round(mean_exec_time::numeric, 3)   AS mean_exec_ms,
       shared_blks_read,
       shared_blks_written,
       temp_blks_written,
       left(query, 120)                    AS query_head
FROM pg_stat_statements
ORDER BY total_exec_time DESC
LIMIT 20;

\echo '=== 4. Top 15 steady-state latency outliers (mean_exec_time, calls >= 100) ==='
SELECT round(mean_exec_time::numeric, 3) AS mean_exec_ms,
       calls,
       round(total_exec_time::numeric, 1) AS total_exec_ms,
       rows,
       left(query, 120)                   AS query_head
FROM pg_stat_statements
WHERE calls >= 100
ORDER BY mean_exec_time DESC
LIMIT 15;

\echo '=== 5. work_mem spill candidates (top 10 by temp_blks_written > 0) ==='
\echo '>>> The ONLY legitimate signal for considering a work_mem raise:'
\echo '>>> persistent temp_blks_written here, with measured latency from section 4.'
SELECT temp_blks_written,
       temp_blks_read,
       calls,
       round(temp_blks_written::numeric * 8192 / nullif(calls, 0), 0) AS mean_temp_bytes_per_call,
       left(query, 120)                                               AS query_head
FROM pg_stat_statements
WHERE temp_blks_written > 0
ORDER BY temp_blks_written DESC
LIMIT 10;

\echo '=== 6. I/O timing (track_io_timing=on, #1706) ==='
SELECT datname,
       blk_read_time,
       blk_write_time,
       blks_read,
       blks_hit,
       round(100.0 * blks_hit / nullif(blks_hit + blks_read, 0), 2) AS hit_pct
FROM pg_stat_database
WHERE datname NOT LIKE 'template%';

\echo '--- pg_stat_io summary (PG16) ---'
SELECT backend_type,
       object,
       context,
       reads,
       hits,
       writes,
       evictions,
       op_bytes
FROM pg_stat_io
ORDER BY backend_type, object, context;

\echo '=== Reminder: connection multiplication ==='
\echo '>>> max_connections=100 x work_mem x plan nodes x parallel workers: a global'
\echo '>>> work_mem raise can OOM the 22GiB box that also runs the live executor.'
\echo '>>> Change ONE knob at a time, with evidence; prefer per-role/session SET.'
