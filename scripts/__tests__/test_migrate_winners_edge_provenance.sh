#!/usr/bin/env bash
# =============================================================================
# test_migrate_winners_edge_provenance.sh — issue #1470
#
# Applies scripts/migrate_2026-08-06_winners_edge_verdict_provenance.sql against an
# EPHEMERAL postgres container and asserts the behaviour a grep cannot see:
#   1. it applies clean on a winners table shaped like prod
#   2. the measured backfill (edge_scored_at) reproduces the source instant in UTC
#   3. the inferred backfill is MARKED inferred ('?') on both sides of the cutover
#   4. rejections stay NULL — the migration must not invent a timestamp it never had
#   5. it is IDEMPOTENT, and a re-run cannot clobber a value edge_validate.py measured
#   6. information_schema reports the exact data_type strings the committed schema
#      snapshot fixture pins (a mismatch is a Sunday drift false-alarm)
#
# DB SAFETY: everything runs inside a container this script starts on a NON-default
# published port and removes on exit. It never touches localhost:5432 or any shared host.
#
# Usage:  bash scripts/__tests__/test_migrate_winners_edge_provenance.sh
# Requires: docker (colima context is fine).
# =============================================================================
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-06_winners_edge_verdict_provenance.sql"
CONTAINER="ralph1470-provenance-test-$$"
PORT="${PGTEST_PORT:-55433}"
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

# DB-safety echo (mandatory preflight): prove which database/port we are about to write.
# inet_server_port() is NULL over the container's unix socket, so coalesce it rather than
# letting the whole concatenation collapse to an empty line that proves nothing.
echo -n "  target: "
psql_t -c "SELECT current_database() || ' @ port=' || coalesce(inet_server_port()::text, 'unix-socket')
                  || ' (ephemeral container ${CONTAINER}, published on host port ${PORT})';"

# ── Fixture: winners shaped like prod for the columns this migration reads ───────────────
# Cutover = 2026-06-09 18:46:24 UTC (commit cc87618). One row deliberately sits BEFORE it so
# the optimistic_tp branch — which matches zero rows in production today — is still executed.
psql_t <<'SQL' >/dev/null
CREATE TABLE winners (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  edge_status       varchar(32),
  edge_validated_at timestamp without time zone
);
INSERT INTO winners (id, edge_status, edge_validated_at) VALUES
  ('00000000-0000-0000-0000-000000000001', 'edge_validated', TIMESTAMP '2026-06-01 10:00:00'),
  ('00000000-0000-0000-0000-000000000002', 'edge_validated', TIMESTAMP '2026-06-13 04:20:00'),
  ('00000000-0000-0000-0000-000000000003', 'edge_rejected',  NULL),
  ('00000000-0000-0000-0000-000000000004', 'discovered',     NULL);
SQL

echo "Applying migration (pass 1)..."
APPLY1="$(docker exec -i "$CONTAINER" psql -U postgres -d testdb -v ON_ERROR_STOP=1 < "$MIGRATION" 2>&1)"
RC1=$?
if [[ $RC1 -ne 0 ]]; then
    echo "  ✗ migration FAILED to apply:"; echo "$APPLY1" | sed 's/^/      /'; exit 1
fi
echo "  ✓ applied clean (rc=0)"
echo "$APPLY1" | grep -E '^(NOTICE|psql:.*NOTICE)' | sed 's/^/      /'

echo "Assertions — structure:"
# The exact information_schema.data_type strings the committed snapshot fixture pins.
ACTUAL_TYPES="$(psql_t -c "SELECT string_agg(column_name || '=' || data_type, ',' ORDER BY column_name)
                             FROM information_schema.columns
                            WHERE table_name='winners' AND column_name LIKE 'edge_%'
                              AND column_name NOT IN ('edge_status','edge_validated_at');")"
check "column names + data_type match the schema-snapshot fixture" \
  "edge_fill_model=text,edge_gate_version=text,edge_oos_end=date,edge_oos_start=date,edge_scored_at=timestamp with time zone" \
  "$ACTUAL_TYPES"

check "partial index created" "1" \
  "$(psql_t -c "SELECT count(*) FROM pg_indexes WHERE tablename='winners' AND indexname='winners_edge_scored_at_idx';")"

echo "Assertions — measured backfill:"
check "edge_scored_at reproduces edge_validated_at as a UTC instant" "2026-06-13 04:20:00+00" \
  "$(psql_t -c "SET TimeZone='Etc/UTC'; SELECT edge_scored_at FROM winners WHERE id='00000000-0000-0000-0000-000000000002';" | tail -1)"

# The AT TIME ZONE 'UTC' in the migration is what makes this hold, and the only way to test it
# is to run the MIGRATION ITSELF under a non-UTC session — reading it back under a different
# zone proves nothing, because the instant is already stored by then. A bare
# `edge_scored_at = edge_validated_at` cast would reinterpret the naive value in the session
# zone: under America/Denver the naive 04:20 would land as 10:20 UTC, silently shifting every
# backfilled cohort timestamp by six hours.
#
# PGTZ sets the client's session TimeZone, so the whole migration executes under Denver.
psql_t -c "CREATE DATABASE tzdb;" >/dev/null
docker exec -i "$CONTAINER" psql -U postgres -d tzdb -q <<'SQL' >/dev/null
CREATE TABLE winners (
  id                uuid PRIMARY KEY,
  edge_status       varchar(32),
  edge_validated_at timestamp without time zone
);
INSERT INTO winners (id, edge_status, edge_validated_at) VALUES
  ('00000000-0000-0000-0000-000000000002', 'edge_validated', TIMESTAMP '2026-06-13 04:20:00');
SQL
TZ_APPLY="$(docker exec -i -e PGTZ=America/Denver "$CONTAINER" \
              psql -U postgres -d tzdb -v ON_ERROR_STOP=1 < "$MIGRATION" 2>&1)"
TZ_RC=$?
if [[ $TZ_RC -ne 0 ]]; then
    echo "  ✗ migration failed under a non-UTC session (exit=$TZ_RC)"
    echo "$TZ_APPLY" | tail -5 | sed 's/^/      /'
    FAILURES=$((FAILURES + 1))
else
    check "migration APPLIED under TimeZone=America/Denver still stores the UTC instant" \
      "2026-06-13 04:20:00+00" \
      "$(docker exec -i "$CONTAINER" psql -U postgres -d tzdb -A -t -q \
           -c "SET TimeZone='Etc/UTC'; SELECT edge_scored_at FROM winners WHERE id='00000000-0000-0000-0000-000000000002';" | tail -1)"
fi

echo "Assertions — empty-input-set guard (the vacuous-green fail-open class):"
# A populated winners table with ZERO dated validations makes the completeness assertion
# trivially true. The migration must still apply, but must SAY SO rather than reporting a
# clean backfill it never performed.
psql_t -c "CREATE DATABASE vacuousdb;" >/dev/null
docker exec -i "$CONTAINER" psql -U postgres -d vacuousdb -q <<'SQL' >/dev/null
CREATE TABLE winners (
  id                uuid PRIMARY KEY,
  edge_status       varchar(32),
  edge_validated_at timestamp without time zone
);
INSERT INTO winners (id, edge_status, edge_validated_at) VALUES
  ('00000000-0000-0000-0000-000000000009', 'edge_rejected', NULL);
SQL
VAC="$(docker exec -i "$CONTAINER" psql -U postgres -d vacuousdb -v ON_ERROR_STOP=1 < "$MIGRATION" 2>&1)"
VAC_RC=$?
if [[ $VAC_RC -eq 0 ]] && echo "$VAC" | grep -q 'VACUOUS backfill'; then
    echo "  ✓ populated-but-undated dataset applies AND warns that the check was vacuous"
else
    echo "  ✗ vacuous-input warning missing or migration refused (exit=$VAC_RC)"
    echo "$VAC" | tail -5 | sed 's/^/      /'
    FAILURES=$((FAILURES + 1))
fi

# A genuinely empty table is a fresh DB, not a red flag — it must apply quietly, with a
# NOTICE and NO warning. This is what keeps the guard above from becoming noise.
psql_t -c "CREATE DATABASE freshdb;" >/dev/null
docker exec -i "$CONTAINER" psql -U postgres -d freshdb -q \
  -c "CREATE TABLE winners (id uuid PRIMARY KEY, edge_status varchar(32), edge_validated_at timestamp without time zone);" >/dev/null
FRESH="$(docker exec -i "$CONTAINER" psql -U postgres -d freshdb -v ON_ERROR_STOP=1 < "$MIGRATION" 2>&1)"
FRESH_RC=$?
if [[ $FRESH_RC -eq 0 ]] && ! echo "$FRESH" | grep -q 'VACUOUS backfill'; then
    echo "  ✓ empty table applies quietly (no false vacuous warning)"
else
    echo "  ✗ empty table mis-handled (exit=$FRESH_RC)"
    echo "$FRESH" | tail -5 | sed 's/^/      /'
    FAILURES=$((FAILURES + 1))
fi

echo "Assertions — inferred backfill is MARKED inferred (AC-3):"
check "pre-cutover row inferred optimistic_tp, suffixed '?'" "pessimistic+optimistic_tp?" \
  "$(psql_t -c "SELECT edge_fill_model FROM winners WHERE id='00000000-0000-0000-0000-000000000001';")"
check "post-cutover row inferred conservative_tp, suffixed '?'" "pessimistic+conservative_tp?" \
  "$(psql_t -c "SELECT edge_fill_model FROM winners WHERE id='00000000-0000-0000-0000-000000000002';")"
check "gate version backfill suffixed '?'" "edge_validate/pre-2.0?" \
  "$(psql_t -c "SELECT edge_gate_version FROM winners WHERE id='00000000-0000-0000-0000-000000000001';")"
check "no backfilled provenance value is left unmarked" "0" \
  "$(psql_t -c "SELECT count(*) FROM winners WHERE edge_gate_version IS NOT NULL AND (edge_gate_version NOT LIKE '%?' OR edge_fill_model NOT LIKE '%?');")"

echo "Assertions — the migration invents nothing:"
check "rejection stays undatable (nothing existed to copy)" "|||" \
  "$(psql_t -c "SELECT coalesce(edge_scored_at::text,'') || '|' || coalesce(edge_gate_version,'') || '|' || coalesce(edge_fill_model,'') || '|' || coalesce(edge_oos_start::text,'') FROM winners WHERE id='00000000-0000-0000-0000-000000000003';")"
check "OOS window never fabricated for any backfilled row" "0" \
  "$(psql_t -c "SELECT count(*) FROM winners WHERE edge_oos_start IS NOT NULL OR edge_oos_end IS NOT NULL;")"

echo "Assertions — idempotence + no-clobber:"
# Simulate edge_validate.py v2 having since MEASURED provenance for the rejected row.
psql_t -c "UPDATE winners SET edge_scored_at = TIMESTAMPTZ '2026-08-06 12:00:00+00',
                              edge_gate_version = 'edge_validate/2.0',
                              edge_fill_model = 'pessimistic+conservative_tp',
                              edge_oos_start = DATE '2026-07-01', edge_oos_end = DATE '2026-08-05'
            WHERE id='00000000-0000-0000-0000-000000000003';" >/dev/null
BEFORE="$(psql_t -c "SELECT md5(string_agg(id::text || coalesce(edge_scored_at::text,'') || coalesce(edge_gate_version,'') || coalesce(edge_fill_model,'') || coalesce(edge_oos_start::text,''), '|' ORDER BY id)) FROM winners;")"

APPLY2="$(docker exec -i "$CONTAINER" psql -U postgres -d testdb -v ON_ERROR_STOP=1 < "$MIGRATION" 2>&1)"
if [[ $? -ne 0 ]]; then
    echo "  ✗ re-run FAILED (not idempotent):"; echo "$APPLY2" | sed 's/^/      /'; FAILURES=$((FAILURES + 1))
else
    echo "  ✓ re-run applied clean"
fi
AFTER="$(psql_t -c "SELECT md5(string_agg(id::text || coalesce(edge_scored_at::text,'') || coalesce(edge_gate_version,'') || coalesce(edge_fill_model,'') || coalesce(edge_oos_start::text,''), '|' ORDER BY id)) FROM winners;")"
check "re-run changed nothing (idempotent, no clobber of measured values)" "$BEFORE" "$AFTER"
check "measured value survived the re-run un-suffixed" "edge_validate/2.0" \
  "$(psql_t -c "SELECT edge_gate_version FROM winners WHERE id='00000000-0000-0000-0000-000000000003';")"

echo "Assertions â the self-verify DO block actually fires (mutation tests):"
# A self-verify block that cannot FAIL is decoration. Mutate the data so each guard is the
# one that must trip, and confirm the migration ABORTS rather than reporting success.

# Mutation A â an inferred value that lost its '?' marker. Gate version is left intact and
# already-backfilled, so the completeness guard passes and the MARKER guard is isolated.
psql_t -c "UPDATE winners SET edge_fill_model = 'pessimistic+conservative_tp'
            WHERE id='00000000-0000-0000-0000-000000000001';" >/dev/null
NEG_A="$(docker exec -i "$CONTAINER" psql -U postgres -d testdb -v ON_ERROR_STOP=1 < "$MIGRATION" 2>&1)"
NEG_A_RC=$?
if [[ $NEG_A_RC -ne 0 ]] && echo "$NEG_A" | grep -q 'inferred "?" marker'; then
    echo "  ✓ marker guard rejects an unmarked inferred value (exit=$NEG_A_RC)"
else
    echo "  ✗ marker guard did NOT reject an unmarked inferred value (exit=$NEG_A_RC)"
    echo "$NEG_A" | tail -5 | sed 's/^/      /'
    FAILURES=$((FAILURES + 1))
fi
psql_t -c "UPDATE winners SET edge_fill_model = 'pessimistic+optimistic_tp?'
            WHERE id='00000000-0000-0000-0000-000000000001';" >/dev/null

# Mutation B â a dated row whose edge_scored_at was lost. The backfill's IS NULL guard CAN
# reach it, so the correct outcome is silent REPAIR, not an abort. This pins the difference
# between "guard fires" and "guard fires on everything".
psql_t -c "UPDATE winners SET edge_scored_at = NULL
            WHERE id='00000000-0000-0000-0000-000000000002';" >/dev/null
NEG_B="$(docker exec -i "$CONTAINER" psql -U postgres -d testdb -v ON_ERROR_STOP=1 < "$MIGRATION" 2>&1)"
NEG_B_RC=$?
if [[ $NEG_B_RC -ne 0 ]]; then
    echo "  ✗ re-run aborted on a row the backfill should have REPAIRED (exit=$NEG_B_RC)"
    echo "$NEG_B" | tail -5 | sed 's/^/      /'
    FAILURES=$((FAILURES + 1))
else
    check "re-run repairs a NULLed edge_scored_at instead of leaving it unstamped" "1"       "$(psql_t -c "SELECT count(*) FROM winners WHERE id='00000000-0000-0000-0000-000000000002' AND edge_scored_at IS NOT NULL;")"
fi

# Mutation C â a dated row the backfill genuinely CANNOT reach: gate version NULL while the
# fill model is already set, so the composite IS NULL guard skips it. The completeness guard
# is the only thing between that row and a silent partial backfill.
psql_t -c "UPDATE winners SET edge_gate_version = NULL
            WHERE id='00000000-0000-0000-0000-000000000001';" >/dev/null
NEG_C="$(docker exec -i "$CONTAINER" psql -U postgres -d testdb -v ON_ERROR_STOP=1 < "$MIGRATION" 2>&1)"
NEG_C_RC=$?
if [[ $NEG_C_RC -ne 0 ]] && echo "$NEG_C" | grep -q 'backfill incomplete'; then
    echo "  ✓ completeness guard rejects an unreachable partially-stamped row (exit=$NEG_C_RC)"
else
    echo "  ✗ completeness guard did NOT reject a partially-stamped row (exit=$NEG_C_RC)"
    echo "$NEG_C" | tail -5 | sed 's/^/      /'
    FAILURES=$((FAILURES + 1))
fi
echo
if [[ $FAILURES -eq 0 ]]; then
    echo "✅ ALL CHECKS PASSED — migrate_2026-08-06_winners_edge_verdict_provenance.sql"
    exit 0
fi
echo "❌ $FAILURES CHECK(S) FAILED"
exit 1
