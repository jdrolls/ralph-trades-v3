-- Enable track_io_timing for pg_stat_* I/O timings.
-- Superuser, reload-only: ALTER SYSTEM + pg_reload_conf(). No restart.
--
-- pg_stat_statements requires shared_preload_libraries + postgres restart;
-- forbidden while live_positions.closed_at IS NULL rows exist. Follow-up
-- after a flat book: use scripts/enable_pg_stat_statements.sh
-- (gate: zero open live_positions) — issue #1824.
--
-- Connection-multiplication warning: max_connections=100, work_mem=4MB
-- already 400MB; raising globally multiplies by connections and parallel
-- workers. Do NOT set work_mem, shared_buffers, or shared_preload_libraries.
--
-- Idempotent: ALTER SYSTEM rewrites postgresql.auto.conf; safe to re-run.

\set ON_ERROR_STOP on

ALTER SYSTEM SET track_io_timing = on;
SELECT pg_reload_conf();
SHOW track_io_timing;
