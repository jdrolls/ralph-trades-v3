#!/usr/bin/env bash
# Hermetic PostgreSQL contract for #1705 telemetry-tier migration. Never uses host DB.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$ROOT/scripts/migrate_2026-09-09_1705_telemetry_tier.sql"
CONTAINER="ralph-1705-telemetry-test-$$"
DB="telemetry_tier"
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
[[ -f "$MIGRATION" ]] || { echo 'FAIL: migration missing'; exit 1; }

! grep -Eqi 'DROP TABLE[[:space:]]+.*winner_score_history|ALTER TABLE[[:space:]]+winner_score_history|DELETE FROM[[:space:]]+winner_score_history' "$MIGRATION" \
  || { echo 'FAIL: migration mutates winner_score_history'; exit 1; }
if grep -vE '^[[:space:]]*--' "$MIGRATION" | grep -Eq 'PARTITION BY RANGE'; then
  echo 'FAIL: migration partitions live tables'; exit 1
fi
! grep -Eq 'SET[[:space:]]+(lock_timeout|statement_timeout)' "$MIGRATION" \
  || { echo 'FAIL: migration sets a global timeout'; exit 1; }

docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test postgres:16 >/dev/null
for _ in $(seq 1 60); do docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break; sleep 1; done
docker exec "$CONTAINER" pg_isready -U postgres >/dev/null
p() { docker exec -i "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
q() { docker exec "$CONTAINER" psql -X -U postgres -d "$DB" -tAq -c "$1"; }
docker exec "$CONTAINER" createdb -U postgres "$DB"

p >/dev/null <<'SQL'
CREATE ROLE ralph LOGIN;
CREATE TABLE nt_account_snapshots (
    id              BIGSERIAL PRIMARY KEY,
    account_name    VARCHAR(100) NOT NULL,
    cash_value      NUMERIC(12, 2) NOT NULL,
    net_liquidation NUMERIC(12, 2) NOT NULL,
    realized_pnl    NUMERIC(12, 2),
    unrealized_pnl  NUMERIC(12, 2),
    buying_power    NUMERIC(12, 2),
    observed_at     TIMESTAMP WITH TIME ZONE NOT NULL,
    received_at     TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);
CREATE TABLE nt_tick_heartbeats (
    id             BIGSERIAL PRIMARY KEY,
    instrument     VARCHAR(100) NOT NULL,
    last_tick_utc  TIMESTAMP WITH TIME ZONE NOT NULL,
    tick_count     BIGINT,
    source         VARCHAR(40),
    raw_json       JSONB,
    received_at    TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    provider       VARCHAR(40)
);
CREATE TABLE winner_score_history (
    id SERIAL PRIMARY KEY,
    winner_id UUID,
    computed_at TIMESTAMP NOT NULL DEFAULT now(),
    fresh_score REAL
);
INSERT INTO winner_score_history (winner_id, fresh_score)
VALUES ('00000000-0000-0000-0000-000000000001', 1.0);
SQL

p < "$MIGRATION" >/dev/null
p < "$MIGRATION" >/dev/null

expect() { [[ "$1" == "$2" ]] || { echo "FAIL: expected [$2], got [$1]"; exit 1; }; }

expect "$(q "SELECT COUNT(*) FROM nt_latest_account_snapshots")" "0"
expect "$(q "SELECT COUNT(*) FROM telemetry_archive.nt_account_snapshots")" "0"

p >/dev/null <<'SQL'
INSERT INTO nt_account_snapshots (account_name, cash_value, net_liquidation, observed_at, received_at)
VALUES ('A1', 100, 100, '2026-01-01 00:00:00+00', '2026-01-01 00:00:00+00');
INSERT INTO nt_account_snapshots (account_name, cash_value, net_liquidation, observed_at, received_at)
VALUES ('A1', 200, 200, '2026-01-02 00:00:00+00', '2026-01-02 00:00:00+00');
INSERT INTO nt_account_snapshots (account_name, cash_value, net_liquidation, observed_at, received_at)
VALUES ('A1', 50, 50, '2026-01-01 12:00:00+00', '2026-01-01 12:00:00+00');
SQL
expect "$(q "SELECT cash_value::int FROM nt_latest_account_snapshots WHERE account_name='A1'")" "200"

p >/dev/null <<'SQL'
INSERT INTO nt_tick_heartbeats (instrument, last_tick_utc, received_at)
VALUES ('GC', '2026-01-01 00:00:00+00', '2026-01-01 00:00:00+00');
INSERT INTO nt_tick_heartbeats (instrument, last_tick_utc, received_at)
VALUES ('GC', '2026-01-02 00:00:00+00', '2026-01-02 00:00:00+00');
INSERT INTO nt_tick_heartbeats (instrument, last_tick_utc, received_at)
VALUES ('GC', '2026-01-01 12:00:00+00', '2026-01-01 12:00:00+00');
SQL
expect "$(q "SELECT received_at::date::text FROM nt_latest_tick_heartbeats WHERE instrument='GC'")" "2026-01-02"

p >/dev/null <<'SQL'
INSERT INTO telemetry_archive.nt_account_snapshots
  (id, account_name, cash_value, net_liquidation, observed_at, received_at)
VALUES (9001, 'COLD', 9, 9, '2025-01-01 00:00:00+00', '2025-01-01 00:00:00+00');
SQL
expect "$(q "SELECT COUNT(*) FILTER (WHERE storage_tier='hot') FROM nt_account_snapshots_all")" "3"
expect "$(q "SELECT COUNT(*) FILTER (WHERE storage_tier='cold') FROM nt_account_snapshots_all")" "1"

expect "$(q "SELECT telemetry_restore_account_snapshots(ARRAY[9001])")" "1"
expect "$(q "SELECT cash_value::int FROM nt_account_snapshots WHERE id=9001")" "9"

expect "$(q "SELECT COUNT(*) FROM winner_score_history")" "1"
expect "$(q "SELECT column_name FROM information_schema.columns WHERE table_name='winner_score_history' AND column_name='fresh_score'")" "fresh_score"

expect "$(q "SELECT COUNT(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname IN ('telemetry_restore_account_snapshots','telemetry_restore_tick_heartbeats','nt_latest_account_snapshots_upsert','nt_latest_tick_heartbeats_upsert')")" "4"

echo "PASS migrate_2026-09-09_1705_telemetry_tier"
