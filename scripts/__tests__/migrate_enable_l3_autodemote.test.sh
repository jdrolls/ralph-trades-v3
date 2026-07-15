#!/usr/bin/env bash
# #1074 — verifies the L3 autodemote cutover only against docker-exec Postgres.
# Never use host-level psql/default port: this fixture is an ephemeral container.

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="$REPO_ROOT/scripts/migrate_2026-07-14_enable_l3_autodemote.sql"
CONTAINER="ft1074_migtest"
IMAGE="postgres:16"
PW="ft1074test"
DB="ft1074"
PASS=0

psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
psql_admin() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d postgres -v ON_ERROR_STOP=1 "$@"; }
scalar() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -tAq -c "$1"; }
ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
identity() {
  echo "SELECT current_database(), inet_server_port();"
  psql_db -c "SELECT current_database(), inet_server_port();"
  [ "$(scalar "SELECT current_database()")" = "$DB" ] || die "refusing write: not ephemeral database $DB"
}
admin_identity() {
  echo "SELECT current_database(), inet_server_port();"
  psql_admin -c "SELECT current_database(), inet_server_port();"
  [ "$(docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d postgres -tAq -c "SELECT current_database()")" = "postgres" ] \
    || die "refusing CREATE DATABASE: not the container postgres database"
}
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
[ -f "$MIG" ] || die "migration not found: $MIG"

echo "═══ #1074 L3 autodemote cutover test (ephemeral $IMAGE) ═══"
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
admin_identity
psql_admin -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

# DDL/write phase: emitted identity proves this is the docker-exec fixture.
identity
psql_db >/dev/null <<'SQL' || die "schema/seed"
CREATE TABLE ft_pipeline_config (
  id boolean PRIMARY KEY DEFAULT true CHECK (id),
  l3_monitor_autodemote_enabled boolean NOT NULL DEFAULT false
);
INSERT INTO ft_pipeline_config (id, l3_monitor_autodemote_enabled) VALUES (true, false);
SQL
ok "seeded existing singleton with autodemote=false"

# Each refusal must fail before the migration reaches either its DEFAULT DDL or
# singleton write, leaving the seeded false values available for an operator.
identity
if psql_db < "$MIG"; then
  die "missing expected_database unexpectedly succeeded"
fi
[ "$(scalar "SELECT l3_monitor_autodemote_enabled FROM ft_pipeline_config WHERE id = TRUE")" = "f" ] \
  || die "missing expected_database changed the singleton"
[ "$(scalar "SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum WHERE a.attrelid='ft_pipeline_config'::regclass AND a.attname='l3_monitor_autodemote_enabled'")" = "false" ] \
  || die "missing expected_database changed the schema default"
ok "missing expected_database refuses before DDL/write"

identity
if psql_db -v expected_database="wrong_${DB}" < "$MIG"; then
  die "mismatched expected_database unexpectedly succeeded"
fi
[ "$(scalar "SELECT l3_monitor_autodemote_enabled FROM ft_pipeline_config WHERE id = TRUE")" = "f" ] \
  || die "mismatched expected_database changed the singleton"
[ "$(scalar "SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum WHERE a.attrelid='ft_pipeline_config'::regclass AND a.attname='l3_monitor_autodemote_enabled'")" = "false" ] \
  || die "mismatched expected_database changed the schema default"
ok "mismatched expected_database refuses before DDL/write"

# The migration itself repeats identity checks before its DDL and write phases.
identity
psql_db -v expected_database="$DB" < "$MIG" || die "initial cutover apply"
[ "$(scalar "SELECT l3_monitor_autodemote_enabled FROM ft_pipeline_config WHERE id = TRUE")" = "t" ] \
  || die "existing false singleton was not changed to true"
ok "false-to-true singleton cutover is scoped to id=TRUE"

[ "$(scalar "SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum WHERE a.attrelid='ft_pipeline_config'::regclass AND a.attname='l3_monitor_autodemote_enabled'")" = "true" ] \
  || die "schema default is not true"
ok "schema default is true"

identity
psql_db -v expected_database="$DB" < "$MIG" || die "idempotent reapply"
[ "$(scalar "SELECT count(*) FROM ft_pipeline_config WHERE id = TRUE AND l3_monitor_autodemote_enabled = TRUE")" = "1" ] \
  || die "reapply did not preserve the enabled singleton"
ok "reapply is idempotent"

# DDL/write phase: delete/recreate verifies the durable DEFAULT, not only the cutover row.
identity
psql_db >/dev/null <<'SQL' || die "recreate singleton"
DELETE FROM ft_pipeline_config WHERE id = TRUE;
INSERT INTO ft_pipeline_config (id) VALUES (TRUE);
SQL
[ "$(scalar "SELECT l3_monitor_autodemote_enabled FROM ft_pipeline_config WHERE id = TRUE")" = "t" ] \
  || die "recreated singleton did not inherit true default"
ok "recreated singleton inherits autodemote=true"

# DDL/write phase: explicit false remains the emergency opt-out; the wrapper must not override it.
identity
psql_db -c "UPDATE ft_pipeline_config SET l3_monitor_autodemote_enabled = FALSE WHERE id = TRUE;" >/dev/null \
  || die "set emergency opt-out"
[ "$(scalar "SELECT l3_monitor_autodemote_enabled FROM ft_pipeline_config WHERE id = TRUE")" = "f" ] \
  || die "explicit false emergency opt-out was not retained"
if sed -n '/timeout "\$RUN_TIMEOUT" python3/,/ > "\$RUN_OUT"/p' "$REPO_ROOT/scripts/l3-monitor-wrapper.sh" | grep -q -- '--enable-autodemote'; then
  die "wrapper must not force --enable-autodemote; config false is the emergency opt-out"
fi
ok "explicit false remains emergency opt-out; wrapper does not force-enable"

echo "═══ #1074 cutover test PASSED ($PASS checks) ═══"
