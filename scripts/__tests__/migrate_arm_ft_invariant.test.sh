#!/usr/bin/env bash
# Verifies the #830/#1073 cutover migration against an ephemeral Postgres instance.
# Every connection uses the explicitly published non-default port; it never contacts
# localhost:5432 or a host-level production database.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-07-07_arm_ft_invariant.sql}"
IMAGE="${IMAGE:-postgres:16}"
PORT="${PORT:-55473}"
PW="${PW:-armfttest}"
DB="ralph"
CONTAINER="${CONTAINER:-arm_ft_invariant_migtest_$$}"

PASS=0
psql_admin() { PGPASSWORD="$PW" psql -h 127.0.0.1 -p "$PORT" -U postgres -d postgres -v ON_ERROR_STOP=1 "$@"; }
psql_db() { PGPASSWORD="$PW" psql -h 127.0.0.1 -p "$PORT" -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
command -v psql >/dev/null 2>&1 || die "psql client not available on this host"
[ -f "$MIG" ] || die "migration not found: $MIG"

echo "═══ #830/#1073 FT invariant arm migration test (ephemeral $IMAGE, port $PORT) ═══"
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" -p "127.0.0.1:$PORT:5432" "$IMAGE" >/dev/null \
  || die "docker run (explicit test port $PORT)"
for _ in $(seq 1 30); do
  PGPASSWORD="$PW" pg_isready -h 127.0.0.1 -p "$PORT" -U postgres >/dev/null 2>&1 && break
  sleep 1
done
PGPASSWORD="$PW" pg_isready -h 127.0.0.1 -p "$PORT" -U postgres >/dev/null 2>&1 || die "ephemeral postgres did not become ready"

# Mandatory DB-safety evidence before the first DDL/write (CREATE DATABASE).
echo "DB safety preflight before CREATE DATABASE:"
psql_admin -c "SELECT current_database(), inet_server_port();"
psql_admin -c "CREATE DATABASE $DB;" >/dev/null || die "CREATE DATABASE"

# Mandatory DB-safety evidence before fixture DDL/writes.
echo "DB safety preflight before fixture DDL/write:"
psql_db -c "SELECT current_database(), inet_server_port();"

psql_db >/dev/null <<'SQL' || die "fixture schema"
CREATE TABLE public.winners (
  id uuid PRIMARY KEY,
  edge_status text NOT NULL
);
CREATE TABLE public.ft_pipeline_config (
  id boolean PRIMARY KEY DEFAULT true CHECK (id),
  invariant_enforced boolean NOT NULL DEFAULT false,
  grandfather_cutover_at timestamp without time zone,
  notes text,
  updated_at timestamp without time zone NOT NULL DEFAULT now()
);
CREATE TABLE public.live_strategies (
  id serial PRIMARY KEY,
  winner_id uuid NOT NULL REFERENCES public.winners(id),
  role text NOT NULL,
  is_enabled boolean NOT NULL DEFAULT false,
  execution_status text NOT NULL DEFAULT 'pending',
  updated_at timestamp without time zone NOT NULL DEFAULT now(),
  CONSTRAINT live_strategies_execution_status_chk CHECK
    (execution_status IN ('pending', 'verifying', 'execution_verified', 'exec_failed', 'quarantined', 'grandfathered'))
);

-- This fixture guard models the installed guard's relevant current semantics: the
-- flag gate, verified+edge-valid winner path, and grandfathered continuation only.
CREATE FUNCTION public.live_strategies_verification_guard_fn() RETURNS trigger AS $$
DECLARE enforced boolean; winner_edge text;
BEGIN
  SELECT invariant_enforced INTO enforced FROM public.ft_pipeline_config WHERE id = true;
  IF NOT COALESCE(enforced, true) THEN RETURN NEW; END IF;
  IF NEW.role = 'live' AND NEW.is_enabled THEN
    IF NEW.execution_status = 'grandfathered'
       AND TG_OP = 'UPDATE' AND OLD.role = 'live' AND OLD.is_enabled
       AND OLD.execution_status = 'grandfathered' THEN
      NULL;
    ELSIF NEW.execution_status = 'execution_verified' THEN
      SELECT edge_status INTO winner_edge FROM public.winners WHERE id = NEW.winner_id;
      IF winner_edge IS DISTINCT FROM 'edge_validated' THEN
        RAISE EXCEPTION 'FT-pipeline invariant: verified live strategy requires edge_validated winner';
      END IF;
    ELSE
      RAISE EXCEPTION 'FT-pipeline invariant: live+enabled requires execution_verified or grandfathered continuation';
    END IF;
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_live_strategies_verification_guard
  BEFORE INSERT OR UPDATE ON public.live_strategies
  FOR EACH ROW EXECUTE FUNCTION public.live_strategies_verification_guard_fn();
CREATE FUNCTION public.promote_live_strategy() RETURNS void AS $$ BEGIN END; $$ LANGUAGE plpgsql;
SQL

# Required closed-set probe before fixture writes use execution-status literals.
psql_db -c "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='public.live_strategies'::regclass AND contype='c';"
psql_db >/dev/null <<'SQL' || die "fixture seed"
INSERT INTO public.winners(id, edge_status) VALUES
 ('11111111-1111-1111-1111-111111111111', 'edge_validated');
INSERT INTO public.ft_pipeline_config(id, invariant_enforced, notes)
 VALUES (true, false, 'Seeded by #485 migration.');
INSERT INTO public.live_strategies(winner_id, role, is_enabled, execution_status) VALUES
 ('11111111-1111-1111-1111-111111111111', 'live', true, 'execution_verified'),
 ('11111111-1111-1111-1111-111111111111', 'live', false, 'pending'),
 ('11111111-1111-1111-1111-111111111111', 'live', true, 'grandfathered');
SQL
ok "valid preflight fleet seeded (verified, disabled-invalid probe, grandfather continuation)"

apply_migration() {
  # PORT proves the client is using the fixture's explicitly published non-5432
  # host mapping. PostgreSQL reports its container listener (5432) through
  # inet_server_port(), so the migration's server-port preflight must expect 5432.
  echo "Migration DB identity (emitted by the migration before DDL/write; client port $PORT, server port 5432):"
  psql_db -v expected_port=5432 -f "$MIG"
}

apply_migration || die "first migration apply"
ok "migration applied against the explicit non-5432 ephemeral database"

psql_db >/dev/null <<'SQL' || die "flag/default assertions"
DO $$
DECLARE default_expr text;
BEGIN
  IF (SELECT invariant_enforced FROM public.ft_pipeline_config WHERE id = true) IS DISTINCT FROM true THEN
    RAISE EXCEPTION 'singleton invariant_enforced was not armed';
  END IF;
  SELECT pg_get_expr(ad.adbin, ad.adrelid) INTO default_expr
    FROM pg_attribute a JOIN pg_attrdef ad ON ad.adrelid=a.attrelid AND ad.adnum=a.attnum
   WHERE a.attrelid='public.ft_pipeline_config'::regclass AND a.attname='invariant_enforced';
  IF default_expr IS DISTINCT FROM 'true' THEN
    RAISE EXCEPTION 'invariant_enforced default is %, expected true', default_expr;
  END IF;
END $$;
SQL
ok "cutover arms the singleton flag and changes the column default to true"

psql_db >/dev/null <<'SQL' || die "negative guard assertion"
DO $$
BEGIN
  BEGIN
    UPDATE public.live_strategies SET is_enabled = true WHERE id = 2;
    RAISE EXCEPTION 'unverified live+enabled row was accepted';
  EXCEPTION WHEN OTHERS THEN
    IF SQLERRM NOT LIKE '%FT-pipeline invariant%' THEN RAISE; END IF;
  END;
END $$;
-- Existing explicit grandfathered live seats retain their continuation semantics.
UPDATE public.live_strategies SET updated_at = now() WHERE id = 3;
SQL
ok "guard rejects pending live enable while preserving grandfathered continuation"

apply_migration || die "idempotency rerun"
ok "migration re-runs cleanly with preflights and negative probe intact"

psql_db >/dev/null <<'SQL' || die "recreated config default assertion"
DELETE FROM public.ft_pipeline_config WHERE id = true;
INSERT INTO public.ft_pipeline_config(id) VALUES (true);
DO $$
BEGIN
  IF (SELECT invariant_enforced FROM public.ft_pipeline_config WHERE id = true) IS DISTINCT FROM true THEN
    RAISE EXCEPTION 'recreated config did not inherit fail-closed default true';
  END IF;
END $$;
SQL
ok "recreated config row inherits invariant_enforced=true"

echo "PASS: $PASS assertions"
