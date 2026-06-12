#!/usr/bin/env bash
# scripts/__tests__/migrate_align_seat_limits.test.sh
#
# Verifies the seat-limit alignment migration
# (scripts/migrate_2026-06-12_align_seat_limits.sql) on an EPHEMERAL postgres:16
# Docker container — ZERO risk to the production `ralph` DB. Spins a throwaway
# container, loads a minimal live_strategies + sim_accounts + prop_farm_accounts +
# live_positions schema, seeds one row per classification branch, applies the
# migration, then asserts (issues #565 / #470):
#   AC1  migration runs clean (psql exit 0 + its own DO self-verify block)
#   AC2  every classification branch lands the expected (daily_loss_limit, max_drawdown)
#   AC3  idempotency — re-running the migration leaves identical state
#   AC4  enabled-count invariance — COUNT(*) FILTER (WHERE is_enabled) unchanged
#   AC5  column defaults dropped — an INSERT omitting the limit columns lands NULL/NULL
#   AC6  open-position abort — an OPEN live_positions row on a to-be-updated seat
#        makes the migration EXCEPTION + roll back fully (pre-migration limits intact)
# Auto-removes the container on exit.
#
# Requirements: a host with `docker` (the dora host qualifies). Run as:
#   bash scripts/__tests__/migrate_align_seat_limits.test.sh
# or against a different image/migration path via the MIG / IMAGE env vars.

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-06-12_align_seat_limits.sql}"
CONTAINER="${CONTAINER:-align_seat_limits_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-aslmtest}"
DB=aslm

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
ok()   { echo "  ✓ $*"; PASS=$((PASS+1)); }
die()  { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
[ -f "$MIG" ] || die "migration not found: $MIG"

echo "═══ align_seat_limits migration test (ephemeral $IMAGE) ═══"

# ── boot container ──
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

# ── minimal faithful schema (real column names + types from
#     scripts/__tests__/fixtures/dora_schema_snapshot.txt). live_strategies carries
#     the production DB defaults 500/2000 so AC5 can prove they get dropped. ──
seed_schema() {
  psql_db >/dev/null <<'SQL' || die "schema/seed"
CREATE TABLE sim_accounts (
  id serial PRIMARY KEY,
  name varchar
);
CREATE TABLE prop_farm_accounts (
  id serial PRIMARY KEY,
  sim_account_id integer,
  firm varchar,
  account_size integer,
  status varchar,
  apex_trail_type varchar
);
CREATE TABLE live_strategies (
  id serial PRIMARY KEY,
  winner_id uuid,
  sim_account_id integer,
  role varchar,
  is_enabled boolean NOT NULL DEFAULT true,
  daily_loss_limit numeric DEFAULT 500,
  max_drawdown numeric DEFAULT 2000
);
CREATE TABLE live_positions (
  id serial PRIMARY KEY,
  live_strategy_id integer,
  closed_at timestamp without time zone
);

-- One sim_account per seat; prop_farm_accounts join by sim_account_id.
-- live_strategies.id is asserted explicitly below so the per-branch expectations
-- are stable regardless of insert order.

-- sim_accounts 1..13
INSERT INTO sim_accounts(id, name) VALUES
  (1,'bench-enabled'),(2,'bench-disabled'),(3,'apex-eod'),(4,'apex-intraday'),
  (5,'apex-nulltrail'),(6,'goat-eval'),(7,'bulenox-funded'),(8,'bulenox-eval'),
  (9,'live-no-pfa'),(10,'test-role'),(11,'unknown-firm'),
  (12,'funded-with-newer-eval'),(13,'apex-100k-eod');

INSERT INTO prop_farm_accounts(sim_account_id, firm, account_size, status, apex_trail_type) VALUES
  (3,  'apex',    50000, 'eval',      'eod'),
  (4,  'apex',    50000, 'eval',      'intraday'),
  (5,  'apex',    50000, 'eval',      NULL),
  (6,  'goat',    50000, 'eval',      NULL),
  (7,  'bulenox', 50000, 'pa_active', NULL),
  (8,  'bulenox', 50000, 'eval',      NULL),
  (10, 'apex',    50000, 'eval',      'eod'),   -- attached to a TEST-role seat (must stay untouched)
  (11, 'topstep', 50000, 'eval',      NULL),
  -- Forge CRITICAL-1 regression: funded PFA first, then a NEWER (higher id)
  -- eval PFA on the SAME sim. Funded must still win classification, so the
  -- seat's max_drawdown is preserved.
  (12, 'bulenox', 50000, 'payout_received', NULL),
  (12, 'bulenox', 50000, 'eval',     NULL),
  -- Forge H6 regression: Apex non-50K EOD — trailing maps (3000) but the EOD
  -- DLL is unmapped at 100K and must degrade to NULL like apex.py (NOT 1000).
  (13, 'apex',   100000, 'eval',     'eod');
-- sim 9 intentionally has NO prop_farm_accounts row.

-- live_strategies, explicit ids so assertions are positional-stable.
INSERT INTO live_strategies(id, sim_account_id, role, is_enabled, daily_loss_limit, max_drawdown) VALUES
  (1, 1,  'bench', true,  500, 2000),   -- enabled bench   -> NULL/NULL
  (2, 2,  'bench', false, 700, 2500),   -- disabled bench  -> NULL/NULL
  (3, 3,  'live',  true,  500, 2000),   -- apex eod        -> 1000/2000
  (4, 4,  'live',  true,  500, 2000),   -- apex intraday   -> NULL/2000
  (5, 5,  'live',  true,  500, 2000),   -- apex null-trail -> 500(unchanged)/2000 + notice
  (6, 6,  'live',  true,  500, 2000),   -- goat eval       -> 1250/2000
  (7, 7,  'live',  true,  500, 2000),   -- bulenox funded  -> NULL/2000 (maxDD UNCHANGED)
  (8, 8,  'live',  true,  500, 2000),   -- bulenox eval    -> NULL/2500
  (9, 9,  'live',  true,  500, 2000),   -- live no-pfa     -> NULL/NULL
  (10,10, 'test',  true,  500, 3000),   -- test role       -> untouched 500/3000
  (11,11, 'live',  true,  500, 2000),   -- unknown firm    -> untouched 500/2000 + notice
  (12,12, 'live',  true,  500, 1800),   -- funded + NEWER eval -> NULL/1800 (maxDD PRESERVED despite newer eval row)
  (13,13, 'live',  true,  500, 2000);   -- apex 100K eod   -> NULL/3000 (EOD DLL unmapped at 100K)
SELECT setval(pg_get_serial_sequence('live_strategies','id'), 100, false);
SELECT setval(pg_get_serial_sequence('sim_accounts','id'), 100, false);
SQL
}
seed_schema
ok "minimal schema + per-branch seed loaded (13 live_strategies, 11 prop_farm_accounts)"

# ── AC1: migration runs clean (its own DO-block self-verify must pass) ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 \
  || die "AC1 — migration did not run clean"
ok "AC1 — migration ran clean on the fixture (self-verify passed)"

# ── AC2: every branch lands the expected (daily_loss_limit, max_drawdown) ──
psql_db >/dev/null <<'SQL' || die "AC2 — per-branch limits"
DO $$
DECLARE
  bad TEXT := '';
  -- (id, expected_dll, expected_maxdd) — NULL encoded as the SQL NULL via IS DISTINCT FROM.
BEGIN
  -- helper assertion via a VALUES table of expectations.
  CREATE TEMP TABLE _expect(id int, dll numeric, maxdd numeric, dll_is_null boolean, maxdd_is_null boolean) ON COMMIT DROP;
  INSERT INTO _expect VALUES
    (1,  NULL, NULL, true,  true),   -- enabled bench
    (2,  NULL, NULL, true,  true),   -- disabled bench
    (3,  1000, 2000, false, false),  -- apex eod
    (4,  NULL, 2000, true,  false),  -- apex intraday
    (5,  500,  2000, false, false),  -- apex null-trail: dll UNCHANGED, maxdd mapped
    (6,  1250, 2000, false, false),  -- goat eval
    (7,  NULL, 2000, true,  false),  -- bulenox funded: dll NULL, maxdd UNCHANGED at 2000
    (8,  NULL, 2500, true,  false),  -- bulenox eval
    (9,  NULL, NULL, true,  true),   -- live no-pfa
    (10, 500,  3000, false, false),  -- test role untouched
    (11, 500,  2000, false, false),  -- unknown firm untouched
    (12, NULL, 1800, true,  false),  -- funded + newer eval: dll NULL, maxdd PRESERVED at 1800
    (13, NULL, 3000, true,  false);  -- apex 100K eod: dll NULL (unmapped size), maxdd 3000

  SELECT string_agg(
           format('id=%s expected(dll=%s,maxdd=%s) got(dll=%s,maxdd=%s)',
                  e.id,
                  CASE WHEN e.dll_is_null THEN 'NULL' ELSE e.dll::text END,
                  CASE WHEN e.maxdd_is_null THEN 'NULL' ELSE e.maxdd::text END,
                  COALESCE(ls.daily_loss_limit::text,'NULL'),
                  COALESCE(ls.max_drawdown::text,'NULL')),
           '; ')
    INTO bad
    FROM _expect e
    JOIN live_strategies ls ON ls.id = e.id
   WHERE (e.dll_is_null   AND ls.daily_loss_limit IS NOT NULL)
      OR (NOT e.dll_is_null AND ls.daily_loss_limit IS DISTINCT FROM e.dll)
      OR (e.maxdd_is_null AND ls.max_drawdown IS NOT NULL)
      OR (NOT e.maxdd_is_null AND ls.max_drawdown IS DISTINCT FROM e.maxdd);

  IF bad IS NOT NULL AND bad <> '' THEN
    RAISE EXCEPTION 'AC2 mismatch — %', bad;
  END IF;
END $$;
SQL
ok "AC2 — all 13 classification branches landed the expected limits"

# ── AC4: enabled-count invariance (10 enabled before, 10 after) ──
psql_db >/dev/null <<'SQL' || die "AC4 — enabled-count invariance"
DO $$
DECLARE n int;
BEGIN
  SELECT COUNT(*) FILTER (WHERE is_enabled) INTO n FROM live_strategies;
  IF n <> 12 THEN
    RAISE EXCEPTION 'AC4 — expected 12 enabled rows, found %', n;
  END IF;
END $$;
SQL
ok "AC4 — enabled-count unchanged (12 enabled, only row 2 disabled)"

# ── AC5: column defaults dropped — an INSERT omitting the limit columns lands NULL ──
psql_db >/dev/null <<'SQL' || die "AC5 — defaults dropped"
INSERT INTO live_strategies(sim_account_id, role) VALUES (999, 'bench');
DO $$
DECLARE dll numeric; maxdd numeric;
BEGIN
  SELECT daily_loss_limit, max_drawdown INTO dll, maxdd
    FROM live_strategies WHERE sim_account_id = 999;
  IF dll IS NOT NULL OR maxdd IS NOT NULL THEN
    RAISE EXCEPTION 'AC5 — omitted-column insert should land NULL/NULL, got dll=%, maxdd=%', dll, maxdd;
  END IF;
END $$;
-- clean up the probe row so AC3 idempotency compares apples to apples.
DELETE FROM live_strategies WHERE sim_account_id = 999;
SQL
ok "AC5 — daily_loss_limit/max_drawdown defaults dropped (omitted insert lands NULL/NULL)"

# ── AC3: idempotency — re-run the migration, state must be byte-identical ──
SNAP_BEFORE="$(psql_db -tA -c "SELECT id, COALESCE(daily_loss_limit::text,'NULL'), COALESCE(max_drawdown::text,'NULL'), is_enabled FROM live_strategies ORDER BY id" )" || die "AC3 — snapshot before re-run"
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 \
  || die "AC3 — second run of migration failed (not idempotent)"
SNAP_AFTER="$(psql_db -tA -c "SELECT id, COALESCE(daily_loss_limit::text,'NULL'), COALESCE(max_drawdown::text,'NULL'), is_enabled FROM live_strategies ORDER BY id" )" || die "AC3 — snapshot after re-run"
[ "$SNAP_BEFORE" = "$SNAP_AFTER" ] || die "AC3 — state changed on re-run (not idempotent)"
ok "AC3 — migration re-runs clean with identical state (idempotent)"

# ── AC6: open-position abort — re-seed fresh, open a position on a to-be-updated
#         seat (apex eod, id=3), expect the migration to EXCEPTION and roll back. ──
psql_db >/dev/null <<'SQL' || die "AC6 — reset for open-position test"
DROP TABLE live_positions, live_strategies, prop_farm_accounts, sim_accounts;
SQL
seed_schema
psql_db >/dev/null <<'SQL' || die "AC6 — seed open position"
INSERT INTO live_positions(live_strategy_id, closed_at) VALUES (3, NULL);
SQL
# migration must FAIL (non-zero exit) because seat 3 has an open position and would be updated.
if docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1; then
  die "AC6 — migration should have aborted on the open live_positions row but exited 0"
fi
# and it must have rolled back fully — seat 3 still holds its pre-migration 500/2000,
# and the column defaults are NOT dropped.
psql_db >/dev/null <<'SQL' || die "AC6 — rollback verification"
DO $$
DECLARE dll numeric; maxdd numeric; default_count int;
BEGIN
  SELECT daily_loss_limit, max_drawdown INTO dll, maxdd FROM live_strategies WHERE id = 3;
  IF dll IS DISTINCT FROM 500 OR maxdd IS DISTINCT FROM 2000 THEN
    RAISE EXCEPTION 'AC6 — expected full rollback (seat 3 = 500/2000), got dll=%, maxdd=%', dll, maxdd;
  END IF;
  SELECT COUNT(*) INTO default_count
    FROM information_schema.columns
   WHERE table_schema='public' AND table_name='live_strategies'
     AND column_name IN ('daily_loss_limit','max_drawdown')
     AND column_default IS NOT NULL;
  IF default_count <> 2 THEN
    RAISE EXCEPTION 'AC6 — expected both column defaults still present after rollback, found % present', default_count;
  END IF;
END $$;
SQL
ok "AC6 — open live_positions row aborts the migration with full rollback (gotcha #83)"

echo "═══ align_seat_limits migration: $PASS checks passed ═══"
