#!/usr/bin/env bash
# scripts/__tests__/migrate_2026-08-24_1401_retire_live_strategy_321.test.sh
#
# Proves #1401's one-seat retirement migration against only an ephemeral
# postgres:16 container. It never contacts host psql, a shared database, or
# production. The migration is allowed to disable exactly live_strategies.id=321
# when (and only when) its exact rejected live-seat identity remains safe.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-24_1401_retire_live_strategy_321.sql"
CONTAINER="ralph-1401-retire-321-$$"
IMAGE="postgres:16"
DB="postgres"
TARGET_WINNER="bdb3d773-5a5f-47b3-a5c9-5a48b588b4ea"
OTHER_WINNER="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
PASS=0
FAIL=0

pass() { printf '  PASS: %s\n' "$1"; PASS=$((PASS + 1)); }
fail() { printf '  FAIL: %s\n' "$1" >&2; FAIL=$((FAIL + 1)); }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

if [[ ! -f "$MIGRATION" ]]; then
    printf 'FAIL: #1401 migration not found: %s\n' "$MIGRATION" >&2
    exit 1
fi

# A local Docker capability gap is not a migration result. Report it plainly so
# callers do not mistake a skipped real-Postgres test for a pass.
if ! command -v docker >/dev/null 2>&1; then
    printf 'SKIP: #1401 ephemeral postgres test not runnable: docker is unavailable\n'
    exit 0
fi
if ! docker info >/dev/null 2>&1; then
    printf 'SKIP: #1401 ephemeral postgres test not runnable: docker daemon is unavailable\n'
    exit 0
fi

q() {
    docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -At -q -v ON_ERROR_STOP=1 "$@"
}
run_sql() {
    docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1
}
apply_migration() {
    docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1 < "$MIGRATION"
}

seed_db() {
    local database="$1"

    docker exec "$CONTAINER" psql -U postgres -d postgres -q -v ON_ERROR_STOP=1 \
        -c "DROP DATABASE IF EXISTS \"$database\";" >/dev/null
    docker exec "$CONTAINER" psql -U postgres -d postgres -q -v ON_ERROR_STOP=1 \
        -c "CREATE DATABASE \"$database\";" >/dev/null
    DB="$database"

    run_sql <<SQL
CREATE TABLE sim_accounts (
    id INTEGER PRIMARY KEY,
    name VARCHAR NOT NULL
);

CREATE TABLE winners (
    id UUID PRIMARY KEY,
    edge_status VARCHAR NOT NULL,
    marker TEXT NOT NULL
);

CREATE TABLE live_strategies (
    id INTEGER PRIMARY KEY,
    winner_id UUID NOT NULL REFERENCES winners(id),
    sim_account_id INTEGER NOT NULL REFERENCES sim_accounts(id),
    role VARCHAR(20) NOT NULL,
    is_enabled BOOLEAN NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    marker TEXT NOT NULL
);

CREATE TABLE live_positions (
    id SERIAL PRIMARY KEY,
    live_strategy_id INTEGER NOT NULL REFERENCES live_strategies(id),
    closed_at TIMESTAMPTZ
);

CREATE TABLE prop_farm_accounts (
    id INTEGER PRIMARY KEY,
    sim_account_id INTEGER NOT NULL REFERENCES sim_accounts(id),
    status VARCHAR NOT NULL
);

-- Exact canonical SQL classifier signature and taxonomy from #1377. The
-- migration under test must consume this function, never duplicate its list.
CREATE FUNCTION money_account_statuses() RETURNS TEXT[] AS \$\$
    SELECT ARRAY[
        'eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'payout_received'
    ]::TEXT[];
\$\$ LANGUAGE sql IMMUTABLE;

INSERT INTO sim_accounts (id, name) VALUES
    (41, 'SimRalph-41'),
    (42, 'SimRalph-42');

INSERT INTO winners (id, edge_status, marker) VALUES
    ('$TARGET_WINNER', 'edge_rejected', 'target-winner'),
    ('$OTHER_WINNER', 'edge_validated', 'sibling-winner');

-- Terminal associations prove the migration consults the canonical classifier
-- rather than rejecting every prop_farm_accounts row.
INSERT INTO prop_farm_accounts (id, sim_account_id, status) VALUES
    (901, 41, 'closed'),
    (902, 41, 'blown');

INSERT INTO live_strategies (id, winner_id, sim_account_id, role, is_enabled, updated_at, marker) VALUES
    (321, '$TARGET_WINNER', 41, 'live', TRUE, '2000-01-01 00:00:00+00', 'target-seat'),
    (322, '$OTHER_WINNER', 42, 'live', TRUE, '2000-01-01 00:00:00+00', 'collateral-sentinel');
SQL
}

migration_must_fail() {
    local label="$1"
    local output

    if output="$(apply_migration 2>&1)"; then
        fail "$label: migration unexpectedly succeeded"
    elif [[ "$output" == *"#1401"* ]]; then
        pass "$label: migration failed closed with a #1401 error"
    else
        fail "$label: migration failed without a clear #1401 error: $output"
    fi
}

printf '%s\n' '═══ #1401 retire live_strategies.id=321 (ephemeral postgres:16) ═══'
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test "$IMAGE" >/dev/null
for _ in $(seq 1 60); do
    if docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1; then
        break
    fi
    sleep 1
done
docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 || {
    printf 'FAIL: #1401 ephemeral postgres container did not become ready\n' >&2
    exit 1
}
printf '  container db identity: %s\n' "$(q -c "SELECT current_database() || ' port=' || coalesce(inet_server_port()::text, 'unix-socket');")"

printf '%s\n' '── happy path, row-count assertion, and collateral proof ──'
seed_db happy
run_sql <<'SQL'
CREATE TABLE fixture_before AS
SELECT id, to_jsonb(live_strategies) AS row_state
FROM live_strategies;
SQL
if output="$(apply_migration 2>&1)"; then
    if [[ "$output" == *"#1401 first apply: updated exactly 1 row"* ]]; then
        pass "first apply reports exactly one affected row"
    else
        fail "first apply did not emit the exact-one-row #1401 notice: $output"
    fi
else
    fail "happy-path migration failed: $output"
fi

[[ "$(q -c "SELECT count(*) FROM live_strategies WHERE id=321 AND is_enabled=FALSE;")" == "1" ]] \
    && pass "target seat 321 is disabled" \
    || fail "target seat 321 was not disabled"
[[ "$(q -c "SELECT count(*) FROM prop_farm_accounts WHERE sim_account_id=41 AND status IN ('blown','closed');")" == "2" ]] \
    && pass "terminal blown/closed associations permit retirement" \
    || fail "terminal prop-account associations did not permit retirement"
[[ "$(q -c "SELECT count(*) FROM live_strategies ls JOIN fixture_before b USING (id) WHERE ls.id=321 AND (to_jsonb(ls) - ARRAY['is_enabled','updated_at']) IS NOT DISTINCT FROM (b.row_state - ARRAY['is_enabled','updated_at']) AND ls.updated_at IS DISTINCT FROM (b.row_state->>'updated_at')::timestamptz;")" == "1" ]] \
    && pass "target changed only is_enabled and updated_at" \
    || fail "target row changed a field other than is_enabled/updated_at"
[[ "$(q -c "SELECT count(*) FROM live_strategies ls FULL JOIN fixture_before b USING (id) WHERE ls.id IS DISTINCT FROM 321 AND (ls.id IS NULL OR b.id IS NULL OR to_jsonb(ls) IS DISTINCT FROM b.row_state);")" == "0" ]] \
    && pass "all non-target live_strategies rows remain byte/value identical" \
    || fail "a non-target live_strategies row changed"
[[ "$(q -c "SELECT count(*) FROM winners WHERE id='$TARGET_WINNER' AND edge_status='edge_rejected' AND marker='target-winner';")" == "1" ]] \
    && pass "winner #773-equivalent data remains unchanged" \
    || fail "target winner was changed"
run_sql <<'SQL'
CREATE TABLE fixture_after_first_apply AS
SELECT id, to_jsonb(live_strategies) AS row_state
FROM live_strategies;
SQL

printf '%s\n' '── reapply behavior ──'
if output="$(apply_migration 2>&1)"; then
    if [[ "$output" == *"#1401 reapply: exact target remains safely disabled; no rows changed"* ]]; then
        pass "reapply proves exact disabled target and changes no rows"
    else
        fail "reapply did not emit the safe no-change #1401 notice: $output"
    fi
else
    fail "reapply failed instead of proving safe disabled state: $output"
fi
[[ "$(q -c "SELECT count(*) FROM live_strategies ls FULL JOIN fixture_before b USING (id) WHERE ls.id IS DISTINCT FROM 321 AND (ls.id IS NULL OR b.id IS NULL OR to_jsonb(ls) IS DISTINCT FROM b.row_state);")" == "0" ]] \
    && pass "reapply left collateral rows unchanged" \
    || fail "reapply changed collateral rows"
[[ "$(q -c "SELECT count(*) FROM live_strategies ls FULL JOIN fixture_after_first_apply a USING (id) WHERE ls.id IS NULL OR a.id IS NULL OR to_jsonb(ls) IS DISTINCT FROM a.row_state;")" == "0" ]] \
    && pass "reapply did not change target updated_at or any other state" \
    || fail "reapply changed state despite its no-op contract"

printf '%s\n' '── winners.edge_status lock survives guarded retirement ──'
seed_db winner_lock
run_sql <<'SQL'
CREATE OR REPLACE FUNCTION _1401_hold_target_update()
RETURNS trigger AS $$
BEGIN
    -- The migration has already read and locked winners.edge_status when this
    -- trigger runs. Keep its transaction open long enough to observe a second
    -- session's normal UPDATE blocking on that row lock.
    PERFORM pg_sleep(4);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER _1401_hold_target_update
BEFORE UPDATE ON live_strategies
FOR EACH ROW
WHEN (OLD.id = 321)
EXECUTE FUNCTION _1401_hold_target_update();
SQL

# Separate psql sessions inside the same disposable container prove the lock
# behavior against real PostgreSQL, rather than inferring it from SQL syntax.
docker exec -e PGAPPNAME=ralph-1401-retirement -i "$CONTAINER" \
    psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1 < "$MIGRATION" &
retirement_pid=$!
for _ in $(seq 1 80); do
    [[ "$(q -c "SELECT count(*) FROM pg_stat_activity WHERE application_name='ralph-1401-retirement' AND wait_event='PgSleep';")" == "1" ]] && break
    sleep 0.05
done
if [[ "$(q -c "SELECT count(*) FROM pg_stat_activity WHERE application_name='ralph-1401-retirement' AND wait_event='PgSleep';")" == "1" ]]; then
    pass "retirement transaction reached its guarded-update hold"
else
    fail "retirement transaction never reached its guarded-update hold"
fi

docker exec -e PGAPPNAME=ralph-1401-edge-update "$CONTAINER" \
    psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1 \
    -c "UPDATE winners SET edge_status='edge_validated' WHERE id='$TARGET_WINNER';" &
edge_update_pid=$!
for _ in $(seq 1 40); do
    [[ "$(q -c "SELECT count(*) FROM pg_stat_activity WHERE application_name='ralph-1401-edge-update' AND wait_event_type='Lock';")" == "1" ]] && break
    sleep 0.05
done
if [[ "$(q -c "SELECT count(*) FROM pg_stat_activity WHERE application_name='ralph-1401-edge-update' AND wait_event_type='Lock';")" == "1" ]]; then
    pass "concurrent winners.edge_status update blocks on the retirement lock"
else
    fail "concurrent winners.edge_status update did not block on the retirement lock"
fi
[[ "$(q -c "SELECT edge_status FROM winners WHERE id='$TARGET_WINNER';")" == "edge_rejected" ]] \
    && pass "rejection condition remains true until the retirement commits" \
    || fail "rejection condition changed before the guarded retirement committed"
if wait "$retirement_pid"; then
    pass "guarded retirement completed while holding winners lock through commit"
else
    fail "guarded retirement failed during winner-lock regression"
fi
if wait "$edge_update_pid"; then
    pass "concurrent winner update completed only after retirement commit"
else
    fail "concurrent winner update failed after retirement commit"
fi
[[ "$(q -c "SELECT is_enabled FROM live_strategies WHERE id=321;")" == "f" ]] \
    && pass "winner-lock regression still retired only the guarded target" \
    || fail "winner-lock regression did not retire target seat"
[[ "$(q -c "SELECT edge_status FROM winners WHERE id='$TARGET_WINNER';")" == "edge_validated" ]] \
    && pass "concurrent edge-status update became visible after commit" \
    || fail "concurrent edge-status update did not complete after commit"

printf '%s\n' '── stale/misidentified seat blocks ──'
seed_db wrong_winner
run_sql <<SQL
UPDATE live_strategies SET winner_id='$OTHER_WINNER' WHERE id=321;
SQL
migration_must_fail "wrong winner identity"
[[ "$(q -c "SELECT is_enabled FROM live_strategies WHERE id=321;")" == "t" ]] \
    && pass "wrong-winner target remains enabled after refusal" \
    || fail "wrong-winner refusal mutated target"

seed_db open_position
run_sql <<'SQL'
INSERT INTO live_positions (live_strategy_id, closed_at) VALUES (321, NULL);
SQL
migration_must_fail "open live position"
[[ "$(q -c "SELECT is_enabled FROM live_strategies WHERE id=321;")" == "t" ]] \
    && pass "open-position target remains enabled after refusal" \
    || fail "open-position refusal mutated target"

printf '%s\n' '── canonical money-account statuses block ──'
for status in eval eval_passed pa_pending pa_active funded payout_received; do
    seed_db "binding_${status}"
    run_sql <<SQL
INSERT INTO prop_farm_accounts (id, sim_account_id, status) VALUES (903, 41, '$status');
SQL
    migration_must_fail "$status prop-account binding"
    [[ "$(q -c "SELECT is_enabled FROM live_strategies WHERE id=321;")" == "t" ]] \
        && pass "$status-bound target remains enabled after refusal" \
        || fail "$status-bound refusal mutated target"
done

printf '%s\n' '─────────────────────────────────────────'
if [[ "$FAIL" -eq 0 ]]; then
    printf 'ALL PASS (%s checks)\n' "$PASS"
    exit 0
fi
printf 'FAIL: %s check(s) failed; %s passed\n' "$FAIL" "$PASS" >&2
exit 1
