#!/usr/bin/env bash
# scripts/__tests__/migrate_instrument_sl_floor.test.sh
#
# Verifies migrate_2026-06-16_instrument_sl_floor.sql (#653 Component 1) on an EPHEMERAL
# postgres:16 Docker container — ZERO risk to the production `ralph` DB. Proves the
# instrument_sl_floor view PARSES on real PG16 and computes the GREATEST(4, ceil(2*(pess+1)))
# floor correctly — the CEIL/GREATEST math and the NULL-pess fail-closed exclusion a string
# probe cannot catch (graduated FixIssue gotcha: new SQL constructs need a real-PG run, not
# just an information_schema column probe).
#
# AC1  migration runs clean (psql exit 0 + its own DO self-verify block)
# AC2  the instrument_sl_floor view exists
# AC3  the floor math is correct: RTY pess4->10, YM pess3->8, ES pess2->6, structural-min pess0->4
# AC4  fail-closed: a NULL-pess instrument produces NO view row (consumers block on missing floor)
# AC5  the migration is idempotent (CREATE OR REPLACE — safe to re-run)
# Auto-removes the container on exit.
#
# Requirements: a host with `docker`. Run as:
#   bash scripts/__tests__/migrate_instrument_sl_floor.test.sh

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-06-16_instrument_sl_floor.sql}"
CONTAINER="${CONTAINER:-instrument_sl_floor_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-slfloortest}"
DB=slf

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
scalar()  { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -tAc "$1"; }
ok()   { echo "  ✓ $*"; PASS=$((PASS+1)); }
die()  { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
[ -f "$MIG" ] || die "migration not found: $MIG"

echo "═══ #653 instrument_sl_floor migration test (ephemeral $IMAGE) ═══"

# ── boot container ──
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

# ── minimal faithful `instruments` schema: only the columns the view reads. The migration's
#    DO self-verify spot-checks RTY.v.0/YM.v.0 if present, so seed them with the real pess values.
psql_db >/dev/null <<'SQL' || die "seed schema"
CREATE TABLE instruments (
    id                          TEXT PRIMARY KEY,
    slippage_pessimistic_ticks  INTEGER
);
INSERT INTO instruments (id, slippage_pessimistic_ticks) VALUES
    ('RTY.v.0', 4),   -- expect floor 10
    ('YM.v.0',  3),   -- expect floor 8
    ('ES.v.0',  2),   -- expect floor 6
    ('ZERO.v.0',0),   -- expect floor 4 (structural min dominates)
    ('NUL.v.0', NULL);-- expect NO view row (fail-closed)
SQL
ok "AC0 minimal instruments schema seeded"

# ── AC1: migration applies clean (includes its own DO self-verify with RAISE) ──
# Pipe the host-side migration via stdin (psql runs INSIDE the container; a host -f path
# would not resolve there).
psql_db < "$MIG" >/tmp/slf_mig.out 2>&1 || { cat /tmp/slf_mig.out; die "AC1 migration apply failed"; }
grep -q "self-verify OK" /tmp/slf_mig.out || die "AC1 self-verify NOTICE not emitted"
ok "AC1 migration applied clean + self-verify NOTICE fired"

# ── AC2: view exists ──
[ "$(scalar "SELECT EXISTS(SELECT 1 FROM pg_views WHERE viewname='instrument_sl_floor');")" = "t" ] \
    || die "AC2 view missing"
ok "AC2 instrument_sl_floor view exists"

# ── AC3: floor math ──
[ "$(scalar "SELECT min_sl_ticks FROM instrument_sl_floor WHERE instrument_id='RTY.v.0';")" = "10" ] || die "AC3 RTY expected 10"
[ "$(scalar "SELECT min_sl_ticks FROM instrument_sl_floor WHERE instrument_id='YM.v.0';")"  = "8"  ] || die "AC3 YM expected 8"
[ "$(scalar "SELECT min_sl_ticks FROM instrument_sl_floor WHERE instrument_id='ES.v.0';")"  = "6"  ] || die "AC3 ES expected 6"
[ "$(scalar "SELECT min_sl_ticks FROM instrument_sl_floor WHERE instrument_id='ZERO.v.0';")" = "4" ] || die "AC3 ZERO (structural min) expected 4"
ok "AC3 floor math correct (RTY=10 YM=8 ES=6 structural-min=4)"

# ── AC4: fail-closed — NULL-pess instrument has NO floor row ──
[ "$(scalar "SELECT count(*) FROM instrument_sl_floor WHERE instrument_id='NUL.v.0';")" = "0" ] \
    || die "AC4 NULL-pess instrument should produce NO view row (fail-closed)"
ok "AC4 NULL-pess instrument excluded (consumers fail-closed on missing floor)"

# ── AC5: idempotent (CREATE OR REPLACE) ──
psql_db < "$MIG" >/tmp/slf_mig2.out 2>&1 || { cat /tmp/slf_mig2.out; die "AC5 re-apply failed"; }
[ "$(scalar "SELECT min_sl_ticks FROM instrument_sl_floor WHERE instrument_id='RTY.v.0';")" = "10" ] || die "AC5 floor changed after re-apply"
ok "AC5 migration is idempotent"

echo "─────────────────────────────────────────"
echo "ALL PASS ($PASS checks)"
exit 0
