#!/usr/bin/env bash
# scripts/__tests__/migrate_2026-07-29_instrument_bar_range_sl_floor.test.sh
#
# Verifies migrate_2026-07-29_instrument_bar_range_sl_floor.sql (issue #1336) on an
# EPHEMERAL postgres:16 Docker container — ZERO risk to the production `ralph` DB.
# Applies the #653 baseline first so the before/after floor change is exercised on real
# PG16, including the measured-bar-range seed, NULL handling, and enrollment predicate.
#
# AC1  median_1m_range_ticks is added as a nullable integer column
# AC2  baseline #653 floors are PL=10, YM=8, ES=6, ZN=4 before the new migration
# AC3  measured bar ranges tighten PL, NQ, MNQ, MGC, GC, MYM, and YM to their expected floors
# AC4  RTY, CL, SI, ES, and ZN retain their slippage/structural-dominated floors
# AC5  unmeasured SIL retains a non-NULL old floor through COALESCE(..., 0)
# AC6  NULL-pess NUL has no view row (fail-closed)
# AC7  the seed updates exactly the measured base symbols and no others
# AC8  the new migration is idempotent
# AC9  issue #1336 seat 755's PL sl=14 is sub-floor while sl=20 is allowed
# Auto-removes the container on exit.
#
# Requirements: a host with `docker`. Run as:
#   bash scripts/__tests__/migrate_2026-07-29_instrument_bar_range_sl_floor.test.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG_BASE="${MIG_BASE:-$REPO_ROOT/scripts/migrate_2026-06-16_instrument_sl_floor.sql}"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-07-29_instrument_bar_range_sl_floor.sql}"
CONTAINER="${CONTAINER:-instrument_bar_range_sl_floor_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-slfloortest}"
DB=slf

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
scalar()  { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -tAc "$1"; }
ok()      { echo "  ✓ $*"; PASS=$((PASS+1)); }
die()     { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "setup expected docker to be available, got unavailable"
[ -f "$MIG_BASE" ] || die "setup expected baseline migration file at '$MIG_BASE', got missing file"
[ -f "$MIG" ] || die "setup expected migration file at '$MIG', got missing file"

echo "═══ #1336 instrument bar-range SL-floor migration test (ephemeral $IMAGE) ═══"

# ── boot container ──
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "setup expected docker run exit 0, got non-zero"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "setup expected CREATE DATABASE exit 0, got non-zero"

# ── minimal faithful `instruments` schema: the migrations and view read the listed
#    production columns. The #653 self-verify spot-checks RTY.v.0/YM.v.0 when present.
psql_db >/dev/null <<'SQL' || die "setup expected seed schema to apply, got non-zero"
CREATE TABLE instruments (
    id                          TEXT PRIMARY KEY,
    symbol                      TEXT,
    tick_size                   REAL,
    tick_value                  REAL,
    point_value                 REAL,
    fee                         REAL,
    slippage_ticks              INTEGER,
    slippage_pessimistic_ticks  INTEGER
);
INSERT INTO instruments (id, slippage_pessimistic_ticks) VALUES
    ('PL.v.0',  4),
    ('NQ.v.0',  4),
    ('MNQ.v.0', 4),
    ('MGC.v.0', 4),
    ('GC.v.0',  4),
    ('MYM.v.0', 3),
    ('YM.v.0',  3),
    ('RTY.v.0', 4),
    ('CL.v.0',  5),
    ('SI.v.0',  4),
    ('ES.v.0',  2),
    ('ZN.v.0',  1),
    ('SIL.v.0', 4),
    ('NUL.v.0', NULL);
SQL

# Apply #653 before the new migration: this is the required before half of the proof.
# Pipe the host-side migration via stdin (psql runs INSIDE the container; a host -f path
# would not resolve there).
psql_db < "$MIG_BASE" >/tmp/instrument_bar_range_sl_floor_base.out 2>&1 || { cat /tmp/instrument_bar_range_sl_floor_base.out; die "AC2 baseline migration apply expected exit 0, got non-zero"; }

# ── AC2: baseline floors before the new migration ──
BASELINE_FLOORS="$(scalar "SELECT string_agg(instrument_id || ':' || min_sl_ticks::text, ',' ORDER BY instrument_id) FROM instrument_sl_floor WHERE instrument_id IN ('PL.v.0', 'YM.v.0', 'ES.v.0', 'ZN.v.0');")"
[ "$BASELINE_FLOORS" = "ES.v.0:6,PL.v.0:10,YM.v.0:8,ZN.v.0:4" ] \
    || die "AC2 baseline floors expected 'ES.v.0:6,PL.v.0:10,YM.v.0:8,ZN.v.0:4', got '$BASELINE_FLOORS'"
ok "AC2 baseline #653 floors are PL=10 YM=8 ES=6 ZN=4 before #1336"

# Apply the #1336 migration only after the baseline assertions above.
psql_db < "$MIG" >/tmp/instrument_bar_range_sl_floor_mig.out 2>&1 || { cat /tmp/instrument_bar_range_sl_floor_mig.out; die "AC1 #1336 migration apply expected exit 0, got non-zero"; }

# ── AC1: added column is nullable integer ──
COLUMN_SHAPE="$(scalar "SELECT data_type || ',' || is_nullable FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'instruments' AND column_name = 'median_1m_range_ticks';")"
[ "$COLUMN_SHAPE" = "integer,YES" ] \
    || die "AC1 median_1m_range_ticks expected 'integer,YES' (nullable integer), got '$COLUMN_SHAPE'"
ok "AC1 median_1m_range_ticks is a nullable integer column"

# ── AC3: measured bar ranges tighten the seven affected floors ──
TIGHTENED_FLOORS="$(scalar "SELECT string_agg(instrument_id || ':' || min_sl_ticks::text, ',' ORDER BY instrument_id) FROM instrument_sl_floor WHERE instrument_id IN ('PL.v.0', 'NQ.v.0', 'MNQ.v.0', 'MGC.v.0', 'GC.v.0', 'MYM.v.0', 'YM.v.0');")"
[ "$TIGHTENED_FLOORS" = "GC.v.0:14,MGC.v.0:18,MNQ.v.0:25,MYM.v.0:10,NQ.v.0:24,PL.v.0:20,YM.v.0:9" ] \
    || die "AC3 tightened floors expected 'GC.v.0:14,MGC.v.0:18,MNQ.v.0:25,MYM.v.0:10,NQ.v.0:24,PL.v.0:20,YM.v.0:9', got '$TIGHTENED_FLOORS'"
ok "AC3 measured floors tighten PL=20 NQ=24 MNQ=25 MGC=18 GC=14 MYM=10 YM=9"

# ── AC4: slippage/structural term remains dominant where expected ──
UNCHANGED_FLOORS="$(scalar "SELECT string_agg(instrument_id || ':' || min_sl_ticks::text, ',' ORDER BY instrument_id) FROM instrument_sl_floor WHERE instrument_id IN ('RTY.v.0', 'CL.v.0', 'SI.v.0', 'ES.v.0', 'ZN.v.0');")"
[ "$UNCHANGED_FLOORS" = "CL.v.0:12,ES.v.0:6,RTY.v.0:10,SI.v.0:10,ZN.v.0:4" ] \
    || die "AC4 unchanged floors expected 'CL.v.0:12,ES.v.0:6,RTY.v.0:10,SI.v.0:10,ZN.v.0:4', got '$UNCHANGED_FLOORS'"
ok "AC4 slippage/structural floors remain RTY=10 CL=12 SI=10 ES=6 ZN=4"

# ── AC5: COALESCE preserves the old floor for an unmeasured instrument ──
SIL_MEDIAN="$(scalar "SELECT COALESCE(median_1m_range_ticks::text, 'NULL') FROM instruments WHERE id = 'SIL.v.0';")"
[ "$SIL_MEDIAN" = "NULL" ] || die "AC5 SIL median expected NULL, got '$SIL_MEDIAN'"
SIL_FLOOR="$(scalar "SELECT COALESCE(min_sl_ticks::text, 'NULL') FROM instrument_sl_floor WHERE instrument_id = 'SIL.v.0';")"
[ "$SIL_FLOOR" = "10" ] || die "AC5 SIL floor expected 10, got '$SIL_FLOOR'"
SIL_FLOOR_PRESENT="$(scalar "SELECT (min_sl_ticks IS NOT NULL)::text FROM instrument_sl_floor WHERE instrument_id = 'SIL.v.0';")"
[ "$SIL_FLOOR_PRESENT" = "true" ] || die "AC5 SIL min_sl_ticks IS NOT NULL expected true, got '$SIL_FLOOR_PRESENT'"
ok "AC5 unmeasured SIL has median NULL and non-NULL unchanged floor 10 via COALESCE"

# ── AC6: fail-closed — NULL-pess instrument has NO floor row ──
NUL_ROWS="$(scalar "SELECT count(*) FROM instrument_sl_floor WHERE instrument_id = 'NUL.v.0';")"
[ "$NUL_ROWS" = "0" ] || die "AC6 NUL view rows expected 0 (fail-closed), got '$NUL_ROWS'"
ok "AC6 NULL-pess NUL is excluded from instrument_sl_floor (fail-closed)"

# ── AC7: base-symbol seed reaches exactly the measured instruments ──
MEASURED_COUNT="$(scalar "SELECT count(*) FILTER (WHERE median_1m_range_ticks IS NOT NULL) FROM instruments;")"
[ "$MEASURED_COUNT" = "12" ] || die "AC7 non-NULL median count expected 12 measured seed ids, got '$MEASURED_COUNT'"
UNMEASURED_IDS="$(scalar "SELECT string_agg(id || ':' || COALESCE(median_1m_range_ticks::text, 'NULL'), ',' ORDER BY id) FROM instruments WHERE id IN ('SIL.v.0', 'NUL.v.0');")"
[ "$UNMEASURED_IDS" = "NUL.v.0:NULL,SIL.v.0:NULL" ] \
    || die "AC7 unmeasured ids expected 'NUL.v.0:NULL,SIL.v.0:NULL', got '$UNMEASURED_IDS'"
ok "AC7 exactly 12 measured base symbols were seeded; SIL and NUL remain NULL"

# ── AC8: idempotent (ADD COLUMN IF NOT EXISTS, value update, CREATE OR REPLACE) ──
psql_db < "$MIG" >/tmp/instrument_bar_range_sl_floor_mig2.out 2>&1 || { cat /tmp/instrument_bar_range_sl_floor_mig2.out; die "AC8 re-apply expected exit 0, got non-zero"; }
PL_REAPPLY_FLOOR="$(scalar "SELECT min_sl_ticks FROM instrument_sl_floor WHERE instrument_id = 'PL.v.0';")"
[ "$PL_REAPPLY_FLOOR" = "20" ] || die "AC8 PL floor after re-apply expected 20, got '$PL_REAPPLY_FLOOR'"
ok "AC8 #1336 migration is idempotent; PL remains 20"

# ── AC9: exact consumer predicate rejects issue #1336 seat 755 incident config ──
PL_ENROLLMENT="$(scalar "SELECT (14 < min_sl_ticks)::text || ',' || (20 < min_sl_ticks)::text FROM instrument_sl_floor WHERE instrument_id = 'PL.v.0';")"
[ "$PL_ENROLLMENT" = "true,false" ] \
    || die "AC9 issue #1336 seat 755 predicate expected 'true,false' for PL sl=14,20 against min_sl_ticks, got '$PL_ENROLLMENT'"
ok "AC9 issue #1336 seat 755: (sl_ticks < min_sl_ticks) rejects PL sl=14 and permits sl=20"

echo "─────────────────────────────────────────"
echo "ALL PASS ($PASS checks)"
exit 0
