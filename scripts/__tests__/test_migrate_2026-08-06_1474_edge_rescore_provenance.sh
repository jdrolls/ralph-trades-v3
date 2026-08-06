#!/usr/bin/env bash
# =============================================================================
# test_migrate_2026-08-06_1474_edge_rescore_provenance.sh — issue #1474
#
# Applies scripts/migrate_2026-08-06_1474_edge_rescore_provenance.sql against an
# EPHEMERAL postgres container and asserts:
#   1. it applies clean on a winners table shaped like prod
#   2. the new edge_rescore_original_verdict column is jsonb
#   3. it is IDEMPOTENT
#
# DB SAFETY: everything runs inside a container on a NON-default published port
# and is removed on exit. It never touches localhost:5432 or any shared host.
#
# Usage:  bash scripts/__tests__/test_migrate_2026-08-06_1474_edge_rescore_provenance.sh
# Requires: docker (colima context is fine).
# =============================================================================
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-06_1474_edge_rescore_provenance.sql"
CONTAINER="ralph1474-rescore-test-$$"
PORT="${PGTEST_PORT:-55434}"
FAILURES=0

cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

psql_t() { docker exec -i "$CONTAINER" psql -U postgres -d testdb -A -t -q "$@"; }

check() {  # check <label> <expected> <actual>
    if [[ "$2" == "$3" ]]; then
        echo "  ✓ $1"
    else
        echo "  ✗ $1 — expected [$2], got [$3]"
        FAILURES=$((FAILURES + 1))
    fi
}

[[ -f "$MIGRATION" ]] || { echo "FATAL: migration not found: $MIGRATION"; exit 2; }
command -v docker >/dev/null || { echo "FATAL: docker not available"; exit 2; }

echo "Starting ephemeral postgres (container=$CONTAINER port=$PORT)..."
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test -e POSTGRES_DB=testdb \
    -p "$PORT:5432" postgres:16-alpine >/dev/null || { echo "FATAL: docker run failed"; exit 2; }

for _ in $(seq 1 60); do
    docker exec "$CONTAINER" pg_isready -U postgres -q 2>/dev/null && break
    sleep 1
done
docker exec "$CONTAINER" pg_isready -U postgres -q || { echo "FATAL: postgres never became ready"; exit 2; }

echo -n "  target: "
psql_t -c "SELECT current_database() || ' @ port=' || coalesce(inet_server_port()::text, 'unix-socket')
                  || ' (ephemeral container ${CONTAINER}, published on host port ${PORT})';"

# Fixture: winners with the columns the migration depends on (#1470 provenance).
psql_t <<'SQL' >/dev/null
CREATE TABLE winners (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  edge_status       varchar(32),
  edge_validated_at timestamp without time zone,
  edge_scored_at    timestamp with time zone,
  edge_gate_version text,
  edge_fill_model   text,
  edge_oos_start    date,
  edge_oos_end      date
);
INSERT INTO winners (id, edge_status, edge_validated_at, edge_scored_at,
                     edge_gate_version, edge_fill_model, edge_oos_start, edge_oos_end)
VALUES
  ('00000000-0000-0000-0000-000000000001', 'edge_validated',
   TIMESTAMP '2026-06-15 10:00:00', TIMESTAMPTZ '2026-06-15 10:00:00+00',
   'edge_validate/pre-2.0?', 'pessimistic+conservative_tp?',
   DATE '2026-06-01', DATE '2026-06-10');
SQL

echo "Applying migration (pass 1)..."
APPLY1="$(docker exec -i "$CONTAINER" psql -U postgres -d testdb -v ON_ERROR_STOP=1 < "$MIGRATION" 2>&1)"
RC1=$?
if [[ $RC1 -ne 0 ]]; then
    echo "  ✗ migration FAILED to apply:"; echo "$APPLY1" | sed 's/^/      /'; exit 1
fi
echo "  ✓ applied clean (rc=0)"

echo "Assertions — structure:"
check "edge_rescore_original_verdict is jsonb" "jsonb" \
  "$(psql_t -c "SELECT data_type FROM information_schema.columns
                 WHERE table_name='winners' AND column_name='edge_rescore_original_verdict';")"
check "partial index created" "1" \
  "$(psql_t -c "SELECT count(*) FROM pg_indexes WHERE tablename='winners'
                  AND indexname='winners_edge_rescore_original_verdict_idx';")"

echo "Assertions — idempotence:"
BEFORE="$(psql_t -c "SELECT md5(string_agg(id::text || coalesce(edge_rescore_original_verdict::text,''), '|' ORDER BY id)) FROM winners;")"
APPLY2="$(docker exec -i "$CONTAINER" psql -U postgres -d testdb -v ON_ERROR_STOP=1 < "$MIGRATION" 2>&1)"
RC2=$?
if [[ $RC2 -ne 0 ]]; then
    echo "  ✗ re-run FAILED (not idempotent):"; echo "$APPLY2" | sed 's/^/      /'; FAILURES=$((FAILURES + 1))
else
    echo "  ✓ re-run applied clean"
fi
AFTER="$(psql_t -c "SELECT md5(string_agg(id::text || coalesce(edge_rescore_original_verdict::text,''), '|' ORDER BY id)) FROM winners;")"
check "re-run changed nothing (idempotent)" "$BEFORE" "$AFTER"

echo
echo "Assertions — the column can hold a snapshot:"
psql_t -c "UPDATE winners
              SET edge_rescore_original_verdict = jsonb_build_object(
                    'edge_status', edge_status,
                    'edge_validated_at', edge_validated_at,
                    'edge_scored_at', edge_scored_at,
                    'edge_gate_version', edge_gate_version,
                    'edge_fill_model', edge_fill_model,
                    'edge_oos_start', edge_oos_start,
                    'edge_oos_end', edge_oos_end)
            WHERE id='00000000-0000-0000-0000-000000000001';" >/dev/null
check "snapshot stored as jsonb object" "edge_validate/pre-2.0?" \
  "$(psql_t -c "SELECT edge_rescore_original_verdict->>'edge_gate_version' FROM winners
                 WHERE id='00000000-0000-0000-0000-000000000001';")"

if [[ $FAILURES -eq 0 ]]; then
    echo
    echo "✅ ALL CHECKS PASSED — migrate_2026-08-06_1474_edge_rescore_provenance.sql"
    exit 0
fi
echo

echo "❌ $FAILURES CHECK(S) FAILED"
exit 1
