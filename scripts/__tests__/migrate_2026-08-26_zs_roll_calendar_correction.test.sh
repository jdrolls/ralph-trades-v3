#!/usr/bin/env bash
# Verifies the ZS-only forward roll-calendar correction on ephemeral PostgreSQL.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-08-26_zs_roll_calendar_correction.sql}"
CONTAINER="${CONTAINER:-zs_roll_calendar_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-zsrolltest}"
DB="zsroll"

psql_base() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" "$@"; }
psql_db() { psql_base -v ON_ERROR_STOP=1 "$@"; }
scalar() { psql_base -tAc "$1"; }
die() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available"
[ -f "$MIG" ] || die "migration not found: $MIG"

cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run failed"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "database creation failed"

psql_db >/dev/null <<'SQL' || die "schema seed failed"
CREATE TABLE instruments (id TEXT PRIMARY KEY);
CREATE TABLE instrument_roll_calendar (
  id BIGSERIAL PRIMARY KEY,
  instrument_id TEXT NOT NULL REFERENCES instruments(id),
  roll_date DATE NOT NULL,
  contract_month VARCHAR(8),
  source TEXT NOT NULL DEFAULT 'hardcoded_v1',
  notes TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uniq_roll_calendar ON instrument_roll_calendar(instrument_id, roll_date);
INSERT INTO instruments (id) VALUES ('ZS'), ('ZC');
INSERT INTO instrument_roll_calendar (instrument_id, roll_date, contract_month, source, notes) VALUES
  ('ZS', '2026-08-23', 'SEP2026', 'hardcoded_v1', 'grains: Mar/May/Jul/Sep/Dec'),
  ('ZS', '2026-11-22', 'DEC2026', 'hardcoded_v1', 'grains: Mar/May/Jul/Sep/Dec'),
  ('ZC', '2026-11-22', 'DEC2026', 'hardcoded_v1', 'grains: Mar/May/Jul/Sep/Dec'),
  ('ZS', '2028-05-01', 'CUS2028', 'operator_override', 'preserve me');
SQL

psql_db < "$MIG" >/dev/null || die "first migration apply failed"
[ "$(scalar "SELECT count(*) FROM instrument_roll_calendar WHERE instrument_id='ZS' AND source='hardcoded_v1';")" = "0" ] || die "baseline ZS rows survived"
[ "$(scalar "SELECT contract_month FROM instrument_roll_calendar WHERE instrument_id='ZS' AND roll_date='2026-08-26';")" = "NOV2026" ] || die "missing August ZS resolver transition"
[ "$(scalar "SELECT contract_month FROM instrument_roll_calendar WHERE instrument_id='ZS' AND roll_date='2026-10-26';")" = "JAN2027" ] || die "missing October ZS resolver transition"
[ "$(scalar "SELECT contract_month FROM instrument_roll_calendar WHERE instrument_id='ZS' AND roll_date='2027-01-01';")" = "MAR2027" ] || die "missing January ZS year-wrap transition"
# Match assertNoContractRoll's positive-evidence query shape: an enrollment on
# 2026-10-12 must see the actual 2026-10-26 transition inside its 14-day guard.
[ "$(scalar "SELECT roll_date FROM instrument_roll_calendar WHERE instrument_id='ZS' AND roll_date BETWEEN DATE '2026-10-12' AND DATE '2026-10-26' ORDER BY roll_date LIMIT 1;")" = "2026-10-26" ] || die "14-day guard misses October ZS rollover"
# The same guard must see the resolver's year-wrap transition on Jan 1, not an
# invented December transition while the resolver still selects January.
[ "$(scalar "SELECT roll_date FROM instrument_roll_calendar WHERE instrument_id='ZS' AND roll_date BETWEEN DATE '2026-12-18' AND DATE '2027-01-01' ORDER BY roll_date LIMIT 1;")" = "2027-01-01" ] || die "14-day guard misses January ZS year-wrap"
[ "$(scalar "SELECT count(*) FROM instrument_roll_calendar WHERE instrument_id='ZS' AND source='zs_cycle_correction_v1' AND contract_month ~ '^(FEB|APR|JUN|OCT|DEC)';")" = "0" ] || die "unlisted ZS month written"
[ "$(scalar "SELECT contract_month FROM instrument_roll_calendar WHERE instrument_id='ZC' AND roll_date='2026-11-22';")" = "DEC2026" ] || die "ZC row changed"
[ "$(scalar "SELECT count(*) FROM instrument_roll_calendar WHERE instrument_id='ZS' AND source='operator_override';")" = "1" ] || die "custom ZS row was removed"

before="$(scalar "SELECT count(*) FROM instrument_roll_calendar WHERE instrument_id='ZS';")"
psql_db < "$MIG" >/dev/null || die "second migration apply failed"
after="$(scalar "SELECT count(*) FROM instrument_roll_calendar WHERE instrument_id='ZS';")"
[ "$before" = "$after" ] || die "migration is not idempotent"

# A wrong operator override on an expected roll date must block the migration;
# ON CONFLICT DO NOTHING must never silently leave the contract gate incorrect.
psql_db -c "UPDATE instrument_roll_calendar SET contract_month='SEP2026', source='operator_override' WHERE instrument_id='ZS' AND roll_date='2026-08-26'" >/dev/null || die "conflict seed failed"
if psql_db < "$MIG" >/dev/null 2>&1; then
  die "migration accepted a conflicting expected-date ZS override"
fi
[ "$(scalar "SELECT contract_month FROM instrument_roll_calendar WHERE instrument_id='ZS' AND roll_date='2026-08-26';")" = "SEP2026" ] || die "failed migration did not roll back conflicting override"

printf 'PASS: ZS roll-calendar correction migration\n'
