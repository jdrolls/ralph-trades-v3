#!/usr/bin/env bash
# Isolated PostgreSQL regression test for #1986 runtime ACL repair.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$ROOT/scripts/migrate_2026-09-21_1943_assignment_authorization_runtime_grants.sql"
CHECKER="$ROOT/scripts/check_runtime_privileges.ts"
CONTAINER="assignment-auth-runtime-grants-1986-$$"

cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo 'SKIP: docker unavailable — #1986 isolated PostgreSQL regression is unverified.'
  exit 0
fi
[[ -f "$MIGRATION" ]] || { echo "FAIL: migration not found: $MIGRATION" >&2; exit 1; }

psql() { docker exec -i "$CONTAINER" psql -U postgres -d ralph -X -v ON_ERROR_STOP=1 "$@"; }
psql_try() {
  set +e
  psql "$@" >"$TMP/psql.out" 2>&1
  TRY_RC=$?
  set -e
}
# The migration lives on the host, while psql runs inside the isolated
# container. Stream it explicitly rather than passing a host-only -f path.
migration() { docker exec -i "$CONTAINER" psql -U postgres -d ralph -X -v ON_ERROR_STOP=1 "$@" -f /dev/stdin < "$MIGRATION"; }
migration_try() {
  set +e
  migration "$@" >"$TMP/psql.out" 2>&1
  TRY_RC=$?
  set -e
}
assert_failure() { [[ "$TRY_RC" -ne 0 ]] || { cat "$TMP/psql.out" >&2; echo "FAIL: $1" >&2; exit 1; }; }
assert_contains() { grep -Fq "$2" "$1" || { cat "$1" >&2; echo "FAIL: $3" >&2; exit 1; }; }
assert_eq() { [[ "$1" == "$2" ]] || { echo "FAIL: $3 (expected $1, got $2)" >&2; exit 1; }; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"; cleanup' EXIT

echo "── booting isolated PostgreSQL for #1986 (container=$CONTAINER) ──"
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=t -e POSTGRES_USER=postgres -e POSTGRES_DB=ralph postgres:16 >/dev/null
for _ in $(seq 1 60); do
  docker exec "$CONTAINER" pg_isready -U postgres -d ralph >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$CONTAINER" pg_isready -U postgres -d ralph >/dev/null 2>&1 || { echo 'FAIL: PostgreSQL never became ready' >&2; exit 1; }

TARGET="$(psql -tAq -c "SELECT current_database() || '|' || COALESCE(inet_server_port()::text, 'container');")"
assert_eq 'ralph|container' "$TARGET" 'refusing writes outside the ephemeral test database'
echo "  target database: $TARGET (ephemeral)"

psql -c 'CREATE ROLE ralph LOGIN;' >/dev/null
for table in \
  alert_fires incidents alert_observations incident_intake_checkpoints \
  remediation_attempts consequential_actions incident_verification_evidence \
  incident_intake_runs archetype_certificate_events archetype_catalog_snapshots \
  archetype_catalog_targets evidence_velocity_plans evidence_velocity_actions \
  evidence_velocity_repair_cycles live_strategy_execution_authorizations \
  live_strategy_execution_authorization_events live_strategy_operator_events \
  live_strategy_runtime_acknowledgements; do
  psql -c "CREATE TABLE public.$table (id bigserial PRIMARY KEY, payload text NOT NULL DEFAULT '');" >/dev/null
done

# Grants for manifest entries outside this migration make the generic checker
# exercise the expanded real manifest rather than a private test-only copy.
for table in \
  alert_fires alert_observations remediation_attempts consequential_actions \
  incident_verification_evidence incident_intake_runs archetype_certificate_events \
  evidence_velocity_plans evidence_velocity_actions evidence_velocity_repair_cycles; do
  psql -c "GRANT SELECT, INSERT ON TABLE public.$table TO ralph; GRANT USAGE, SELECT ON SEQUENCE public.${table}_id_seq TO ralph;" >/dev/null
done
for table in incidents incident_intake_checkpoints archetype_catalog_snapshots archetype_catalog_targets; do
  psql -c "GRANT SELECT, INSERT, UPDATE ON TABLE public.$table TO ralph; GRANT USAGE, SELECT ON SEQUENCE public.${table}_id_seq TO ralph;" >/dev/null
done

# Missing and nonexistent roles fail before DCL.
migration_try
assert_failure 'migration accepted a missing runtime_role'
assert_contains "$TMP/psql.out" 'runtime_role is required' 'missing runtime_role did not fail loudly'
migration_try -v runtime_role=ghost_role
assert_failure 'migration accepted a nonexistent runtime_role'
assert_contains "$TMP/psql.out" 'does not exist' 'nonexistent runtime_role did not fail loudly'

# The relation-kind validator must fail before any grants, not silently grant a
# same-named view or continue with a partial runtime surface.
psql -c 'ALTER TABLE public.live_strategy_operator_events RENAME TO live_strategy_operator_events_table;' >/dev/null
psql -c 'CREATE VIEW public.live_strategy_operator_events AS SELECT * FROM public.live_strategy_operator_events_table;' >/dev/null
migration_try -v runtime_role=ralph
assert_failure 'migration accepted a wrong-kind relation'
assert_contains "$TMP/psql.out" 'wrong kind' 'wrong-kind relation was not named by preflight failure'
psql -c 'DROP VIEW public.live_strategy_operator_events; ALTER TABLE public.live_strategy_operator_events_table RENAME TO live_strategy_operator_events;' >/dev/null

# Initial apply and reapply are transactional and idempotent.
migration -v runtime_role=ralph >/dev/null
migration -v runtime_role=ralph >/dev/null
echo '  PASS: missing/bad role and invalid relation preflights; initial apply/reapply'

for table in live_strategy_execution_authorizations live_strategy_execution_authorization_events live_strategy_operator_events live_strategy_runtime_acknowledgements; do
  for privilege in SELECT INSERT; do
    actual="$(psql -tAq -c "SELECT has_table_privilege('ralph', 'public.$table', '$privilege');")"
    assert_eq t "$actual" "ralph lacks $privilege on $table"
  done
done
for table in live_strategy_execution_authorizations live_strategy_runtime_acknowledgements; do
  actual="$(psql -tAq -c "SELECT has_table_privilege('ralph', 'public.$table', 'UPDATE');")"
  assert_eq t "$actual" "ralph lacks UPDATE on $table"
done
for table in live_strategy_execution_authorization_events live_strategy_operator_events; do
  for privilege in UPDATE DELETE TRUNCATE; do
    actual="$(psql -tAq -c "SELECT has_table_privilege('ralph', 'public.$table', '$privilege');")"
    assert_eq f "$actual" "ralph has forbidden $privilege on append-only $table"
  done
done
for sequence in live_strategy_execution_authorizations_id_seq live_strategy_execution_authorization_events_id_seq live_strategy_operator_events_id_seq live_strategy_runtime_acknowledgements_id_seq; do
  for privilege in USAGE SELECT; do
    actual="$(psql -tAq -c "SELECT has_sequence_privilege('ralph', 'public.$sequence', '$privilege');")"
    assert_eq t "$actual" "ralph lacks $privilege on $sequence"
  done
done
echo '  PASS: exact table and sequence grants'

# SET ROLE proves effective, not merely catalog, runtime access. The serial
# defaults require sequence USAGE for each INSERT.
psql -c "SET ROLE ralph;
  INSERT INTO public.live_strategy_execution_authorizations(payload) VALUES ('authorization');
  INSERT INTO public.live_strategy_execution_authorization_events(payload) VALUES ('authorization event');
  INSERT INTO public.live_strategy_operator_events(payload) VALUES ('operator event');
  INSERT INTO public.live_strategy_runtime_acknowledgements(payload) VALUES ('acknowledgement');
  UPDATE public.live_strategy_execution_authorizations SET payload='authorization updated' WHERE payload='authorization';
  UPDATE public.live_strategy_runtime_acknowledgements SET payload='acknowledgement updated' WHERE payload='acknowledgement';" >/dev/null
psql_try -c "SET ROLE ralph; UPDATE public.live_strategy_execution_authorization_events SET payload='forbidden';"
assert_failure 'ralph updated authorization event history'
psql_try -c "SET ROLE ralph; DELETE FROM public.live_strategy_operator_events;"
assert_failure 'ralph deleted operator event history'
psql_try -c "SET ROLE ralph; TRUNCATE public.live_strategy_operator_events;"
assert_failure 'ralph truncated operator event history'
echo '  PASS: runtime writes allowed and append-only mutations denied under SET ROLE ralph'

PSQL_PREFIX="docker exec -i $CONTAINER psql -U postgres -d ralph -X -v ON_ERROR_STOP=1"
run_checker() {
  set +e
  RALPH_PRIV_CHECK_PSQL="$PSQL_PREFIX" bun "$CHECKER" >"$TMP/checker.out" 2>&1
  CHECK_RC=$?
  set -e
}
run_checker
assert_eq 0 "$CHECK_RC" 'checker should be green after migration'

psql -c 'REVOKE INSERT ON TABLE public.live_strategy_operator_events FROM ralph;' >/dev/null
run_checker
assert_eq 1 "$CHECK_RC" 'checker did not detect revoked operator-event INSERT'
assert_contains "$TMP/checker.out" 'live_strategy_operator_events.INSERT' 'checker did not name revoked event INSERT'
migration -v runtime_role=ralph >/dev/null
run_checker
assert_eq 0 "$CHECK_RC" 'checker did not clear after event INSERT restore'

psql -c 'REVOKE USAGE ON SEQUENCE public.live_strategy_operator_events_id_seq FROM ralph;' >/dev/null
run_checker
assert_eq 1 "$CHECK_RC" 'checker did not detect revoked operator-event sequence USAGE'
assert_contains "$TMP/checker.out" 'live_strategy_operator_events_id_seq.USAGE' 'checker did not name revoked event sequence USAGE'
migration -v runtime_role=ralph >/dev/null
run_checker
assert_eq 0 "$CHECK_RC" 'checker did not clear after sequence USAGE restore'
echo '  PASS: generic checker detects and clears event INSERT/sequence USAGE drift'

echo 'issue #1986: runtime authorization ACL repair passed on isolated PostgreSQL'
