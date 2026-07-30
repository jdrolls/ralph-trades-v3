#!/usr/bin/env bash
# scripts/__tests__/migrate_2026-07-30_1354_nt_execution_replay_phantoms.test.sh
#
# Issue #1354 — broker-reconnect execution replay admits the same NT fill twice
# because an empty order_id makes execution_id non-colliding.
#
# Proves BOTH halves on an EPHEMERAL postgres:16 container — ZERO risk to the
# production `ralph` DB:
#   1. the PREVENTION: services/nt-webhook/server.py's real FILL_IDENTITY_INSERT_SQL,
#      extracted from the live source via `ast` (no import, so no psycopg2 needed),
#      so this test exercises the actual consumer statement rather than a copy.
#   2. the CLEANUP: scripts/migrate_2026-07-30_1354_nt_execution_replay_phantoms.sql.
#
# AC1  the 2026-07-29 replay POST (empty order_id, identical fill identity) inserts ZERO rows
# AC2  a genuinely NEW fill with an empty order_id IS still stored (no data loss)
# AC3  re-POSTing that same new fill is a no-op (execution_id unique key still holds)
# AC4  the populated-order_id path is unguarded and still inserts (money path unchanged)
# AC5  SI-style numeric price (62.785000000000004) matches exactly — no float round-trip
# AC6  the migration deletes exactly the twinned phantoms
# AC7  the migration PRESERVES an empty-order_id row with no twin (sole record of a real fill)
# AC8  the migration PRESERVES a phantom bound to a live order/position (fail-safe) and warns
# AC9  the migration is idempotent
# AC10 without the guard, the same replay DOES insert — proves the guard is load-bearing
#
# Every timestamp below is the exporter's REAL wire format —
# DateTime.ToString("o"), i.e. ISO-8601 with SEVEN fractional digits and a Z
# suffix. PG's timestamptz is microsecond-precision and rounds the 7th digit, so
# a payload-shaped fixture is the only way to prove the guard's ::timestamptz
# comparison still matches the row the unguarded INSERT stored from that string.
#
# Auto-removes the container on exit.
# Requirements: a host with `docker` and `python3`. Run as:
#   bash scripts/__tests__/migrate_2026-07-30_1354_nt_execution_replay_phantoms.test.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-07-30_1354_nt_execution_replay_phantoms.sql}"
SERVER_PY="${SERVER_PY:-$REPO_ROOT/services/nt-webhook/server.py}"
CONTAINER="${CONTAINER:-nt_execution_replay_phantoms_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-replaytest}"
DB=ntreplay

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
# -q so an INSERT..RETURNING with zero rows yields EMPTY stdout rather than the
# "INSERT 0 0" completion tag — the suppression checks below test for emptiness.
scalar()  { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -qtAc "$1"; }
ok()      { echo "  ✓ $*"; PASS=$((PASS+1)); }
die()     { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker  >/dev/null 2>&1 || die "setup expected docker to be available, got unavailable"
command -v python3 >/dev/null 2>&1 || die "setup expected python3 to be available, got unavailable"
[ -f "$MIG" ]       || die "setup expected migration file at '$MIG', got missing file"
[ -f "$SERVER_PY" ] || die "setup expected webhook server at '$SERVER_PY', got missing file"

echo "═══ #1354 NT replay-phantom guard + cleanup test (ephemeral $IMAGE) ═══"

# ── Render the REAL guard SQL from server.py with literal values bound ─────────
# `ast` parses the module without importing it, so psycopg2 is not required and
# the statement under test is byte-for-byte the one the webhook executes.
render_guard() {
  python3 - "$SERVER_PY" "$@" <<'PY'
import ast, sys

src, *vals = sys.argv[1:]
tree = ast.parse(open(src).read())
sql = None
for node in ast.walk(tree):
    if isinstance(node, ast.Assign):
        for target in node.targets:
            if getattr(target, "id", None) == "FILL_IDENTITY_INSERT_SQL":
                sql = node.value.value
if sql is None:
    sys.exit("FILL_IDENTITY_INSERT_SQL not found in server.py — the guard was removed or renamed")
if sql.count("%s") != len(vals):
    sys.exit(f"guard SQL takes {sql.count('%s')} params, test supplied {len(vals)}")
out = []
for chunk in sql.split("%s"):
    out.append(chunk)
    if vals:
        out.append(vals.pop(0))
print("".join(out))
PY
}

# execution_id, order_id, account, instrument, side, price, quantity, nt_time, raw_json,
#   then the identity: account, instrument, side, quantity, price, nt_time
guard_sql() {
  local exec_id="$1" order_id="$2" acct="$3" inst="$4" side="$5" px="$6" qty="$7" ts="$8"
  render_guard \
    "'$exec_id'" "'$order_id'" "'$acct'" "'$inst'" "'$side'" "$px" "$qty" "'$ts'" "'{}'::jsonb" \
    "'$acct'" "'$inst'" "'$side'" "$qty" "$px" "'$ts'"
}

# ── boot container ──
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null \
  || die "setup expected docker run exit 0, got non-zero"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 \
  -c "CREATE DATABASE $DB" >/dev/null || die "setup expected CREATE DATABASE exit 0, got non-zero"

# ── minimal faithful nt_executions schema — the prod column types and the
#    execution_id unique constraint that #1354 says is bypassed. matched_* are
#    plain integers here (prod FKs them to live_orders/live_positions); the
#    migration only reads them for NULL-ness, so the FK adds nothing to the test.
psql_db >/dev/null <<'SQL' || die "setup expected seed schema to apply, got non-zero"
CREATE TABLE nt_executions (
    id                  SERIAL PRIMARY KEY,
    execution_id        TEXT NOT NULL UNIQUE,
    order_id            TEXT,
    account             TEXT NOT NULL,
    instrument          TEXT NOT NULL,
    side                TEXT NOT NULL,
    price               NUMERIC NOT NULL,
    quantity            INTEGER NOT NULL,
    nt_time             TIMESTAMPTZ NOT NULL,
    received_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    raw_json            JSONB,
    matched_order_id    INTEGER,
    matched_position_id INTEGER,
    reconciled_at       TIMESTAMPTZ,
    classification      TEXT,
    entry_timing_mode   TEXT
);
SQL

# The live 2026-07-29 fill (prod id=25699) — populated order_id, arrived 13:35.
psql_db >/dev/null <<'SQL' || die "setup expected live-fill seed to apply, got non-zero"
INSERT INTO nt_executions
    (execution_id, order_id, account, instrument, side, price, quantity, nt_time, classification)
VALUES
    ('BX-M103090050562_2596113207_20260729133519076', '2596113207', 'BX-M103090050562',
     'MNQ SEP26', 'Long', 27973.0, 1, '2026-07-29T13:35:19.0760000Z', 'mirror'),
    ('BX-M103090050562_2575790099_20260703124501771', '2575790099', 'BX-M103090050562',
     'SI SEP26', 'Long', 62.785000000000004, 1, '2026-07-03T12:45:01.7710000Z', 'mirror');
SQL

# ── AC1: the replay POST inserts zero rows ────────────────────────────────────
BEFORE="$(scalar "SELECT count(*) FROM nt_executions")"
GUARD="$(guard_sql 'BX-M103090050562__20260729133519076' '' 'BX-M103090050562' \
                   'MNQ SEP26' 'Long' 27973.0 1 '2026-07-29T13:35:19.0760000Z')"
RET="$(scalar "$GUARD")"
[ -z "$RET" ] || die "AC1 expected the replay insert to RETURN no id, got id=$RET"
AFTER="$(scalar "SELECT count(*) FROM nt_executions")"
[ "$AFTER" = "$BEFORE" ] || die "AC1 expected row count to stay $BEFORE, got $AFTER"
ok "AC1 replay POST with empty order_id inserted zero rows (identity guard held)"

# ── AC5: SI-style numeric price matches exactly ───────────────────────────────
GUARD="$(guard_sql 'BX-M103090050562__20260703124501771' '' 'BX-M103090050562' \
                   'SI SEP26' 'Long' 62.785000000000004 1 '2026-07-03T12:45:01.7710000Z')"
RET="$(scalar "$GUARD")"
[ -z "$RET" ] || die "AC5 expected the SI replay to be suppressed, got id=$RET (numeric compared through a float?)"
ok "AC5 numeric price 62.785000000000004 matched exactly — replay suppressed"

# ── AC2: a genuinely new empty-order_id fill IS stored ────────────────────────
GUARD="$(guard_sql 'BX-M103090050562__20260729140000000' '' 'BX-M103090050562' \
                   'MNQ SEP26' 'Short' 27900.25 1 '2026-07-29T14:00:00.0000000Z')"
NEW_ID="$(scalar "$GUARD")"
[ -n "$NEW_ID" ] || die "AC2 expected a NEW unresolvable-order_id fill to be stored, got suppressed (data loss)"
ok "AC2 new fill with unresolvable order_id was stored (id=$NEW_ID) — no data loss"

# ── AC3: re-POSTing that same new fill is a no-op ─────────────────────────────
RET="$(scalar "$GUARD")"
[ -z "$RET" ] || die "AC3 expected the identical re-POST to be a no-op, got id=$RET"
ok "AC3 identical re-POST suppressed (execution_id unique key + identity guard)"

# ── AC4: the populated-order_id path is unguarded and still inserts ───────────
UNGUARDED="$(python3 - "$SERVER_PY" <<'PY'
import ast, sys
tree = ast.parse(open(sys.argv[1]).read())
for node in ast.walk(tree):
    if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "INSERT_SQL" for t in node.targets):
        sql = node.value.value
        break
else:
    sys.exit("INSERT_SQL not found in server.py")
if "WHERE NOT EXISTS" in sql:
    sys.exit("INSERT_SQL gained a guard — the money path must stay unguarded (#1354)")
print(sql.replace("%s, %s, %s, %s, %s, %s, %s, %s, %s",
  "'BX-M103090050562_2596113482_20260729133609260','2596113482','BX-M103090050562',"
  "'MNQ SEP26','Short',27955.25,1,'2026-07-29T13:36:09.2600000Z','{}'::jsonb"))
PY
)"
RET="$(scalar "$UNGUARDED")"
[ -n "$RET" ] || die "AC4 expected the populated-order_id insert to store, got suppressed"
ok "AC4 populated-order_id path unguarded and still inserts (id=$RET)"

# ── AC10: without the guard, the replay DOES insert — the guard is load-bearing
#    Mutation check: the same payload through the UNGUARDED statement lands a
#    phantom, which is precisely the #1354 defect. If this passes trivially the
#    test above proves nothing.
psql_db >/dev/null <<'SQL' || die "AC10 expected the unguarded replay insert to succeed, got non-zero"
INSERT INTO nt_executions
    (execution_id, order_id, account, instrument, side, price, quantity, nt_time, classification)
VALUES ('BX-M103090050562__20260729133519076', '', 'BX-M103090050562', 'MNQ SEP26',
        'Long', 27973.0, 1, '2026-07-29T13:35:19.0760000Z', 'mirror')
ON CONFLICT (execution_id) DO NOTHING;
SQL
PHANTOM="$(scalar "SELECT count(*) FROM nt_executions WHERE execution_id='BX-M103090050562__20260729133519076'")"
[ "$PHANTOM" = "1" ] || die "AC10 expected the unguarded path to admit the phantom, got count=$PHANTOM"
ok "AC10 unguarded insert admits the phantom — the guard is load-bearing, not decorative"

# ── seed the remaining migration fixtures ─────────────────────────────────────
psql_db >/dev/null <<'SQL' || die "setup expected migration fixtures to apply, got non-zero"
-- a twinned phantom whose twin arrived first (the SI 2026-07-03 pair)
INSERT INTO nt_executions
    (execution_id, order_id, account, instrument, side, price, quantity, nt_time, classification)
VALUES ('BX-M103090050562__20260703124501771', '', 'BX-M103090050562', 'SI SEP26',
        'Long', 62.785000000000004, 1, '2026-07-03T12:45:01.7710000Z', 'mirror');
-- a twinned phantom the reconciler already bound to a live position (fail-safe)
INSERT INTO nt_executions
    (execution_id, order_id, account, instrument, side, price, quantity, nt_time,
     matched_position_id, classification)
VALUES ('BX-MATCHED__20260728120000000', '', 'BX-M103090050562', 'MNQ SEP26',
        'Long', 27000.0, 1, '2026-07-28T12:00:00.0000000Z', 4242, 'mirror'),
       ('BX-MATCHED_999_20260728120000000', '999', 'BX-M103090050562', 'MNQ SEP26',
        'Long', 27000.0, 1, '2026-07-28T12:00:00.0000000Z', NULL, 'mirror');
SQL

TWINLESS_ID="$NEW_ID"   # AC2's row has no populated-order_id twin

# ── AC6/AC7/AC8: apply the migration ─────────────────────────────────────────
BEFORE="$(scalar "SELECT count(*) FROM nt_executions")"
MIG_OUT="$(psql_db -f - < "$MIG" 2>&1)" || die "AC6 expected migration exit 0, got non-zero: $MIG_OUT"
echo "$MIG_OUT" | grep -q "replay phantoms found: 3" \
  || die "AC6 expected the migration to report 3 phantoms, got: $(echo "$MIG_OUT" | grep -i phantom || echo none)"
echo "$MIG_OUT" | grep -q "self-verify OK" \
  || die "AC6 expected the migration self-verify to pass, got: $MIG_OUT"

for gone in 'BX-M103090050562__20260729133519076' 'BX-M103090050562__20260703124501771'; do
  N="$(scalar "SELECT count(*) FROM nt_executions WHERE execution_id='$gone'")"
  [ "$N" = "0" ] || die "AC6 expected phantom '$gone' deleted, got count=$N"
done
AFTER="$(scalar "SELECT count(*) FROM nt_executions")"
[ "$AFTER" = "$((BEFORE - 2))" ] || die "AC6 expected exactly 2 deletions ($((BEFORE - 2)) rows), got $AFTER"
ok "AC6 migration deleted exactly the 2 unmatched twinned phantoms"

N="$(scalar "SELECT count(*) FROM nt_executions WHERE id=$TWINLESS_ID")"
[ "$N" = "1" ] || die "AC7 expected the twin-less empty-order_id fill (id=$TWINLESS_ID) preserved, got count=$N"
ok "AC7 twin-less empty-order_id fill preserved — sole record of a real fill survives"

N="$(scalar "SELECT count(*) FROM nt_executions WHERE execution_id='BX-MATCHED__20260728120000000'")"
[ "$N" = "1" ] || die "AC8 expected the reconciler-matched phantom preserved (fail-safe), got count=$N"
echo "$MIG_OUT" | grep -qi "LEFT IN PLACE" \
  || die "AC8 expected a WARNING about the matched phantom left in place, got: $MIG_OUT"
ok "AC8 reconciler-matched phantom preserved and warned about (fail-safe held)"

# ── AC9: idempotent ──────────────────────────────────────────────────────────
BEFORE="$(scalar "SELECT count(*) FROM nt_executions")"
MIG_OUT2="$(psql_db -f - < "$MIG" 2>&1)" || die "AC9 expected a second migration run to exit 0, got non-zero: $MIG_OUT2"
AFTER="$(scalar "SELECT count(*) FROM nt_executions")"
[ "$AFTER" = "$BEFORE" ] || die "AC9 expected the second run to change nothing ($BEFORE rows), got $AFTER"
echo "$MIG_OUT2" | grep -q "replay phantoms found: 1" \
  || die "AC9 expected the second run to see only the 1 matched phantom, got: $(echo "$MIG_OUT2" | grep -i phantom || echo none)"
ok "AC9 migration is idempotent"

echo "═══ #1354 replay-guard + cleanup test: $PASS/10 checks passed ═══"
