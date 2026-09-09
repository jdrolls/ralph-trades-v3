#!/usr/bin/env bash
# Behavior test for scripts/archive_telemetry.py against ephemeral Postgres.
# Never uses host port 5432.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$ROOT/scripts/migrate_2026-09-09_1705_telemetry_tier.sql"
SCRIPT="$ROOT/scripts/archive_telemetry.py"
CONTAINER="ralph-1705-archive-test-$$"
DB="telemetry_archive_job"
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
[[ -f "$MIGRATION" && -f "$SCRIPT" ]] || { echo 'FAIL: required files missing'; exit 1; }

docker run -d --name "$CONTAINER" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD=test postgres:16 >/dev/null
for _ in $(seq 1 60); do docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break; sleep 1; done
HOSTPORT="$(docker port "$CONTAINER" 5432/tcp | head -1 | sed 's/.*://')"
[[ "$HOSTPORT" != "5432" ]] || { echo 'FAIL: published port is 5432'; exit 1; }
docker exec "$CONTAINER" createdb -U postgres "$DB"
p() { docker exec -i "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
q() { docker exec "$CONTAINER" psql -X -U postgres -d "$DB" -tAq -c "$1"; }

p >/dev/null <<'SQL'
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
SQL
p < "$MIGRATION" >/dev/null

p >/dev/null <<'SQL'
INSERT INTO nt_account_snapshots (account_name, cash_value, net_liquidation, observed_at, received_at)
VALUES
  ('OLD', 10, 10, NOW() - INTERVAL '60 days', NOW() - INTERVAL '60 days'),
  ('OLD2', 11, 11, NOW() - INTERVAL '50 days', NOW() - INTERVAL '50 days'),
  ('NEW', 20, 20, NOW() - INTERVAL '1 day', NOW() - INTERVAL '1 day');
INSERT INTO nt_tick_heartbeats (instrument, last_tick_utc, received_at)
VALUES
  ('GC', NOW() - INTERVAL '30 days', NOW() - INTERVAL '30 days'),
  ('ES', NOW() - INTERVAL '1 day', NOW() - INTERVAL '1 day');
SQL

export DATABASE_URL="postgresql://postgres:test@127.0.0.1:${HOSTPORT}/${DB}"
expect() { [[ "$1" == "$2" ]] || { echo "FAIL: expected [$2], got [$1]"; exit 1; }; }

DRY_OUT="$(python3 "$SCRIPT" --dry-run --allow-rth --table both --batch-size 100)"
echo "$DRY_OUT" | grep -q '^SUMMARY: table=nt_account_snapshots' || { echo "FAIL: missing snapshot SUMMARY"; echo "$DRY_OUT"; exit 1; }
echo "$DRY_OUT" | grep -q 'status=dry-run' || { echo "FAIL: dry-run status missing"; echo "$DRY_OUT"; exit 1; }
expect "$(q "SELECT COUNT(*) FROM nt_account_snapshots")" "3"
expect "$(q "SELECT COUNT(*) FROM telemetry_archive.nt_account_snapshots")" "0"
expect "$(q "SELECT COUNT(*) FROM nt_tick_heartbeats")" "2"
expect "$(q "SELECT COUNT(*) FROM telemetry_archive.nt_tick_heartbeats")" "0"

# batch-size 1 must loop until the aged set is drained (GLM review #1705).
APPLY_OUT="$(python3 "$SCRIPT" --apply --allow-rth --table both --batch-size 1 --max-seconds 30)"
echo "$APPLY_OUT" | grep -q 'status=ok' || { echo "FAIL: apply did not report ok"; echo "$APPLY_OUT"; exit 1; }
expect "$(q "SELECT COUNT(*) FROM nt_account_snapshots")" "1"
expect "$(q "SELECT account_name FROM nt_account_snapshots")" "NEW"
expect "$(q "SELECT COUNT(*) FROM telemetry_archive.nt_account_snapshots")" "2"
expect "$(q "SELECT COUNT(*) FROM nt_tick_heartbeats")" "1"
expect "$(q "SELECT instrument FROM nt_tick_heartbeats")" "ES"
expect "$(q "SELECT COUNT(*) FROM telemetry_archive.nt_tick_heartbeats")" "1"
expect "$(q "SELECT COUNT(*) FILTER (WHERE storage_tier='cold') FROM nt_account_snapshots_all")" "2"
expect "$(q "SELECT COUNT(*) FROM nt_account_snapshots_all")" "3"

# Tamper: put a mismatched archive row for a still-hot aged insert, then apply must abort.
p >/dev/null <<'SQL'
INSERT INTO nt_account_snapshots (id, account_name, cash_value, net_liquidation, observed_at, received_at)
VALUES (8001, 'TAMPER', 30, 30, NOW() - INTERVAL '60 days', NOW() - INTERVAL '60 days');
INSERT INTO telemetry_archive.nt_account_snapshots
  (id, account_name, cash_value, net_liquidation, observed_at, received_at)
VALUES (8001, 'TAMPER', 99, 30, NOW() - INTERVAL '60 days', NOW() - INTERVAL '60 days');
SQL
set +e
TAMPER_OUT="$(python3 "$SCRIPT" --apply --allow-rth --table snapshots --batch-size 100 --hot-days-snapshots 45 2>&1)"
TAMPER_RC=$?
set -e
[[ "$TAMPER_RC" -eq 2 ]] || { echo "FAIL: tamper apply rc=$TAMPER_RC want 2"; echo "$TAMPER_OUT"; exit 1; }
echo "$TAMPER_OUT" | grep -q 'aborted_verify' || { echo "FAIL: tamper missing aborted_verify"; echo "$TAMPER_OUT"; exit 1; }
expect "$(q "SELECT cash_value::int FROM nt_account_snapshots WHERE id=8001")" "30"

echo "PASS archive_telemetry.py"
