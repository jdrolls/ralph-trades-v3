#!/usr/bin/env bash
# scripts/__tests__/migrate_promotion_diversity_caps.test.sh
#
# Verifies the #724 promotion-time diversity-cap migration on an EPHEMERAL postgres:16
# Docker container — ZERO risk to the production `ralph` DB. Spins a throwaway container,
# builds a minimal-but-faithful schema (the columns promotion_cap_block_reason +
# promote_live_strategy reference), applies ONLY the #724 migration (its CREATE OR REPLACE
# defines BOTH functions from scratch — no dependency on the #485 guard trigger), seeds a
# concentrated 6-seat live cohort mirroring dora prod, then exercises every cap path.
# Auto-removes the container on exit.
#
# Requirements: a host with `docker` (the dora host qualifies). Run as:
#   bash scripts/__tests__/migrate_promotion_diversity_caps.test.sh
#
# Maps to issue #724 acceptance criteria + ISA:
#   AC5/ISC-1   promotion goes through the guarded fn; a capped/excluded row is skipped, not forced
#   ISC-2/3     strategy-type 25% + single-instrument 20% of the RESULTING live cohort
#   ISC-4       hard-exclude on instruments.active=false (#698 is_payout_safe_excluded)
#   ISC-5       caps gate NEW promotions only — an already-live (re-enable) row is exempt;
#               existing over-concentration is grandfathered (never disabled here)
#   ISC-A1      migration applies clean (psql exit 0 + its STRUCTURAL DO verify); single overload

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-06-20_promotion_diversity_caps.sql}"
CONTAINER="${CONTAINER:-ft724_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-ft724test}"
DB=ft724

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
scalar()  { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -tAq -c "$1"; }
ok()   { echo "  ✓ $*"; PASS=$((PASS+1)); }
die()  { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
[ -f "$MIG" ] || die "migration not found: $MIG"

echo "═══ #724 promotion-diversity-caps migration test (ephemeral $IMAGE) ═══"

# ── boot container ──
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

# ── minimal faithful schema: only what the #724 fns reference ──
psql_db >/dev/null <<'SQL' || die "schema/seed"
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
  instrument_id text
);
CREATE TABLE live_strategies (
  id serial PRIMARY KEY,
  winner_id uuid,
  role varchar,
  is_enabled boolean NOT NULL DEFAULT false,
  execution_status text,
  updated_at timestamp without time zone DEFAULT now()
);

INSERT INTO instruments(id,symbol,family,active) VALUES
 ('MNQ.v.0','MNQ','indices',true),
 ('CL.v.0','CL','energy',true),
 ('ES.v.0','ES','indices',true),
 ('MGC.v.0','MGC','metals',true),
 ('YM.v.0','YM','indices',true),
 ('NQ.v.0','NQ','indices',true),
 ('ZL','ZL','agriculture',false);   -- globally inactive ⇒ payout-unsafe hard-exclude

-- Live cohort = 6 enabled live seats, mirroring dora: donchian 3 (50%), MNQ 3 (50%).
--   seat 1 donchian/MNQ   seat 2 donchian/MNQ   seat 3 donchian/CL
--   seat 4 orb/ES         seat 5 stoch_pop/MGC  seat 6 trend_mtf/MNQ
INSERT INTO winners(id,edge_status,strategy_type_id,instrument_id) VALUES
 ('a0000000-0000-0000-0000-000000000001','edge_validated','donchian','MNQ.v.0'),
 ('a0000000-0000-0000-0000-000000000002','edge_validated','donchian','MNQ.v.0'),
 ('a0000000-0000-0000-0000-000000000003','edge_validated','donchian','CL.v.0'),
 ('a0000000-0000-0000-0000-000000000004','edge_validated','orb','ES.v.0'),
 ('a0000000-0000-0000-0000-000000000005','edge_validated','stoch_pop','MGC.v.0'),
 ('a0000000-0000-0000-0000-000000000006','edge_validated','trend_mtf','MNQ.v.0');
INSERT INTO live_strategies(id,winner_id,role,is_enabled,execution_status) VALUES
 (1,'a0000000-0000-0000-0000-000000000001','live',true,'execution_verified'),
 (2,'a0000000-0000-0000-0000-000000000002','live',true,'execution_verified'),
 (3,'a0000000-0000-0000-0000-000000000003','live',true,'execution_verified'),
 (4,'a0000000-0000-0000-0000-000000000004','live',true,'execution_verified'),
 (5,'a0000000-0000-0000-0000-000000000005','live',true,'execution_verified'),
 (6,'a0000000-0000-0000-0000-000000000006','live',true,'execution_verified');

-- Bench candidates (execution_verified + edge_validated ⇒ promotable):
--   id 10 donchian/NQ      → strategy_type cap (donchian 3→4, new instrument so instr passes)
--   id 11 newtype/MNQ      → instrument cap (MNQ 3→4, new strategy_type so type passes)
--   id 12 newtype2/YM      → passes (both new) → promotes
--   id 13 newtype3/ZL      → hard-exclude (instruments.active=false)
--   id 14 donchian/MNQ but role='live', is_enabled=false → re-enable, EXEMPT from caps
INSERT INTO winners(id,edge_status,strategy_type_id,instrument_id) VALUES
 ('b0000000-0000-0000-0000-000000000010','edge_validated','donchian','NQ.v.0'),
 ('b0000000-0000-0000-0000-000000000011','edge_validated','newtype','MNQ.v.0'),
 ('b0000000-0000-0000-0000-000000000012','edge_validated','newtype2','YM.v.0'),
 ('b0000000-0000-0000-0000-000000000013','edge_validated','newtype3','ZL'),
 ('b0000000-0000-0000-0000-000000000014','edge_validated','donchian','MNQ.v.0');
INSERT INTO live_strategies(id,winner_id,role,is_enabled,execution_status) VALUES
 (10,'b0000000-0000-0000-0000-000000000010','bench',true,'execution_verified'),
 (11,'b0000000-0000-0000-0000-000000000011','bench',true,'execution_verified'),
 (12,'b0000000-0000-0000-0000-000000000012','bench',true,'execution_verified'),
 (13,'b0000000-0000-0000-0000-000000000013','bench',true,'execution_verified'),
 (14,'b0000000-0000-0000-0000-000000000014','live',false,'execution_verified');
SELECT setval(pg_get_serial_sequence('live_strategies','id'), 100);
SQL
ok "minimal schema + concentrated 6-seat live cohort + 5 candidates seeded"

# ── ISC-A1: migration applies clean (psql exit 0 + its own STRUCTURAL DO verify) ──
# Pipe via stdin — psql_db runs INSIDE the container, which cannot see the host file path.
psql_db < "$MIG" >/dev/null || die "ISC-A1 — migration failed to apply (DO verify raised or SQL error)"
ok "ISC-A1 — migration applied clean (structural self-verify passed)"

# ── ISC-A1: exactly one promote_live_strategy overload (no capless 4-arg path) ──
N_OVERLOAD=$(scalar "SELECT count(*) FROM pg_proc WHERE proname='promote_live_strategy'")
[ "$N_OVERLOAD" = "1" ] || die "ISC-A1 — expected 1 promote_live_strategy overload, found $N_OVERLOAD"
ok "ISC-A1 — single promote_live_strategy overload preserved"

# ── ISC-4: hard-exclude (instruments.active=false) ──
R=$(scalar "SELECT promotion_cap_block_reason(13)")
case "$R" in hard_excluded:*) ok "ISC-4 — hard-exclude fires for inactive instrument: $R" ;; *) die "ISC-4 — expected hard_excluded, got: '$R'" ;; esac

# ── ISC-2: strategy_type cap (donchian 3→4 of 7 > cap 2) ──
R=$(scalar "SELECT promotion_cap_block_reason(10)")
case "$R" in strategy_type_cap:*) ok "ISC-2 — strategy_type cap blocks 4th donchian: $R" ;; *) die "ISC-2 — expected strategy_type_cap, got: '$R'" ;; esac

# ── ISC-3: instrument cap (MNQ 3→4 of 7 > cap 2), strategy_type passes (new type) ──
R=$(scalar "SELECT promotion_cap_block_reason(11)")
case "$R" in instrument_cap:*) ok "ISC-3 — instrument cap blocks 4th MNQ: $R" ;; *) die "ISC-3 — expected instrument_cap, got: '$R'" ;; esac

# ── ISC-2/3 (pass): a fresh strategy_type + instrument is allowed (NULL reason) ──
R=$(scalar "SELECT COALESCE(promotion_cap_block_reason(12),'<null>')")
[ "$R" = "<null>" ] || die "ISC-pass — expected NULL (allowed), got: '$R'"
ok "ISC-pass — fresh type+instrument passes all caps (NULL)"

# ── ISC-5: re-enable exemption (already role='live') ──
R=$(scalar "SELECT COALESCE(promotion_cap_block_reason(14),'<null>')")
[ "$R" = "<null>" ] || die "ISC-5 — re-enable (role=live) must be exempt, got: '$R'"
ok "ISC-5 — already-live row exempt from caps (re-enable not blocked)"

# ── AC5/ISC-1: promote_live_strategy SKIPS a capped row (not forced) ──
PROM=$(scalar "SELECT promoted FROM promote_live_strategy(ARRAY[10]::int[],'b0000000-0000-0000-0000-000000000010'::uuid,1,'test')")
[ "$PROM" = "f" ] || die "AC5 — capped row 10 should be skipped (promoted=f), got promoted=$PROM"
ROLE=$(scalar "SELECT role FROM live_strategies WHERE id=10")
[ "$ROLE" = "bench" ] || die "AC5 — capped row 10 must stay bench, got role=$ROLE"
REASON=$(scalar "SELECT reason FROM promote_live_strategy(ARRAY[11]::int[],'b0000000-0000-0000-0000-000000000011'::uuid,1,'test')")
case "$REASON" in "skipped: instrument_cap:"*) ok "AC5 — guarded fn skips capped row with reason: $REASON" ;; *) die "AC5 — expected 'skipped: instrument_cap...', got: '$REASON'" ;; esac

# ── AC5 negative control: a passing candidate ACTUALLY flips role='live' ──
PROM=$(scalar "SELECT promoted FROM promote_live_strategy(ARRAY[12]::int[],'b0000000-0000-0000-0000-000000000012'::uuid,1,'test')")
[ "$PROM" = "t" ] || die "AC5 — passing row 12 should promote (promoted=t), got promoted=$PROM"
ROLE=$(scalar "SELECT role FROM live_strategies WHERE id=12 AND is_enabled=true")
[ "$ROLE" = "live" ] || die "AC5 — passing row 12 must be role=live+enabled, got role=$ROLE"
ok "AC5 negative control — passing candidate promotes to live (role flips)"

# ── ISC-4 end-to-end: hard-excluded row is SKIPPED by the guarded fn ──
PROM=$(scalar "SELECT promoted FROM promote_live_strategy(ARRAY[13]::int[],'b0000000-0000-0000-0000-000000000013'::uuid,1,'test')")
[ "$PROM" = "f" ] || die "ISC-4 — hard-excluded row 13 should be skipped, got promoted=$PROM"
ok "ISC-4 — guarded fn skips a payout-unsafe (inactive-instrument) candidate"

# ── ISC-5 grandfather: existing over-concentration was NEVER disabled by this migration ──
N_LIVE=$(scalar "SELECT count(*) FROM live_strategies WHERE role='live' AND is_enabled=true")
# 6 original + row 12 just promoted = 7; the migration never disables existing seats.
[ "$N_LIVE" = "7" ] || die "ISC-5 — expected 7 live (6 grandfathered + 1 newly promoted), got $N_LIVE"
ok "ISC-5 — existing concentration grandfathered (no retroactive disable)"

echo "═══ #724 migration test PASSED ($PASS checks) ═══"
