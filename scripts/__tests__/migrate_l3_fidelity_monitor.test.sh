#!/usr/bin/env bash
# scripts/__tests__/migrate_l3_fidelity_monitor.test.sh
#
# #725 AC-7 — verifies the L3 post-promotion fidelity monitor migration on an EPHEMERAL
# postgres:16 Docker container (ZERO risk to the production `ralph` DB — never `psql -h
# localhost` / default port; all SQL via `docker exec ... psql -U postgres`). Spins a
# throwaway container, builds a minimal faithful schema (the columns/tables
# demote_live_strategy references), applies the #725 migration, then exercises the
# canary-demote money-path the owner asked to be proven on a fixture before merge.
#
# Requirements: a host with `docker` (the dora host qualifies). Run as:
#   bash scripts/__tests__/migrate_l3_fidelity_monitor.test.sh
#
# Maps to #725 ISA:
#   ISC-A1  migration applies clean (psql exit 0 + its STRUCTURAL DO self-verify)
#   ISC-9a  CANARY DEMOTE (no open position): exec_failed breach -> demote to bench+verifying,
#           is_enabled=false, evidence epoch reset, l3_demoted_at/reason stamped, audit 'demoted'
#   ISC-3   #83 OPEN-POSITION GUARD: a seat with an open live_positions row is DEFERRED —
#           NOT disabled (stays role=live + enabled), audit 'deferred_open_position'
#   ISC-4   T0-fatal breach demotes to bench+quarantined (terminal)
#   ISC-9b  negative control: demoting a non-live seat is a 0-row skip (not forced)
#   ISC-6   l3_fidelity_events action CHECK rejects an unknown verb

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-06-20_l3_fidelity_monitor.sql}"
CONTAINER="${CONTAINER:-ft725_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-ft725test}"
DB=ft725

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
scalar()  { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -tAq -c "$1"; }
ok()   { echo "  ✓ $*"; PASS=$((PASS+1)); }
die()  { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
[ -f "$MIG" ] || die "migration not found: $MIG"

echo "═══ #725 L3-fidelity-monitor migration test (ephemeral $IMAGE) ═══"

cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

# ── minimal faithful schema: the tables/columns the #725 migration ALTERs + the fn reads ──
psql_db >/dev/null <<'SQL' || die "schema/seed"
CREATE TABLE winners (
  id uuid PRIMARY KEY,
  edge_status text,
  strategy_type_id text,
  instrument_id text
);
-- ft_pipeline_config pre-exists on prod (#485). The #725 migration ADD COLUMNs the flags.
CREATE TABLE ft_pipeline_config (
  id                 boolean PRIMARY KEY DEFAULT true CHECK (id),
  invariant_enforced boolean NOT NULL DEFAULT false,
  updated_at         timestamp without time zone NOT NULL DEFAULT now()
);
INSERT INTO ft_pipeline_config (id) VALUES (true) ON CONFLICT (id) DO NOTHING;
-- live_strategies pre-exists; #725 ADD COLUMNs l3_demoted_at/l3_demote_reason.
CREATE TABLE live_strategies (
  id serial PRIMARY KEY,
  winner_id uuid,
  role varchar,
  is_enabled boolean NOT NULL DEFAULT false,
  execution_status text,
  execution_evidence_reset_at timestamp without time zone,
  updated_at timestamp without time zone DEFAULT now()
);
CREATE TABLE live_positions (
  id serial PRIMARY KEY,
  live_strategy_id integer,
  opened_at timestamp without time zone DEFAULT now(),
  closed_at timestamp without time zone
);

INSERT INTO winners(id,edge_status,strategy_type_id,instrument_id) VALUES
 ('a0000000-0000-0000-0000-000000000001','edge_validated','donchian','MNQ.v.0'),
 ('a0000000-0000-0000-0000-000000000002','edge_validated','orb','ES.v.0'),
 ('a0000000-0000-0000-0000-000000000003','edge_validated','stoch_pop','MGC.v.0'),
 ('a0000000-0000-0000-0000-000000000004','edge_validated','trend_mtf','CL.v.0');
-- 4 live seats: 1 = clean demote, 2 = open-position defer, 3 = T0 quarantine, 4 = stays.
INSERT INTO live_strategies(id,winner_id,role,is_enabled,execution_status) VALUES
 (1,'a0000000-0000-0000-0000-000000000001','live',true,'execution_verified'),
 (2,'a0000000-0000-0000-0000-000000000002','live',true,'execution_verified'),
 (3,'a0000000-0000-0000-0000-000000000003','live',true,'execution_verified'),
 (4,'a0000000-0000-0000-0000-000000000004','bench',true,'verifying');
-- seat 2 holds an OPEN position (closed_at IS NULL) → #83 demote must DEFER.
INSERT INTO live_positions(live_strategy_id,closed_at) VALUES (2, NULL);
SELECT setval(pg_get_serial_sequence('live_strategies','id'), 100);
SELECT setval(pg_get_serial_sequence('live_positions','id'), 100);
SQL
ok "minimal schema + 4-seat cohort (incl. seat 2 with an open position) seeded"

# ── ISC-A1: migration applies clean (psql exit 0 + its own STRUCTURAL DO verify) ──
psql_db < "$MIG" >/dev/null || die "ISC-A1 — migration failed to apply (DO verify raised or SQL error)"
ok "ISC-A1 — migration applied clean (structural self-verify passed)"

# config flag defaults to FALSE (observe-only) — the fn does not depend on it; the Python
# monitor gates the CALL. Assert the default landed.
DFLT=$(scalar "SELECT l3_monitor_autodemote_enabled FROM ft_pipeline_config WHERE id=true")
[ "$DFLT" = "f" ] || die "ISC-5 — l3_monitor_autodemote_enabled should default FALSE, got $DFLT"
ok "ISC-5 — autodemote flag defaults FALSE (observe-only); multiplier/SLA columns present"

# ── ISC-9a: CANARY DEMOTE — exec_failed breach, no open position → demote to bench+verifying ──
DEMOTED=$(scalar "SELECT demoted FROM demote_live_strategy(1,'verifying','exec_failed','T1 0.40 < 0.90',0,5,2,20,0.42,'l3_monitor')")
[ "$DEMOTED" = "t" ] || die "ISC-9a — seat 1 should demote (demoted=t), got $DEMOTED"
ROLE=$(scalar "SELECT role FROM live_strategies WHERE id=1")
EN=$(scalar "SELECT is_enabled FROM live_strategies WHERE id=1")
ST=$(scalar "SELECT execution_status FROM live_strategies WHERE id=1")
RST=$(scalar "SELECT (execution_evidence_reset_at IS NOT NULL) FROM live_strategies WHERE id=1")
DAT=$(scalar "SELECT (l3_demoted_at IS NOT NULL) FROM live_strategies WHERE id=1")
[ "$ROLE" = "bench" ] || die "ISC-9a — demoted seat must be role=bench, got $ROLE"
[ "$EN" = "f" ]       || die "ISC-9a — demoted seat must be is_enabled=false, got $EN"
[ "$ST" = "verifying" ] || die "ISC-9a — exec_failed breach must land execution_status=verifying (re-verify path), got $ST"
[ "$RST" = "t" ]      || die "ISC-9a — evidence epoch must be reset for fresh re-verify"
[ "$DAT" = "t" ]      || die "ISC-9a — l3_demoted_at must be stamped"
AUD=$(scalar "SELECT count(*) FROM l3_fidelity_events WHERE live_strategy_id=1 AND action='demoted'")
[ "$AUD" = "1" ]      || die "ISC-9a — expected 1 'demoted' audit row for seat 1, got $AUD"
ok "ISC-9a — CANARY DEMOTE: exec_failed → bench+verifying, evidence reset, audited 'demoted'"

# ── ISC-3 / #83: OPEN-POSITION GUARD — seat 2 has an open position → DEFER, do NOT disable ──
DEMOTED=$(scalar "SELECT demoted FROM demote_live_strategy(2,'verifying','exec_failed','breach',0,3,0,20,0.30,'l3_monitor')")
[ "$DEMOTED" = "f" ] || die "ISC-3 — seat 2 (open position) must NOT demote, got demoted=$DEMOTED"
ROLE=$(scalar "SELECT role FROM live_strategies WHERE id=2")
EN=$(scalar "SELECT is_enabled FROM live_strategies WHERE id=2")
[ "$ROLE" = "live" ] || die "ISC-3 — seat 2 must STAY role=live (open position, #83 orphan guard), got $ROLE"
[ "$EN" = "t" ]      || die "ISC-3 — seat 2 must STAY is_enabled=true (never disable a seat with an open position), got $EN"
AUD=$(scalar "SELECT count(*) FROM l3_fidelity_events WHERE live_strategy_id=2 AND action='deferred_open_position'")
[ "$AUD" = "1" ]     || die "ISC-3 — expected 1 'deferred_open_position' audit row for seat 2, got $AUD"
ok "ISC-3 — #83 open-position guard: seat with open position DEFERRED (not disabled), audited"

# ── ISC-4: T0-fatal breach → demote to bench+quarantined (terminal) ──
DEMOTED=$(scalar "SELECT demoted FROM demote_live_strategy(3,'quarantined','quarantined','3 T0 fatal',3,2,0,20,0.55,'l3_monitor')")
[ "$DEMOTED" = "t" ] || die "ISC-4 — seat 3 should demote, got $DEMOTED"
ST=$(scalar "SELECT execution_status FROM live_strategies WHERE id=3")
[ "$ST" = "quarantined" ] || die "ISC-4 — T0-fatal breach must land execution_status=quarantined, got $ST"
ok "ISC-4 — T0-fatal breach → bench+quarantined (terminal, does not re-enter L2 cohort)"

# ── ISC-9b: negative control — demoting a non-live seat is a 0-row skip (not forced) ──
DEMOTED=$(scalar "SELECT demoted FROM demote_live_strategy(4,'verifying','exec_failed','breach',0,1,0,20,0.20,'l3_monitor')")
[ "$DEMOTED" = "f" ] || die "ISC-9b — seat 4 (role=bench) must NOT demote, got $DEMOTED"
ROLE=$(scalar "SELECT role FROM live_strategies WHERE id=4")
[ "$ROLE" = "bench" ] || die "ISC-9b — seat 4 must be unchanged bench, got $ROLE"
ok "ISC-9b — negative control: non-live seat is a 0-row skip, not a forced demote"

# ── ISC-6: action CHECK constraint rejects an unknown verb ──
if psql_db -c "INSERT INTO l3_fidelity_events(live_strategy_id,verdict,action) VALUES (1,'x','bogus_action')" >/dev/null 2>&1; then
  die "ISC-6 — action CHECK should reject 'bogus_action' but the insert succeeded"
fi
ok "ISC-6 — l3_fidelity_events.action CHECK rejects an unknown verb"

# ── input-validation: refuse a bad target status ──
if psql_db -c "SELECT demote_live_strategy(1,'live')" >/dev/null 2>&1; then
  die "input-validation — demote_live_strategy must refuse p_target_status='live'"
fi
ok "input-validation — refuses an invalid target status"

# ── ISC-guard: demote PASSES the production verification guard under invariant_enforced=TRUE ──
# Install a faithful minimal cross-product guard mirroring live_strategies_verification_guard_fn:
# when enforced, role='live' AND is_enabled requires execution_status IN
# ('execution_verified','grandfathered'); demotion edges (role->bench) are allowed. This closes
# the Forge LOW that guard-compat was source-read only. A positive control proves the guard is
# actually ACTIVE (so the demote isn't passing merely because the trigger is inert).
psql_db >/dev/null <<'SQL' || die "guard install"
CREATE OR REPLACE FUNCTION _test_verif_guard() RETURNS TRIGGER AS $fn$
DECLARE enforced boolean;
BEGIN
  SELECT invariant_enforced INTO enforced FROM ft_pipeline_config WHERE id = true;
  IF NOT COALESCE(enforced, true) THEN RETURN NEW; END IF;
  IF NEW.role='live' AND NEW.is_enabled
     AND NEW.execution_status NOT IN ('execution_verified','grandfathered') THEN
    RAISE EXCEPTION 'verification guard: role=live+enabled requires execution_verified/grandfathered (got %)', NEW.execution_status;
  END IF;
  RETURN NEW;
END;
$fn$ LANGUAGE plpgsql;
CREATE TRIGGER _test_verif_guard_trg BEFORE INSERT OR UPDATE ON live_strategies
  FOR EACH ROW EXECUTE FUNCTION _test_verif_guard();
UPDATE ft_pipeline_config SET invariant_enforced=true WHERE id=true;
INSERT INTO live_strategies(id,winner_id,role,is_enabled,execution_status)
 VALUES (50,'a0000000-0000-0000-0000-000000000001','live',true,'execution_verified');
SQL
ok "guard — faithful cross-product guard installed + invariant_enforced=TRUE"

# positive control: the guard is ACTIVE — an illegal non-verified->live+enabled write is REJECTED
if psql_db -c "UPDATE live_strategies SET role='live', is_enabled=true WHERE id=4" >/dev/null 2>&1; then
  die "guard-control — active guard must REJECT promoting a non-verified seat to live+enabled"
fi
ok "guard-control — active guard rejects an illegal non-verified->live write (guard is live)"

# the demote transition PASSES the active guard (role->bench is an allowed demotion edge)
DEMOTED=$(scalar "SELECT demoted FROM demote_live_strategy(50,'verifying','exec_failed','breach under guard',0,4,0,20,0.40,'l3_monitor')")
[ "$DEMOTED" = "t" ] || die "guard — demote must PASS the enforced verification guard, got demoted=$DEMOTED"
ROLE=$(scalar "SELECT role FROM live_strategies WHERE id=50")
[ "$ROLE" = "bench" ] || die "guard — demoted seat must be bench under enforced guard, got $ROLE"
ok "guard — demote transition PASSES under invariant_enforced=TRUE (allowed demotion edge)"

echo "═══ #725 migration test PASSED ($PASS checks) ═══"
