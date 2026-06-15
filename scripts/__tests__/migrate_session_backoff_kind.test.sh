#!/usr/bin/env bash
# scripts/__tests__/migrate_session_backoff_kind.test.sh
#
# Verifies migrate_2026-06-15_winners_session_backoff_kind.sql (#612) AND the cohort-cooldown
# SQL math (session_grid_score._load_winners) on an EPHEMERAL postgres:16 Docker container — ZERO
# risk to the production `ralph` DB. The Python unit tests (test_session_grid_score.py) prove the
# cooldown clause is BUILT into the query with a sqlalchemy stub (SQL-as-string); this harness
# proves that exact clause + the new CHECK constraint actually PARSE and behave correctly on real
# PG16 — the make_interval/power/`AT TIME ZONE` math and the closed-enum rejection a string probe
# cannot catch (graduated FixIssue gotcha: a new enum value needs a real pg_constraint apply, and
# new SQL constructs need a real-PG run, not just an information_schema column probe).
#
# AC1  migration runs clean (psql exit 0 + its own DO self-verify block)
# AC2  the 3 new columns exist + the verdict_kind CHECK constraint is installed
# AC3  the CHECK ACCEPTS discovered|baseline|sentinel|NULL and REJECTS a bogus value
# AC4  the migration is idempotent (safe to re-run)
# AC5  the cohort-cooldown WHERE clause runs on real PG16 and selects exactly the eligible winners
#      across the exponential-backoff scenarios (never-deferred, in-cooldown, cooled-down,
#      perma-deferrer saturated at cap, already-scored)
# Auto-removes the container on exit.
#
# Requirements: a host with `docker`. Run as:
#   bash scripts/__tests__/migrate_session_backoff_kind.test.sh

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-06-15_winners_session_backoff_kind.sql}"
CONTAINER="${CONTAINER:-session_backoff_kind_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-sbktest}"
DB=sbk

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
ok()   { echo "  ✓ $*"; PASS=$((PASS+1)); }
die()  { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
[ -f "$MIG" ] || die "migration not found: $MIG"

echo "═══ #612 session backoff/kind migration + cooldown test (ephemeral $IMAGE) ═══"

# ── boot container ──
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

# ── minimal faithful `winners` schema: the columns the migration alters + the cohort query reads.
#    The 3 new columns are added by the migration, not here. ──
psql_db >/dev/null <<'SQL' || die "schema/seed"
CREATE TABLE winners (
  id                   text PRIMARY KEY,
  strategy_type_id     text,
  instrument_id        text,
  parameters           jsonb,
  discovery_data_end   timestamp without time zone,
  status               text DEFAULT 'active',
  edge_validated_at    timestamp without time zone,
  validated_at         timestamp without time zone,
  session_scored_at    timestamp without time zone,
  session_grid_version integer,
  best_session         varchar,
  sessions_tried       integer
);
SQL
ok "minimal winners schema loaded"

# ── AC1: migration runs clean (its own DO-block self-verify must pass) ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 \
  || die "AC1 — migration did not run clean"
ok "AC1 — migration ran clean (self-verify passed)"

# ── AC2: the 3 new columns exist + the CHECK constraint installed ──
COLS=$(psql_db -tA -c "SELECT string_agg(column_name, ',' ORDER BY column_name)
  FROM information_schema.columns WHERE table_name='winners'
  AND column_name IN ('session_defer_count','session_last_attempt_at','session_verdict_kind')")
[ "$COLS" = "session_defer_count,session_last_attempt_at,session_verdict_kind" ] \
  || die "AC2 — expected 3 new columns, got: $COLS"
CHK=$(psql_db -tA -c "SELECT 1 FROM pg_constraint
  WHERE conname='winners_session_verdict_kind_chk' AND conrelid='winners'::regclass")
[ "$CHK" = "1" ] || die "AC2 — verdict_kind CHECK constraint not installed"
ok "AC2 — 3 columns present + verdict_kind CHECK installed"

# ── AC3: CHECK accepts the closed set + NULL, REJECTS a bogus value ──
for v in discovered baseline sentinel; do
  psql_db -c "INSERT INTO winners(id, session_verdict_kind) VALUES ('ok-$v','$v')" >/dev/null 2>&1 \
    || die "AC3 — CHECK wrongly rejected valid kind '$v'"
done
psql_db -c "INSERT INTO winners(id, session_verdict_kind) VALUES ('ok-null', NULL)" >/dev/null 2>&1 \
  || die "AC3 — CHECK wrongly rejected NULL"
if psql_db -c "INSERT INTO winners(id, session_verdict_kind) VALUES ('bad','globex')" >/dev/null 2>&1; then
  die "AC3 — CHECK FAILED to reject bogus value 'globex' (the exact closed-set failure mode)"
fi
ok "AC3 — CHECK accepts discovered|baseline|sentinel|NULL, rejects bogus 'globex'"

# ── AC4: idempotent re-run ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 \
  || die "AC4 — migration not idempotent (re-run failed)"
ok "AC4 — migration idempotent (clean re-run)"

# ── AC5: the cohort-cooldown WHERE clause runs on real PG16 with correct exponential-backoff
#    semantics. base=1 day, cap=64 days, gv=2. now() reference is the container clock.
#    Seed scenarios spanning every branch, then run the EXACT clause from _load_winners. ──
# Seed with discovery_data_end + parameters non-null so the base gates pass — AC5 isolates the
# scored + cooldown clauses. now() reference is the container clock.
psql_db >/dev/null <<'SQL' || die "AC5 seed"
TRUNCATE winners;
INSERT INTO winners(id, status, discovery_data_end, parameters,
                    session_defer_count, session_last_attempt_at,
                    session_scored_at, session_grid_version) VALUES
  -- never deferred -> eligible
  ('w1-fresh',      'active', now(), '{}'::jsonb, NULL, NULL,                        NULL, NULL),
  -- defer_count=1 -> cooldown 1 day; last attempt 12h ago -> still cooling -> NOT eligible
  ('w2-cooling',    'active', now(), '{}'::jsonb, 1,    now() - interval '12 hours', NULL, NULL),
  -- defer_count=1; last attempt 2 days ago > 1 day -> cooled down -> eligible
  ('w3-cooled',     'active', now(), '{}'::jsonb, 1,    now() - interval '2 days',   NULL, NULL),
  -- defer_count=3 -> cooldown 2^2=4 days; last attempt 3 days ago -> NOT eligible
  ('w4-cooling4d',  'active', now(), '{}'::jsonb, 3,    now() - interval '3 days',   NULL, NULL),
  -- defer_count=10 -> cooldown min(64, 2^9)=64 days; 100 days ago -> eligible
  ('w5-saturated',  'active', now(), '{}'::jsonb, 10,   now() - interval '100 days', NULL, NULL),
  -- defer_count=10; 1 day ago -> still inside the 64-day cap -> NOT eligible (perma backed off)
  ('w6-perma',      'active', now(), '{}'::jsonb, 10,   now() - interval '1 day',    NULL, NULL),
  -- already scored at the current vintage -> NOT eligible regardless of backoff
  ('w7-scored',     'active', now(), '{}'::jsonb, 0,    NULL,                        now(), 2),
  -- count=0 WITH a stale last_attempt_at -> first OR clause (count=0) wins -> eligible
  ('w8-zerostale',  'active', now(), '{}'::jsonb, 0,    now() - interval '1 day',    NULL, NULL),
  -- count=40 -> exponent LEAST(30,39)=30 -> power(2,30)≈1.07e9 *1, capped to 64; proves the clamp
  -- prevents overflow on ::int cast AND the row (1 day ago < 64) is NOT eligible
  ('w9-bigcount',   'active', now(), '{}'::jsonb, 40,   now() - interval '1 day',    NULL, NULL);
SQL

# The EXACT full WHERE from session_grid_score._load_winners (gv=2, base=1, cap=64).
ELIGIBLE=$(psql_db -tA <<'SQL'
SELECT string_agg(id, ',' ORDER BY id) FROM winners
WHERE discovery_data_end IS NOT NULL AND parameters IS NOT NULL AND status != 'archived'
  AND (session_scored_at IS NULL OR session_grid_version IS DISTINCT FROM 2)
  AND (COALESCE(session_defer_count, 0) = 0
   OR session_last_attempt_at IS NULL
   OR session_last_attempt_at < (now() AT TIME ZONE 'UTC')
        - make_interval(days => LEAST(
            CAST(64 AS numeric),
            CAST(1 AS numeric) * power(2::numeric, LEAST(30, COALESCE(session_defer_count, 0) - 1))
          )::int));
SQL
)
EXPECT="w1-fresh,w3-cooled,w5-saturated,w8-zerostale"
[ "$ELIGIBLE" = "$EXPECT" ] || die "AC5 — cooldown eligibility wrong. got [$ELIGIBLE] expected [$EXPECT]"
ok "AC5 — cohort cooldown SQL correct on PG16 (eligible: $ELIGIBLE)"

echo "── PASS=$PASS / 6 checks ──"
[ "$PASS" -eq 6 ] || die "not all checks passed (schema load + AC1-5)"
echo "✓ ALL #612 migration + cooldown ACs passed"
