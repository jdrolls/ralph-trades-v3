#!/usr/bin/env bash
# End-to-end #1150 proof. This test starts an isolated unix-socket PostgreSQL
# instance; it never connects to localhost or the host default PostgreSQL port.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$ROOT/scripts/migrate_2026-07-22_default_privileges.sql"
CHECKER="$ROOT/scripts/check_runtime_privileges.ts"

PG_BIN_DIR=""
if [[ -x /opt/homebrew/opt/postgresql@14/bin/initdb && -x /opt/homebrew/opt/postgresql@14/bin/pg_ctl ]]; then
  PG_BIN_DIR=/opt/homebrew/opt/postgresql@14/bin
elif command -v initdb >/dev/null 2>&1 && command -v pg_ctl >/dev/null 2>&1 && command -v psql >/dev/null 2>&1; then
  PG_BIN_DIR="$(dirname "$(command -v initdb)")"
else
  for candidate in /opt/homebrew/opt/postgresql@16/bin /opt/homebrew/opt/postgresql@15/bin /opt/homebrew/opt/postgresql@13/bin; do
    if [[ -x "$candidate/initdb" && -x "$candidate/pg_ctl" && -x "$candidate/psql" ]]; then
      PG_BIN_DIR="$candidate"
      break
    fi
  done
fi

if [[ -z "$PG_BIN_DIR" ]]; then
  echo "FAIL: initdb, pg_ctl, and psql were not found (checked PostgreSQL 14 Homebrew path, PATH, and Homebrew opt dirs)" >&2
  exit 1
fi

INITDB="$PG_BIN_DIR/initdb"
PG_CTL="$PG_BIN_DIR/pg_ctl"
PSQL_BIN="$PG_BIN_DIR/psql"
TMP="$(mktemp -d)"
DATA_DIR="$TMP/data"
SOCKET_DIR="$TMP/socket"
PORT=""
STARTED=0

cleanup() {
  if [[ "$STARTED" -eq 1 ]]; then
    "$PG_CTL" -D "$DATA_DIR" stop -m immediate >/dev/null 2>&1 || true
  fi
  rm -rf "$TMP"
}
trap cleanup EXIT

mkdir -p "$SOCKET_DIR"
"$INITDB" -D "$DATA_DIR" -U postgres -A trust >/dev/null

for candidate_port in 55432 55433 55434; do
  if "$PG_CTL" -D "$DATA_DIR" -o "-p $candidate_port -k $SOCKET_DIR -h ''" -w start >/dev/null 2>&1; then
    PORT="$candidate_port"
    STARTED=1
    break
  fi
done

if [[ -z "$PORT" ]]; then
  echo "FAIL: could not start isolated PostgreSQL on ports 55432, 55433, or 55434" >&2
  exit 1
fi

ADMIN_PSQL=("$PSQL_BIN" -h "$SOCKET_DIR" -p "$PORT" -U postgres -X -v ON_ERROR_STOP=1)
"${ADMIN_PSQL[@]}" -d postgres -c 'CREATE DATABASE priv1150;' >/dev/null
DB_PSQL=("${ADMIN_PSQL[@]}" -d priv1150)

# Mandatory target guard: print and verify identity before any test DDL/DCL.
# Connections here are unix-socket only, so inet_server_port() is NULL (TCP-only);
# current_setting('port') is socket-safe and reports the isolated instance's port.
echo 'SELECT current_database(), current_setting('"'"'port'"'"');'
TARGET_IDENTITY="$("${DB_PSQL[@]}" -tAq -c "SELECT current_database() || '|' || current_setting('port');")"
echo "$TARGET_IDENTITY"
if [[ "$TARGET_IDENTITY" != "priv1150|$PORT" ]]; then
  echo "FAIL: refusing writes; expected ephemeral priv1150|$PORT, got $TARGET_IDENTITY" >&2
  exit 1
fi

"${DB_PSQL[@]}" -c 'CREATE ROLE ralph LOGIN;' >/dev/null
for table in \
  alert_fires \
  incidents \
  alert_observations \
  incident_intake_checkpoints \
  remediation_attempts \
  consequential_actions \
  incident_verification_evidence \
  incident_intake_runs \
  archetype_certificate_events \
  archetype_catalog_snapshots \
  archetype_catalog_targets \
  evidence_velocity_plans \
  evidence_velocity_actions \
  evidence_velocity_repair_cycles \
  live_strategy_execution_authorizations \
  live_strategy_execution_authorization_events \
  live_strategy_operator_events \
  live_strategy_runtime_acknowledgements; do
  "${DB_PSQL[@]}" -c "CREATE TABLE public.$table (id bigserial PRIMARY KEY, payload text, updated_at timestamptz);" >/dev/null
done

assert_eq() {
  local expected="$1"
  local actual="$2"
  local message="$3"
  if [[ "$actual" != "$expected" ]]; then
    echo "FAIL: $message (expected $expected, got $actual)" >&2
    exit 1
  fi
}

assert_gt_zero() {
  local actual="$1"
  local message="$2"
  if [[ ! "$actual" =~ ^[0-9]+$ ]] || (( actual <= 0 )); then
    echo "FAIL: $message (expected positive integer, got $actual)" >&2
    exit 1
  fi
}

# 1. Missing and nonexistent runtime roles must fail loudly.
set +e
"${DB_PSQL[@]}" -f "$MIGRATION" >"$TMP/missing-runtime-role.out" 2>&1
RC=$?
set -e
if [[ "$RC" -eq 0 ]] || ! grep -Fq 'runtime_role is required' "$TMP/missing-runtime-role.out"; then
  echo 'FAIL: migration without runtime_role did not loudly fail' >&2
  exit 1
fi

set +e
"${DB_PSQL[@]}" -v runtime_role=ghost_role -f "$MIGRATION" >"$TMP/ghost-runtime-role.out" 2>&1
RC=$?
set -e
if [[ "$RC" -eq 0 ]] || ! grep -Fq 'does not exist' "$TMP/ghost-runtime-role.out"; then
  echo 'FAIL: migration accepted nonexistent runtime_role' >&2
  exit 1
fi

# 2. Reapplying the DCL is safe.
"${DB_PSQL[@]}" -v runtime_role=ralph -f "$MIGRATION" >/dev/null
"${DB_PSQL[@]}" -v runtime_role=ralph -f "$MIGRATION" >/dev/null

# 3. Default ACLs include the expected table and sequence entries for ralph.
DEFAULT_ACL_COUNT="$("${DB_PSQL[@]}" -tAq -c 'SELECT count(*) FROM pg_default_acl;')"
assert_gt_zero "$DEFAULT_ACL_COUNT" 'pg_default_acl is empty after migration'
TABLE_ACL="$("${DB_PSQL[@]}" -tAq -c "SELECT count(*) FROM pg_default_acl WHERE defaclobjtype = 'r' AND defaclacl::text LIKE '%ralph%';")"
SEQUENCE_ACL="$("${DB_PSQL[@]}" -tAq -c "SELECT count(*) FROM pg_default_acl WHERE defaclobjtype = 'S' AND defaclacl::text LIKE '%ralph%';")"
assert_gt_zero "$TABLE_ACL" 'table default ACL does not grant ralph'
assert_gt_zero "$SEQUENCE_ACL" 'sequence default ACL does not grant ralph'

# 4. Only future postgres-owned objects receive default access, and table writes
# remain deliberately absent.
"${DB_PSQL[@]}" -c 'CREATE TABLE public.post_migration_probe (id bigserial PRIMARY KEY, x integer);' >/dev/null
assert_eq t "$("${DB_PSQL[@]}" -tAq -c "SELECT has_table_privilege('ralph', 'public.post_migration_probe', 'SELECT');")" 'ralph lacks default table SELECT'
assert_eq f "$("${DB_PSQL[@]}" -tAq -c "SELECT has_table_privilege('ralph', 'public.post_migration_probe', 'INSERT');")" 'ralph unexpectedly has default table INSERT'
assert_eq t "$("${DB_PSQL[@]}" -tAq -c "SELECT has_sequence_privilege('ralph', 'public.post_migration_probe_id_seq', 'USAGE');")" 'ralph lacks default sequence USAGE'

# 5. Explicit manifest writes and structural sequence USAGE produce a green check.
for table in \
  alert_fires alert_observations remediation_attempts consequential_actions \
  incident_verification_evidence incident_intake_runs archetype_certificate_events \
  evidence_velocity_plans evidence_velocity_actions evidence_velocity_repair_cycles \
  live_strategy_execution_authorization_events live_strategy_operator_events; do
  "${DB_PSQL[@]}" -c "GRANT SELECT, INSERT ON TABLE public.$table TO ralph;" >/dev/null
done
for table in \
  incidents incident_intake_checkpoints archetype_catalog_snapshots \
  archetype_catalog_targets live_strategy_execution_authorizations \
  live_strategy_runtime_acknowledgements; do
  "${DB_PSQL[@]}" -c "GRANT SELECT, INSERT, UPDATE ON TABLE public.$table TO ralph;" >/dev/null
done
for table in \
  alert_fires incidents alert_observations incident_intake_checkpoints \
  remediation_attempts consequential_actions incident_verification_evidence \
  incident_intake_runs archetype_certificate_events archetype_catalog_snapshots \
  archetype_catalog_targets evidence_velocity_plans evidence_velocity_actions \
  evidence_velocity_repair_cycles live_strategy_execution_authorizations \
  live_strategy_execution_authorization_events live_strategy_operator_events \
  live_strategy_runtime_acknowledgements; do
  "${DB_PSQL[@]}" -c "GRANT USAGE ON SEQUENCE public.${table}_id_seq TO ralph;" >/dev/null
done

PSQL_PREFIX="$PSQL_BIN -h $SOCKET_DIR -p $PORT -U postgres -d priv1150"
run_check() {
  local output="$1"
  set +e
  RALPH_PRIV_CHECK_PSQL="$PSQL_PREFIX" bun "$CHECKER" >"$output" 2>&1
  CHECK_RC=$?
  set -e
}

run_check "$TMP/check-green.out"
assert_eq 0 "$CHECK_RC" 'runtime privilege check should be green'

# 6. Table-write drift is reported and fails with exit 1.
"${DB_PSQL[@]}" -c 'REVOKE INSERT ON TABLE public.archetype_certificate_events FROM ralph;' >/dev/null
run_check "$TMP/check-table-drift.out"
assert_eq 1 "$CHECK_RC" 'missing table INSERT should be drift (exit 1)'
if ! grep -Fq 'archetype_certificate_events.INSERT' "$TMP/check-table-drift.out"; then
  echo 'FAIL: table privilege drift output did not name archetype_certificate_events.INSERT' >&2
  exit 1
fi
"${DB_PSQL[@]}" -c 'GRANT INSERT ON TABLE public.archetype_certificate_events TO ralph;' >/dev/null
run_check "$TMP/check-table-restored.out"
assert_eq 0 "$CHECK_RC" 'runtime privilege check should recover after table grant'

# 7. Sequence USAGE drift is structural and independently detected.
"${DB_PSQL[@]}" -c 'REVOKE USAGE ON SEQUENCE public.evidence_velocity_plans_id_seq FROM ralph;' >/dev/null
run_check "$TMP/check-sequence-drift.out"
assert_eq 1 "$CHECK_RC" 'missing sequence USAGE should be drift (exit 1)'
if ! grep -Fq 'evidence_velocity_plans_id_seq.USAGE' "$TMP/check-sequence-drift.out"; then
  echo 'FAIL: sequence privilege drift output did not name evidence_velocity_plans_id_seq.USAGE' >&2
  exit 1
fi
"${DB_PSQL[@]}" -c 'GRANT USAGE ON SEQUENCE public.evidence_velocity_plans_id_seq TO ralph;' >/dev/null
run_check "$TMP/check-sequence-restored.out"
assert_eq 0 "$CHECK_RC" 'runtime privilege check should recover after sequence grant'

# 8. A manifest/database structural mismatch is a hard drift failure.
"${DB_PSQL[@]}" -c 'DROP TABLE public.archetype_catalog_targets;' >/dev/null
run_check "$TMP/check-missing-table.out"
if [[ "$CHECK_RC" -eq 0 ]] || ! grep -Fq 'archetype_catalog_targets' "$TMP/check-missing-table.out"; then
  echo 'FAIL: missing manifest table was not reported' >&2
  exit 1
fi

echo 'issue #1150: default privileges + runtime privilege check passed on ephemeral pg'
