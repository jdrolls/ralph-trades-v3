#!/usr/bin/env bash
# scripts/__tests__/migrate_firm_hft_deploy_policy.test.sh
#
# Verifies the #761 Workstream C per-firm HFT deploy-policy migration on an EPHEMERAL
# postgres:16 Docker container — ZERO risk to the production `ralph` DB. Spins a throwaway
# container, builds a minimal-but-faithful schema (the tables/columns the replaced
# promotion_cap_block_reason references: live_strategies.sim_account_id, prop_farm_accounts,
# winners.trades_per_tradeable_day), applies ONLY this migration (its CREATE OR REPLACE
# defines promotion_cap_block_reason from scratch + creates firm_hft_policy), then exercises
# every HFT-gate path AND confirms the byte-preserved hard-exclude + diversity caps still fire.
# Auto-removes the container on exit.
#
# Requirements: a host with `docker` (the dora host qualifies). Run as:
#   bash scripts/__tests__/migrate_firm_hft_deploy_policy.test.sh
#
# Maps to issue #761 Workstream C acceptance criteria:
#   ISC-A1   migration applies clean (psql exit 0 + its STRUCTURAL DO verify)
#   ISC-1    HFT-class strategy on a firm with hft_allowed=FALSE => blocked (hft_prohibited_on_firm)
#   ISC-2    HFT-class strategy on a firm with hft_allowed=TRUE  => NOT HFT-blocked (default allow)
#   ISC-3    HFT-class strategy on a firm with NO policy row     => NOT HFT-blocked (missing = allow)
#   ISC-4    NON-HFT strategy on a banned firm                   => NOT HFT-blocked
#   ISC-5    HFT-by-FREQUENCY (type not in set, trades/day>=2.0) on banned firm => blocked
#   ISC-6    candidate whose sim_account maps to NO prop account => NOT HFT-blocked (firm unresolved)
#   ISC-7    byte-preserved: hard-exclude (instruments.active=false) + strategy_type cap still fire

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-06-22_firm_hft_deploy_policy.sql}"
CONTAINER="${CONTAINER:-ft761c_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-ft761ctest}"
DB=ft761c

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
scalar()  { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -tAq -c "$1"; }
ok()   { echo "  ✓ $*"; PASS=$((PASS+1)); }
die()  { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
[ -f "$MIG" ] || die "migration not found: $MIG"

echo "═══ #761 C firm-HFT-deploy-policy migration test (ephemeral $IMAGE) ═══"

# ── boot container ──
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

# ── DB-safety preflight (rule 2 of the FixIssue DB-Safety Preamble): confirm ephemeral ──
# inet_server_port() is NULL over the container's unix socket, so guard on the DB NAME.
WHERE_AM_I="$(scalar "SELECT current_database();")"
WHERE_PORT="$(scalar "SELECT COALESCE(inet_server_port()::text, 'unix-socket');")"
echo "  ℹ DDL target: db=$WHERE_AM_I port=$WHERE_PORT (ephemeral container — NOT prod)"
[ "$WHERE_AM_I" = "$DB" ] || die "refusing to run — current_database='$WHERE_AM_I' != ephemeral '$DB'"

# ── minimal faithful schema: only what the replaced fn references ──
psql_db >/dev/null <<'SQL' || die "schema"
CREATE TABLE instruments (
  id text PRIMARY KEY,
  symbol text,
  family varchar,
  active boolean NOT NULL DEFAULT true
);
CREATE TABLE winners (
  id uuid PRIMARY KEY,
  edge_status text,
  strategy_type_id text,
  instrument_id text,
  trades_per_tradeable_day double precision
);
CREATE TABLE sim_accounts ( id integer PRIMARY KEY );
CREATE TABLE prop_farm_accounts (
  id serial PRIMARY KEY,
  firm text NOT NULL,
  sim_account_id integer REFERENCES sim_accounts(id)
);
CREATE TABLE live_strategies (
  id serial PRIMARY KEY,
  winner_id uuid,
  sim_account_id integer,
  role text,
  is_enabled boolean DEFAULT true,
  execution_status text,
  updated_at timestamptz DEFAULT now()
);
SQL

# ── apply ONLY this migration (ISC-A1) ──
psql_db < "$MIG" >/dev/null 2>&1 || die "migration apply failed (ISC-A1)"
ok "ISC-A1 migration applies clean + structural verify passes"

# ── seed: sim_accounts, prop_farm_accounts, winners, candidate bench seats ──
psql_db >/dev/null <<'SQL' || die "seed"
INSERT INTO sim_accounts (id) VALUES (1),(2),(3),(4),(5);

-- firm mappings: sim 1->apex, 2->tradeify, 4->bulenox, 5->apex; sim 3 has NO prop account.
INSERT INTO prop_farm_accounts (firm, sim_account_id) VALUES
  ('apex', 1), ('tradeify', 2), ('bulenox', 4), ('apex', 5);

-- instrument (active) for all candidates
INSERT INTO instruments (id, symbol, active) VALUES ('ng', 'NG', true), ('cl','CL', true);

-- winners: a grid_scalp (HFT by type), a trend_mtf low-freq (NON-HFT), a trend_mtf high-freq (HFT by frequency)
INSERT INTO winners (id, edge_status, strategy_type_id, instrument_id, trades_per_tradeable_day) VALUES
  ('00000000-0000-0000-0000-000000000001', 'edge_validated', 'grid_scalp', 'ng', 35.0),
  ('00000000-0000-0000-0000-000000000002', 'edge_validated', 'trend_mtf',  'cl', 0.5),
  ('00000000-0000-0000-0000-000000000003', 'edge_validated', 'trend_mtf',  'cl', 3.0);

-- bench candidates (role='bench' so the gate evaluates them; not role='live')
-- 101: grid_scalp on sim1(apex)   102: grid_scalp on sim2(tradeify)   103: grid_scalp on sim3(no firm)
-- 104: trend_mtf-lowfreq on sim1  105: trend_mtf-highfreq on sim1     106: grid_scalp on sim4(bulenox)
INSERT INTO live_strategies (id, winner_id, sim_account_id, role, is_enabled, execution_status) VALUES
  (101, '00000000-0000-0000-0000-000000000001', 1, 'bench', true, 'execution_verified'),
  (102, '00000000-0000-0000-0000-000000000001', 2, 'bench', true, 'execution_verified'),
  (103, '00000000-0000-0000-0000-000000000001', 3, 'bench', true, 'execution_verified'),
  (104, '00000000-0000-0000-0000-000000000002', 1, 'bench', true, 'execution_verified'),
  (105, '00000000-0000-0000-0000-000000000003', 1, 'bench', true, 'execution_verified'),
  (106, '00000000-0000-0000-0000-000000000001', 4, 'bench', true, 'execution_verified');

-- Default allow-all check FIRST (ISC-2): with the seeded policy (all TRUE), grid_scalp on
-- apex must NOT be HFT-blocked yet.
SQL

# ISC-2 — default allow-all (apex seeded TRUE): grid_scalp on apex NOT hft-blocked
R="$(scalar "SELECT COALESCE(promotion_cap_block_reason(101), 'NULL');")"
case "$R" in hft_prohibited_on_firm*) die "ISC-2 default-allow violated: $R" ;; esac
ok "ISC-2 default allow-all — grid_scalp on seeded-allowed apex not HFT-blocked (reason=$R)"

# Now flag apex as HFT-banned (operator action).
psql_db >/dev/null -c "UPDATE firm_hft_policy SET hft_allowed=FALSE, note='test ban' WHERE firm='apex';" || die "ban update"

# ISC-1 — grid_scalp on apex(banned) => blocked
R="$(scalar "SELECT COALESCE(promotion_cap_block_reason(101), 'NULL');")"
case "$R" in hft_prohibited_on_firm*) ok "ISC-1 grid_scalp on banned apex blocked ($R)" ;; *) die "ISC-1 expected HFT block, got: $R" ;; esac

# ISC-2b — grid_scalp on tradeify(allowed) => NOT hft-blocked
R="$(scalar "SELECT COALESCE(promotion_cap_block_reason(102), 'NULL');")"
case "$R" in hft_prohibited_on_firm*) die "ISC-2b tradeify(allowed) wrongly blocked: $R" ;; *) ok "ISC-2b grid_scalp on allowed tradeify not HFT-blocked ($R)" ;; esac

# ISC-3 — grid_scalp on sim3 (NO prop account => firm unresolved) => NOT hft-blocked
R="$(scalar "SELECT COALESCE(promotion_cap_block_reason(103), 'NULL');")"
case "$R" in hft_prohibited_on_firm*) die "ISC-3 unresolved-firm wrongly blocked: $R" ;; *) ok "ISC-3 unresolved firm (no prop account) not HFT-blocked ($R)" ;; esac

# ISC-3b — firm with NO policy row at all => allowed. Delete bulenox row, test 106.
psql_db >/dev/null -c "DELETE FROM firm_hft_policy WHERE firm='bulenox';" || die "del bulenox"
R="$(scalar "SELECT COALESCE(promotion_cap_block_reason(106), 'NULL');")"
case "$R" in hft_prohibited_on_firm*) die "ISC-3b missing-policy-row wrongly blocked: $R" ;; *) ok "ISC-3b firm with no policy row not HFT-blocked ($R)" ;; esac

# ISC-4 — NON-HFT trend_mtf (0.5 trades/day) on apex(banned) => NOT hft-blocked
R="$(scalar "SELECT COALESCE(promotion_cap_block_reason(104), 'NULL');")"
case "$R" in hft_prohibited_on_firm*) die "ISC-4 non-HFT wrongly blocked: $R" ;; *) ok "ISC-4 non-HFT trend_mtf on banned apex not HFT-blocked ($R)" ;; esac

# ISC-5 — HFT-by-FREQUENCY trend_mtf (3.0 trades/day) on apex(banned) => blocked
R="$(scalar "SELECT COALESCE(promotion_cap_block_reason(105), 'NULL');")"
case "$R" in hft_prohibited_on_firm*) ok "ISC-5 HFT-by-frequency (3.0/day) on banned apex blocked ($R)" ;; *) die "ISC-5 expected HFT-by-frequency block, got: $R" ;; esac

# ISC-7a — byte-preserved hard-exclude still fires (instruments.active=false). Mark NG inactive,
#          and clear the apex ban so HFT does not pre-empt the hard-exclude check (hard-exclude is
#          BEFORE the HFT block in the function, so it wins anyway; this asserts it still wins).
psql_db >/dev/null -c "UPDATE instruments SET active=false WHERE id='ng'; UPDATE firm_hft_policy SET hft_allowed=TRUE WHERE firm='apex';" || die "inactivate ng"
R="$(scalar "SELECT COALESCE(promotion_cap_block_reason(101), 'NULL');")"
case "$R" in hard_excluded*) ok "ISC-7a hard-exclude (instruments.active=false) still fires ($R)" ;; *) die "ISC-7a expected hard_excluded, got: $R" ;; esac

# ISC-7b — byte-preserved strategy_type cap still fires. Build a saturated live cohort of trend_mtf
#          then a bench trend_mtf candidate must hit strategy_type_cap (not HFT, not hard-exclude).
psql_db >/dev/null <<'SQL' || die "cap seed"
UPDATE instruments SET active=true WHERE id='ng';
-- 3 live trend_mtf seats => with N=3, cap_type = max(1, ceil(0.25*4)) = 1; a 4th trend_mtf bench
-- candidate (n_type=3) => (3+1) > 1 => strategy_type_cap blocks.
INSERT INTO live_strategies (id, winner_id, sim_account_id, role, is_enabled, execution_status) VALUES
  (201, '00000000-0000-0000-0000-000000000002', 2, 'live', true, 'execution_verified'),
  (202, '00000000-0000-0000-0000-000000000002', 2, 'live', true, 'execution_verified'),
  (203, '00000000-0000-0000-0000-000000000002', 2, 'live', true, 'execution_verified'),
  (204, '00000000-0000-0000-0000-000000000002', 2, 'bench', true, 'execution_verified');
SQL
R="$(scalar "SELECT COALESCE(promotion_cap_block_reason(204), 'NULL');")"
case "$R" in strategy_type_cap*) ok "ISC-7b strategy_type diversity cap still fires ($R)" ;; *) die "ISC-7b expected strategy_type_cap, got: $R" ;; esac

# ISC-7c — already-live row is exempt (re-enable, not a new concentration)
R="$(scalar "SELECT COALESCE(promotion_cap_block_reason(201), 'NULL');")"
case "$R" in NULL) ok "ISC-7c already-live row exempt from all gates ($R)" ;; *) die "ISC-7c expected NULL for live row, got: $R" ;; esac

echo "═══ ALL $PASS CHECKS PASSED ═══"
