#!/usr/bin/env bash
# Disposable PostgreSQL 16; no published ports or production connection.
set -euo pipefail
repo_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cid=$(docker run -d --rm --network none -e POSTGRES_HOST_AUTH_METHOD=trust -v "$repo_dir:/repo:ro" postgres:16)
trap 'docker rm -f "$cid" >/dev/null' EXIT
ready=false
for _ in {1..30}; do
    if docker exec "$cid" pg_isready -U postgres >/dev/null 2>&1; then ready=true; break; fi
    sleep 1
done
[[ "$ready" == true ]] || { echo 'PostgreSQL startup failed' >&2; exit 1; }
psql_test() { docker exec "$cid" psql -X -U postgres -v ON_ERROR_STOP=1 "$@"; }
fixture() {
    psql_test -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;' >/dev/null 2>&1
    psql_test -f /repo/scripts/test_issue_1935_null_boundaries.sql >/dev/null
}
migrate() { psql_test -f /repo/scripts/migrate_2026-09-15_issue_1935_null_boundaries.sql; }
assert_true() { [[ "$(psql_test -Atc "$1")" == t ]] || { echo "Assertion failed: $1" >&2; exit 1; }; }
fixture
migrate >/dev/null
migrate >/dev/null
assert_true "SELECT count(*)=2 FROM issue_1935_winner_archive_receipts"
assert_true "SELECT count(*)=2 FROM winners WHERE status='archived' AND NOT assignment_eligible AND discovery_data_end IS NULL"
assert_true "SELECT bool_and((before_winner - changed_fields) = (after_winner - changed_fields) AND before_run=after_run) FROM issue_1935_winner_archive_receipts"
assert_true "SELECT status='discovered' AND assignment_eligible FROM winners WHERE id='00000000-0000-0000-0000-000000000001'"
if psql_test -c "UPDATE issue_1935_winner_archive_receipts SET reason=reason" >/dev/null 2>&1; then
    echo 'Receipt mutation unexpectedly accepted' >&2; exit 1
fi
if psql_test -c "TRUNCATE issue_1935_winner_archive_receipts" >/dev/null 2>&1; then
    echo 'Receipt truncation unexpectedly accepted' >&2; exit 1
fi
psql_test -c "UPDATE runs SET marker='drift' WHERE optimization_mode='pa'" >/dev/null
if migrate >/dev/null 2>&1; then echo 'Run drift unexpectedly accepted' >&2; exit 1; fi
assert_true "SELECT count(*)=2 FROM issue_1935_winner_archive_receipts"
# Each unexpected state must roll back both winner updates and the receipt DDL.
for mutation in \
    "UPDATE winners SET edge_status='edge_validated' WHERE strategy_type_id='stoch_pop'" \
    "UPDATE winners SET discovery_data_end='2026-07-13' WHERE strategy_type_id='stoch_pop'" \
    "UPDATE winners SET winner_mode=NULL WHERE strategy_type_id='stoch_pop'" \
    "UPDATE runs SET optimization_mode='eval' WHERE optimization_mode='pa' AND strategy_type_id='stoch_pop'" \
    "UPDATE runs SET evaluated_end='2026-06-03' WHERE optimization_mode='pa' AND strategy_type_id='stoch_pop'" \
    "INSERT INTO live_strategies(winner_id) VALUES ('d8850bb7-4085-40c5-b52e-8184ca5cad4e')" \
    "INSERT INTO forward_test_bench(winner_id) VALUES ('d8850bb7-4085-40c5-b52e-8184ca5cad4e')" \
    "INSERT INTO run_trade_artifacts(run_id) VALUES ('d27dfa05-cc37-4ca0-9d6f-551d6974132c')"; do
    fixture
    psql_test -c "$mutation" >/dev/null
    if migrate >/dev/null 2>&1; then echo "Unexpected success: $mutation" >&2; exit 1; fi
    assert_true "SELECT bool_and(status='discovered' AND assignment_eligible AND assignment_ineligible_reason IS NULL) FROM winners"
    assert_true "SELECT to_regclass('issue_1935_winner_archive_receipts') IS NULL"
done
echo 'PASS: application, rerun, immutable receipts, unrelated row, eight atomic refusal cases'
