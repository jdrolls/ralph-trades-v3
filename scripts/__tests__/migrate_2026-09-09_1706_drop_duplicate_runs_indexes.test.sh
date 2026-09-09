#!/usr/bin/env bash
# Hermetic PostgreSQL contract test for #1706 duplicate-index drops.
#
# Uses an unpublished PostgreSQL 16 container and never accesses a configured
# DB, VPS, broker, or host-port 5432. DROP INDEX CONCURRENTLY is exercised
# through psql autocommit (\gexec), matching production apply.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-09-09_1706_drop_duplicate_runs_indexes.sql"
CONTAINER="ralph-1706-dup-idx-test-$$"
DB="drop_duplicate_runs_indexes"

[[ -f "$MIGRATION" ]] || { echo "FAIL: migration not found at $MIGRATION"; exit 1; }

FAIL_COUNT=0
fail() { printf 'FAIL: %s\n' "$1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }
pass() { printf 'PASS: %s\n' "$1"; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

printf '%s\n' 'Booting ephemeral PostgreSQL 16.'
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test -e POSTGRES_DB=postgres postgres:16 >/dev/null
for _ in $(seq 1 60); do
    docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
    sleep 1
done
docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 || {
    echo 'FAIL: PostgreSQL never became ready'
    exit 1
}

psql_q() { docker exec -i "$CONTAINER" psql -U postgres -d "$1" -tAqX -c "$2"; }
psql_f() { docker exec -i "$CONTAINER" psql -U postgres -d "$1" -qX -v ON_ERROR_STOP=1 -f -; }
apply() { docker exec -i "$CONTAINER" psql -U postgres -d "$1" -qX -v ON_ERROR_STOP=1 -f - < "$MIGRATION"; }

index_present() {
    psql_q "$1" "SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind='i' AND c.relname='$2');"
}

index_valid_on_runs() {
    psql_q "$1" "SELECT EXISTS (
        SELECT 1 FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_index i ON i.indexrelid=c.oid
        WHERE n.nspname='public' AND c.relname='$2' AND c.relkind='i'
          AND i.indrelid='public.runs'::regclass AND i.indisvalid AND i.indisready
    );"
}

seed_runs_table() {
    docker exec "$CONTAINER" createdb -U postgres "$1" >/dev/null
    psql_f "$1" <<'SQL'
CREATE TABLE public.runs (
    id serial PRIMARY KEY,
    parameter_hash text,
    regime_id int,
    run_timestamp timestamptz
);
SQL
}

echo 'SELECT current_database(), inet_server_port();'
seed_runs_table "$DB"
IDENTITY="$(psql_q "$DB" "SELECT current_database() || '|' || coalesce(inet_server_port()::text, 'unix-socket');")"
echo "$IDENTITY"
[[ "${IDENTITY%%|*}" == "$DB" ]] \
    && pass "fixture identity is $DB (not prod)" \
    || fail "refusing writes: identity $IDENTITY is not fixture $DB"

psql_f "$DB" <<'SQL'
CREATE INDEX idx_runs_hash_regime ON public.runs USING btree (parameter_hash, regime_id);
CREATE INDEX idx_runs_parameter_hash_regime ON public.runs USING btree (parameter_hash, regime_id);
CREATE INDEX idx_runs_run_timestamp ON public.runs USING btree (run_timestamp DESC);
CREATE INDEX idx_runs_timestamp ON public.runs USING btree (run_timestamp DESC);
SQL

printf '%s\n' 'Applying #1706 duplicate-index drop.'
apply "$DB" >/dev/null

[[ "$(index_present "$DB" "idx_runs_hash_regime")" == "f" ]] \
    && pass 'idx_runs_hash_regime dropped' \
    || fail 'idx_runs_hash_regime still present'
[[ "$(index_present "$DB" "idx_runs_run_timestamp")" == "f" ]] \
    && pass 'idx_runs_run_timestamp dropped' \
    || fail 'idx_runs_run_timestamp still present'
[[ "$(index_valid_on_runs "$DB" "idx_runs_parameter_hash_regime")" == "t" ]] \
    && pass 'keeper idx_runs_parameter_hash_regime valid on runs' \
    || fail 'keeper idx_runs_parameter_hash_regime missing or invalid'
[[ "$(index_valid_on_runs "$DB" "idx_runs_timestamp")" == "t" ]] \
    && pass 'keeper idx_runs_timestamp valid on runs' \
    || fail 'keeper idx_runs_timestamp missing or invalid'

apply "$DB" >/dev/null
[[ "$(index_present "$DB" "idx_runs_hash_regime")" == "f" \
    && "$(index_present "$DB" "idx_runs_run_timestamp")" == "f" \
    && "$(index_valid_on_runs "$DB" "idx_runs_parameter_hash_regime")" == "t" \
    && "$(index_valid_on_runs "$DB" "idx_runs_timestamp")" == "t" ]] \
    && pass 're-apply is idempotent; keepers remain valid' \
    || fail 're-apply changed keepers or resurrected drop targets'

MISSING_KEEPER_DB="drop_dup_missing_keeper"
seed_runs_table "$MISSING_KEEPER_DB"
psql_f "$MISSING_KEEPER_DB" <<'SQL'
CREATE INDEX idx_runs_hash_regime ON public.runs USING btree (parameter_hash, regime_id);
SQL
if apply "$MISSING_KEEPER_DB" >/dev/null 2>&1; then
    fail 'migration accepted idx_runs_hash_regime with no keeper'
else
    pass 'migration fail-closed when keeper is missing'
fi
[[ "$(index_present "$MISSING_KEEPER_DB" "idx_runs_hash_regime")" == "t" ]] \
    && pass 'leftover idx_runs_hash_regime still exists without keeper' \
    || fail 'fail-closed missing-keeper path dropped the leftover index'

DEFS_DIFFER_DB="drop_dup_defs_differ"
seed_runs_table "$DEFS_DIFFER_DB"
psql_f "$DEFS_DIFFER_DB" <<'SQL'
CREATE INDEX idx_runs_hash_regime ON public.runs USING btree (parameter_hash, regime_id, id);
CREATE INDEX idx_runs_parameter_hash_regime ON public.runs USING btree (parameter_hash, regime_id);
SQL
if apply "$DEFS_DIFFER_DB" >/dev/null 2>&1; then
    fail 'migration accepted a non-duplicate extra-column index'
else
    pass 'migration fail-closed when definitions differ'
fi
[[ "$(index_present "$DEFS_DIFFER_DB" "idx_runs_hash_regime")" == "t" \
    && "$(index_present "$DEFS_DIFFER_DB" "idx_runs_parameter_hash_regime")" == "t" ]] \
    && pass 'defs-differ pair both remain' \
    || fail 'defs-differ path dropped an index'

CONSTRAINT_DB="drop_dup_constraint_index"
seed_runs_table "$CONSTRAINT_DB"
psql_f "$CONSTRAINT_DB" <<'SQL'
CREATE INDEX idx_runs_parameter_hash_regime ON public.runs USING btree (parameter_hash, regime_id);
-- Constraint name matches the drop target so the backing unique index keeps
-- that name (UNIQUE USING INDEX would rename it).
ALTER TABLE public.runs ADD CONSTRAINT idx_runs_hash_regime UNIQUE (parameter_hash, regime_id);
SQL
if apply "$CONSTRAINT_DB" >/dev/null 2>&1; then
    fail 'migration accepted a unique constraint index named like a drop target'
else
    pass 'migration fail-closed on a constraint index'
fi
[[ "$(index_present "$CONSTRAINT_DB" "idx_runs_hash_regime")" == "t" \
    && "$(index_present "$CONSTRAINT_DB" "idx_runs_parameter_hash_regime")" == "t" ]] \
    && pass 'constraint index and keeper both remain' \
    || fail 'constraint-index path dropped an index'

grep -F 'DROP INDEX CONCURRENTLY' "$MIGRATION" >/dev/null \
    && pass 'migration contains DROP INDEX CONCURRENTLY' \
    || fail 'migration missing DROP INDEX CONCURRENTLY'
if grep -E 'BEGIN[[:space:]]*;' "$MIGRATION" >/dev/null; then
    fail 'migration contains BEGIN; which cannot wrap CONCURRENTLY'
else
    pass 'migration has no BEGIN; wrapping the drops'
fi
if grep -Ei 'shared_buffers|work_mem|shared_preload' "$MIGRATION" >/dev/null; then
    fail 'migration must not set shared_buffers, work_mem, or shared_preload'
else
    pass 'migration does not touch memory or shared_preload settings'
fi

if [[ "$FAIL_COUNT" -eq 0 ]]; then
    echo 'ALL CHECKS PASSED'
    exit 0
fi
printf 'FAIL: %d check(s) failed\n' "$FAIL_COUNT"
exit 1
