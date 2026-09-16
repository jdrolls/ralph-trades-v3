"""Static contract tests for the #1952 discovery publication migration.

These checks intentionally do not connect to the production database.  The
migration's final catalog probes are the database-side checks; this test keeps
the security and bounded-batch contract visible in CI even when PostgreSQL is
not available.
"""

from pathlib import Path


MIGRATION = Path(__file__).with_name(
    "migrate_2026-09-16_1952_discovery_refresh_storage.sql"
)


def test_migration_has_normalized_append_only_storage_and_atomic_commit():
    sql = MIGRATION.read_text()
    for relation in (
        "discovery_refresh_attempts",
        "discovery_refresh_staging_batches",
        "discovery_publication_items",
        "discovery_publication_commits",
        "discovery_refresh_batch_receipts",
        "discovery_publication_archive_receipts",
        "discovery_refresh_failures",
    ):
        assert f"CREATE TABLE IF NOT EXISTS public.{relation}" in sql
    assert "PRIMARY KEY (publication_id, item_key)" in sql
    assert "selector_firm" in sql and "selector_goal" in sql and "selector_product" in sql
    assert "selector_account_size" in sql and "rank INTEGER NOT NULL" in sql
    assert "discovery_publication_items_winner_product_uniq" in sql
    assert "batch_id UUID NOT NULL" in sql
    assert "jsonb_array_length(p_items)" in sql
    assert "IF n > 500" in sql
    assert "staging batch exceeds the 32 MiB byte bound" in sql
    assert "refresh attempt metadata exceeds the 1 MiB bound" in sql
    assert "staging reconciliation failed" in sql
    assert "manifest hash does not reconcile" in sql
    assert "publication id does not match the frozen attempt" in sql
    assert "COALESCE(attempt.metadata->'source', '{}'::jsonb)" in sql
    assert "|| jsonb_build_object('revision', attempt.source_revision" in sql
    assert "INSERT INTO public.discovery_evidence_publications" in sql
    assert "INSERT INTO public.discovery_publication_items" in sql
    assert "INSERT INTO public.discovery_publication_commits" in sql
    assert "SET status = 'committed'" in sql
    assert "ralph_prune_discovery_publication_hot_tier" in sql
    assert "retained_count CONSTANT INTEGER := 2" in sql


def test_migration_has_idempotency_and_stale_writer_fences():
    sql = MIGRATION.read_text()
    assert "idempotency_key TEXT NOT NULL UNIQUE" in sql
    assert "attempt already committed with a different publication identity" in sql
    assert "stale discovery writer" in sql
    assert "pg_advisory_xact_lock(hashtextextended('ralph-1952-discovery-refresh'" in sql
    assert "FROM public.discovery_publication_commits c" in sql
    assert "Legacy v1\n" in sql
    assert "discovery_refresh_staging_batches_attempt_batch_unique" in sql
    assert "batch_id, attempt_id, batch_no, item_count" in sql


def test_writer_is_a_narrow_security_definer_and_cannot_touch_money_path():
    sql = MIGRATION.read_text()
    assert "CREATE ROLE ralph_discovery_publication_writer" in sql
    assert "CREATE ROLE ralph_discovery_retention_writer" in sql
    assert "NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT" in sql
    assert "SECURITY DEFINER" in sql
    assert "GRANT EXECUTE ON FUNCTION public.ralph_create_discovery_refresh_attempt" in sql
    assert "public.ralph_commit_discovery_publication(uuid,uuid,text,text,jsonb,jsonb,text)" in sql
    assert "REVOKE ALL ON TABLE public.discovery_refresh_attempts" in sql
    assert "REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE" in sql
    assert "has_table_privilege" in sql
    assert "contains a money-path mutation" in sql
    assert "REVOKE ALL ON FUNCTION public.reject_1952_publication_mutation() FROM PUBLIC" in sql
    assert "REVOKE ALL ON FUNCTION public.guard_1952_refresh_attempt_mutation() FROM PUBLIC" in sql
    assert "GRANT EXECUTE ON FUNCTION public.ralph_prune_discovery_publication_hot_tier(uuid,text)" in sql
    assert "TO ralph_discovery_retention_writer" in sql
    assert "FROM PUBLIC, ralph_discovery_publication_writer, ralph_discovery_retention_writer" in sql
    assert "GRANT EXECUTE ON FUNCTION public.ralph_prune_discovery_publication_hot_tier()" not in sql
    # The migration may name money-path tables in defensive revokes, but it
    # must not contain a direct DML statement against one of them.
    upper = sql.upper()
    for table in (
        "LIVE_STRATEGIES",
        "PROP_FARM_ACCOUNTS",
        "ORDERS",
        "LIVE_ORDERS",
        "LIVE_POSITIONS",
        "EXECUTION_INTENTS",
    ):
        assert f"INSERT INTO PUBLIC.{table}" not in upper
        assert f"UPDATE PUBLIC.{table}" not in upper
        assert f"DELETE FROM PUBLIC.{table}" not in upper


def test_publication_and_attempt_immutability_triggers_are_present():
    sql = MIGRATION.read_text()
    assert "discovery_refresh_staging_batches_immutable" in sql
    assert "discovery_refresh_staging_batches_no_truncate" in sql
    assert "discovery_refresh_batch_receipts_immutable" in sql
    assert "discovery_publication_archive_receipts_immutable" in sql
    assert "discovery_publication_items_immutable" in sql
    assert "discovery_publication_commits_immutable" in sql
    assert "discovery_refresh_attempts_identity_guard" in sql
    assert "publication storage is append-only" in sql
    assert "refresh attempts are append-only" in sql
    assert "RETURN result;" in sql


def test_failure_events_are_bounded_append_only_and_retryable_without_terminalizing_attempt():
    sql = MIGRATION.read_text()
    assert "CREATE TABLE IF NOT EXISTS public.discovery_refresh_failures" in sql
    assert "attempt_id UUID" in sql
    assert "REFERENCES public.discovery_refresh_attempts(attempt_id) ON DELETE RESTRICT" in sql
    assert "run_id TEXT NOT NULL" in sql
    assert "stage IN ('capture', 'publish', 'retention')" in sql
    assert "length(btrim(run_id)) BETWEEN 1 AND 256" in sql
    assert "length(btrim(failure_code)) BETWEEN 1 AND 128" in sql
    assert "length(failure_detail) <= 8192" in sql
    assert "pg_column_size(metadata) <= 65536" in sql
    assert "discovery_refresh_failures_failed_at_idx" in sql
    assert "discovery_refresh_failures_run_id_idx" in sql
    assert "discovery_refresh_failures_immutable" in sql
    assert "discovery_refresh_failures_no_truncate" in sql
    assert "retryable BOOLEAN NOT NULL DEFAULT true" in sql
    assert "failed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()" in sql
    assert "CREATE OR REPLACE FUNCTION public.ralph_record_discovery_refresh_failure" in sql
    assert "INSERT INTO public.discovery_refresh_failures" in sql
    assert "RETURNING failure_id INTO recorded" in sql
    # The event recorder has no attempt lifecycle UPDATE; failed events do not
    # terminalize a resumable staging attempt.
    function_body = sql.split(
        "CREATE OR REPLACE FUNCTION public.ralph_record_discovery_refresh_failure", 1
    )[1].split("CREATE OR REPLACE FUNCTION public.ralph_discovery_refresh_manifest", 1)[0]
    assert "UPDATE public.discovery_refresh_attempts" not in function_body


def test_failure_event_migration_is_reapply_safe_and_permission_bounded():
    sql = MIGRATION.read_text()
    assert sql.count("CREATE TABLE IF NOT EXISTS public.discovery_refresh_failures") == 1
    assert "CREATE INDEX IF NOT EXISTS discovery_refresh_failures_failed_at_idx" in sql
    assert "CREATE INDEX IF NOT EXISTS discovery_refresh_failures_run_id_idx" in sql
    assert "DROP TRIGGER IF EXISTS discovery_refresh_failures_immutable" in sql
    assert "DROP TRIGGER IF EXISTS discovery_refresh_failures_no_truncate" in sql
    assert "REVOKE ALL ON TABLE public.discovery_refresh_attempts," in sql
    assert "public.discovery_publication_archive_receipts, public.discovery_refresh_failures" in sql
    assert "REVOKE ALL ON FUNCTION public.ralph_record_discovery_refresh_failure(uuid,text,text,text,text,boolean,jsonb)" in sql
    assert "FROM PUBLIC;" in sql
    assert "GRANT EXECUTE ON FUNCTION public.ralph_record_discovery_failure" not in sql
    assert "public.ralph_record_discovery_refresh_failure(uuid,text,text,text,text,boolean,jsonb)" in sql
    recorder_grant = sql.split(
        "GRANT EXECUTE ON FUNCTION public.ralph_create_discovery_refresh_attempt", 1
    )[1].split("GRANT EXECUTE ON FUNCTION public.ralph_prune_discovery_publication_hot_tier", 1)[0]
    assert "public.ralph_record_discovery_refresh_failure(uuid,text,text,text,text,boolean,jsonb)" in recorder_grant
    assert "TO ralph_discovery_publication_writer;" in recorder_grant
    assert "TO ralph_discovery_retention_writer;" not in recorder_grant
    assert "GRANT SELECT ON public.discovery_refresh_attempts, public.discovery_publication_items, public.discovery_publication_commits, public.discovery_refresh_batch_receipts, public.discovery_publication_archive_receipts, public.discovery_refresh_failures TO %I" in sql
    assert "direct failure-event DML privilege" in sql
    assert "contains a money-path mutation" in sql
