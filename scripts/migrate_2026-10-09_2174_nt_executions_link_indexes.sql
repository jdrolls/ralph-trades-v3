-- #2174 — index the durable fill → position / fill → order links.
--
-- The reconciler's originating-entry proof (_proven_entry_order_sql) runs a
-- correlated lookup on nt_executions.matched_position_id and
-- nt_executions.matched_order_id inside the exit-capacity, competitor and
-- partial-fill-sibling readers every 60 s. Neither column was indexed, so each
-- lookup was a sequential scan of the whole table.
--
-- Index-only change: no rows are rewritten. CONCURRENTLY keeps the reconciler
-- and webhook writers unblocked, so this file must NOT run inside a
-- transaction block.
--
-- Apply as postgres (table owner):
--   cat scripts/migrate_2026-10-09_2174_nt_executions_link_indexes.sql | \
--     sudo -n -u postgres psql -X -v ON_ERROR_STOP=1 -d ralph
\set ON_ERROR_STOP on
SET lock_timeout = '3s';
SET search_path TO public;

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_nt_executions_matched_position
    ON nt_executions (matched_position_id)
    WHERE matched_position_id IS NOT NULL;

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_nt_executions_matched_order
    ON nt_executions (matched_order_id)
    WHERE matched_order_id IS NOT NULL;
