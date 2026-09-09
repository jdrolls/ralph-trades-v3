#!/usr/bin/env bash
# Hermetic PostgreSQL 16 container test for scripts/enable_pg_stat_statements.sh
# (issue #1824).
#
# Boots ONE unpublished postgres:16 container (no shared_preload_libraries
# configured, like ralph-live today) and drives the REAL script through its
# overridable PSQL_ADMIN / PG_RESTART_CMD channels — no sudo, no host postgres,
# no configured DB, no host-port 5432. Restarts are real `docker restart`s of
# the container so pg_postmaster_start_time() genuinely advances and the
# post-restart verification actually exercises a fresh postmaster.
#
# Cases:
#   1. GATE BLOCKED       — one open live_positions row → exit 2, NOTHING
#                           changed (no restart attempted, no pending ALTER SYSTEM)
#   2. GATE FAIL-CLOSED   — live_positions missing → exit 3, nothing changed
#   3. FLAT-BOOK HAPPY    — zero rows → exit 0, library loaded + verified
#   4. IDEMPOTENT         — rerun → ALREADY ENABLED fast path, no second restart
#   5. APPEND MERGE       — existing preload lib is preserved, not overwritten
#
# "Nothing changed" in cases 1-2 is proven BOTH ways (reviewer finding on the
# first draft): SHOW alone cannot see a pending ALTER SYSTEM write (it lands in
# postgresql.auto.conf and is invisible until restart), so the assertions check
# pg_file_settings for a pending shared_preload_libraries row AND a restart
# stub that records invocation and fails (exit 42) — the marker file must NOT
# exist after a refused run.
#
# Gotcha #81 discipline: exit codes captured with `RC=0; cmd || RC=$?`.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/enable_pg_stat_statements.sh"
CONTAINER="ralph-1824-pgss-test-$$"
STUB_DIR="$(mktemp -d)"
STUB_MARKER="$STUB_DIR/restart-invoked"

[[ -f "$SCRIPT" ]] || { echo "FAIL: script not found at $SCRIPT"; exit 1; }

FAIL_COUNT=0
fail() { printf 'FAIL: %s\n' "$1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }
pass() { printf 'PASS: %s\n' "$1"; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; rm -rf "$STUB_DIR"; }
trap cleanup EXIT

# Restart stub: records invocation in a marker file, then FAILS (exit 42).
# If the script wrongly attempts a restart on a refused path, both the marker
# and the non-zero exit betray it.
printf '#!/usr/bin/env bash\necho invoked >> %q\nexit 42\n' "$STUB_MARKER" > "$STUB_DIR/stub_restart.sh"
chmod +x "$STUB_DIR/stub_restart.sh"

# Overridden channels: stdin MUST flow to the in-container psql (`docker exec
# -i`) because the script feeds SQL on stdin (gotcha #98).
PSQL_ADMIN_OVERRIDE="docker exec -i $CONTAINER psql -U postgres -d postgres -X -v ON_ERROR_STOP=1"
RESTART_CMD="docker restart $CONTAINER"

run_script() { # $1 = restart command; stdout+stderr; exit code via || RC=$?
    PSQL_ADMIN="$PSQL_ADMIN_OVERRIDE" PG_RESTART_CMD="$1" bash "$SCRIPT"
}

q() { docker exec -i "$CONTAINER" psql -U postgres -d postgres -tAqX -c "$1"; }

wait_ready() {
    for _ in $(seq 1 60); do
        docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && return 0
        sleep 1
    done
    return 1
}

seed_live_positions() { # flat unless $1 = "open"
    q "DROP TABLE IF EXISTS live_positions;" >/dev/null
    q "CREATE TABLE live_positions (id int PRIMARY KEY, closed_at timestamptz);" >/dev/null
    if [[ "${1:-}" == "open" ]]; then
        q "INSERT INTO live_positions VALUES (1, NULL);" >/dev/null
    fi
}

preload_value() { q "SHOW shared_preload_libraries;"; }
ext_present() { [[ -n "$(q "SELECT 1 FROM pg_extension WHERE extname='pg_stat_statements';")" ]]; }
start_time() { q "SELECT pg_postmaster_start_time();"; }
pending_preload_rows() { q "SELECT count(*) FROM pg_file_settings WHERE name='shared_preload_libraries';"; }

printf '%s\n' 'Booting ephemeral PostgreSQL 16 (shared_preload_libraries empty).'
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test -e POSTGRES_DB=postgres postgres:16 >/dev/null
wait_ready || { echo 'FAIL: PostgreSQL never became ready'; exit 1; }
[[ "$(preload_value)" == "" ]] \
    && pass 'fixture: shared_preload_libraries starts empty' \
    || fail "fixture: expected empty shared_preload_libraries, got '$(preload_value)'"

# ---- Case 1: GATE BLOCKED — open live_positions row must stop everything ----
echo '--- case 1: gate blocked (one open live_positions row) ---'
seed_live_positions open
RC=0
OUT="$(run_script "$STUB_DIR/stub_restart.sh" 2>&1)" || RC=$?
[[ $RC -eq 2 ]] \
    && pass 'exit code 2 with an open live_positions row' \
    || fail "expected exit 2, got $RC; output:
$OUT"
[[ "$(preload_value)" == "" ]] \
    && pass 'shared_preload_libraries still empty after refusal' \
    || fail "shared_preload_libraries changed despite refusal: '$(preload_value)'"
if ext_present; then fail 'extension created despite gate refusal'; else pass 'extension absent after refusal'; fi
grep -q 'REFUSING: 1 open live_positions row' <<<"$OUT" \
    && pass 'loud REFUSING message with row count' \
    || fail "no REFUSING message in output:
$OUT"
if [[ ! -f "$STUB_MARKER" ]]; then pass 'restart stub never invoked on the refused path'; else fail 'restart was attempted despite gate refusal'; fi
[[ "$(pending_preload_rows)" == "0" ]] \
    && pass 'no pending shared_preload_libraries write after refusal (pg_file_settings clean)' \
    || fail "pending ALTER SYSTEM write leaked through the gate: $(pending_preload_rows) row(s)"

# ---- Case 2: GATE FAIL-CLOSED — missing table must fail closed ----
echo '--- case 2: gate query fails (live_positions dropped) ---'
q "DROP TABLE live_positions;" >/dev/null
RC=0
OUT="$(run_script "$STUB_DIR/stub_restart.sh" 2>&1)" || RC=$?
[[ $RC -eq 3 ]] \
    && pass 'exit code 3 when the gate query fails' \
    || fail "expected exit 3, got $RC; output:
$OUT"
[[ "$(preload_value)" == "" ]] \
    && pass 'shared_preload_libraries still empty after fail-closed' \
    || fail "shared_preload_libraries changed despite fail-closed: '$(preload_value)'"
if ext_present; then fail 'extension created despite fail-closed'; else pass 'extension absent after fail-closed'; fi
grep -q 'gate query FAILED' <<<"$OUT" \
    && pass 'loud gate-query-failure message' \
    || fail "no gate-query-failure message in output:
$OUT"
if [[ ! -f "$STUB_MARKER" ]]; then pass 'restart stub never invoked on the fail-closed path'; else fail 'restart was attempted despite fail-closed'; fi
[[ "$(pending_preload_rows)" == "0" ]] \
    && pass 'no pending shared_preload_libraries write after fail-closed (pg_file_settings clean)' \
    || fail "pending ALTER SYSTEM write leaked through fail-closed: $(pending_preload_rows) row(s)"

# ---- Case 3: FLAT-BOOK HAPPY PATH — real restart, enablement verified ----
echo '--- case 3: flat-book happy path (real container restart) ---'
seed_live_positions
T0="$(start_time)"
RC=0
OUT="$(run_script "$RESTART_CMD" 2>&1)" || RC=$?
[[ $RC -eq 0 ]] \
    && pass 'exit code 0 on a flat book' \
    || fail "expected exit 0, got $RC; output:
$OUT"
grep -q 'pg_stat_statements' <<<"$(preload_value)" \
    && pass "shared_preload_libraries now contains pg_stat_statements ('$(preload_value)')" \
    || fail "shared_preload_libraries lacks pg_stat_statements: '$(preload_value)'"
if ext_present; then pass 'pg_stat_statements extension exists'; else fail 'extension missing after happy path'; fi
SS_ROWS="$(q 'SELECT count(*) FROM pg_stat_statements;' 2>/dev/null)" \
    && pass "SELECT from pg_stat_statements works (statements tracked: $SS_ROWS)" \
    || fail 'SELECT count(*) FROM pg_stat_statements failed — view not functional'
[[ "$(start_time)" != "$T0" ]] \
    && pass 'postmaster start time advanced (restart actually happened)' \
    || fail 'postmaster start time unchanged — no real restart'
if grep -q '^ERROR:' <<<"$OUT"; then fail "unexpected ERROR line in happy-path output:
$OUT"; else pass 'no ERROR lines in happy-path output'; fi

# ---- Case 4: IDEMPOTENT — rerun takes the ALREADY ENABLED fast path ----
echo '--- case 4: idempotent rerun (no second restart) ---'
T1="$(start_time)"
RC=0
OUT="$(run_script "$RESTART_CMD" 2>&1)" || RC=$?
[[ $RC -eq 0 ]] \
    && pass 'rerun exits 0' \
    || fail "expected exit 0 on rerun, got $RC; output:
$OUT"
grep -q 'ALREADY ENABLED' <<<"$OUT" \
    && pass 'ALREADY ENABLED fast path taken' \
    || fail "ALREADY ENABLED path not taken; output:
$OUT"
[[ "$(start_time)" == "$T1" ]] \
    && pass 'no second restart (postmaster start time unchanged)' \
    || fail 'postmaster restarted on the already-enabled fast path'

# ---- Case 5: APPEND MERGE — an existing preload entry must survive ----
echo '--- case 5: append merge (auto_explain preserved) ---'
# Re-seed the flat book so this case does not depend on the state left by case 3.
seed_live_positions
q "ALTER SYSTEM SET shared_preload_libraries = 'auto_explain';" >/dev/null
docker restart "$CONTAINER" >/dev/null
wait_ready || { echo 'FAIL: container never became ready after preload reconfig'; exit 1; }
[[ "$(preload_value)" == "auto_explain" ]] \
    && pass "fixture: SHOW shared_preload_libraries = 'auto_explain'" \
    || fail "fixture: expected 'auto_explain', got '$(preload_value)'"
RC=0
OUT="$(run_script "$RESTART_CMD" 2>&1)" || RC=$?
[[ $RC -eq 0 ]] \
    && pass 'append case exits 0' \
    || fail "expected exit 0 on append case, got $RC; output:
$OUT"
FINAL_PRELOAD="$(preload_value)"
if grep -q 'auto_explain' <<<"$FINAL_PRELOAD" && grep -q 'pg_stat_statements' <<<"$FINAL_PRELOAD"; then
    pass "append semantics preserved both entries ('$FINAL_PRELOAD')"
else
    fail "append lost an entry: '$FINAL_PRELOAD'"
fi
if ext_present; then pass 'extension still present after append'; else fail 'extension missing after append'; fi

if [[ "$FAIL_COUNT" -eq 0 ]]; then
    echo 'ALL CHECKS PASSED'
    exit 0
fi
printf 'FAIL: %d check(s) failed\n' "$FAIL_COUNT"
exit 1
