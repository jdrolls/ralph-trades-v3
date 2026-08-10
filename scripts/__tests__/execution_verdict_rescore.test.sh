#!/usr/bin/env bash
# Behavioural test for issue #1544 — audited re-score path for stale-gate fidelity verdicts.
#
# WHY THIS IS A CONTAINER TEST AND NOT A UNIT TEST:
#   The thing under test is a WRITE to live_strategies that has to survive the real
#   production triggers — live_strategies_verification_guard_fn (transition legality,
#   identity pin, cross-product invariant), revoke_inherited_execution_provenance, and the
#   audit triggers — plus a UNIQUE index that is the entire laundry-cycle brake. None of
#   that exists against a mock. A green mock suite would prove only that the Python called
#   the SQL it meant to call, which is not the claim: the claim is that an exec_failed
#   bench seat can be legally re-opened, that a money-path seat cannot, and that the same
#   seat cannot be re-opened twice for the same gate.
#
# WHAT IT PROVES, in order:
#   1. propose (default) writes NOTHING — no status change, no audit row.
#   2. apply clears ONLY superseded-gate bench seats, through the live guard trigger.
#   3. a current-gate verdict is NOT cleared (the gate still exists; nothing is stale).
#   4. role='live' is structurally unreachable — the money-path scope of #1544 decision 4.
#   5. an open live_positions row refuses the clear (gotcha #83 analogue).
#   6. THE LAUNDRY-CYCLE BRAKE: a seat re-demoted under the SAME superseded gate is refused
#      a second re-score by the audit table's unique index. This is the half that matters —
#      a re-score path that can be re-run until a seat passes is a promotion gate with an
#      unlimited retry budget.
#   7. --max-resets bounds a single run.
#   8. the tool still runs (read-only) against a DB where the migration has NOT been applied,
#      and refuses --apply there loudly rather than writing without an audit trail.
#
# DB-SAFETY: everything runs inside a container this script starts and removes. It never
# touches port 5432 on the host and never reaches ralph-live. Every psql call goes through
# `docker exec`, and the target database + port are echoed into the transcript below.
#
# Usage:  bash scripts/__tests__/execution_verdict_rescore.test.sh
# Skips (exit 0) when docker is unavailable, so it is safe in CI images without it.

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-10_1544_gate_version_rescore.sql"
SCHEMA="$REPO_ROOT/engine/tests/fixtures/schema.sql"
TOOL="$REPO_ROOT/scripts/execution_verdict_rescore.py"
CONTAINER="rescore-1544-test-$$"
HOST_PORT="${RESCORE_TEST_PORT:-55444}"
WORKDIR="$(mktemp -d)"

PASS=0
FAIL=0
pass() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
fail() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }

cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; rm -rf "$WORKDIR"; }
trap cleanup EXIT

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    echo "SKIP: docker unavailable — #1544 re-score behaviour is unverified in this environment."
    exit 0
fi
if ! python3 -c "import sqlalchemy" >/dev/null 2>&1; then
    echo "SKIP: sqlalchemy unavailable — #1544 re-score behaviour is unverified here."
    exit 0
fi
[ -f "$MIGRATION" ] || { echo "FAIL: migration not found at $MIGRATION"; exit 1; }
[ -f "$SCHEMA" ]    || { echo "FAIL: schema fixture not found at $SCHEMA"; exit 1; }
[ -f "$TOOL" ]      || { echo "FAIL: tool not found at $TOOL"; exit 1; }

# -h 127.0.0.1 on purpose: a unix-socket connection makes inet_server_port() NULL, and the
# DB-safety echo below has to show a real port to be evidence of anything.
psql_q() { docker exec -i "$CONTAINER" psql -h 127.0.0.1 -U ralph -d ralph -Atq -c "$1" 2>&1; }
DSN="postgresql+psycopg2://ralph:t@127.0.0.1:${HOST_PORT}/ralph"

run_tool() {   # run_tool <label> [args...]
    local label="$1"; shift
    python3 "$TOOL" --dsn "$DSN" --report-jsonl "$WORKDIR/${label}.jsonl" \
        --actor "test-$label" "$@" > "$WORKDIR/${label}.out" 2>&1
    echo $?
}

summary_field() {  # summary_field <label> <field>
    python3 - "$WORKDIR/$1.jsonl" "$2" <<'PY'
import json, sys
path, field = sys.argv[1], sys.argv[2]
value = ""
try:
    for line in open(path, encoding="utf-8"):
        row = json.loads(line)
        if row.get("record_type") == "summary":
            value = row.get(field, "")
except OSError:
    value = ""
print(value)
PY
}

echo "── booting ephemeral postgres (container=$CONTAINER port=$HOST_PORT) ──"
docker run -d --name "$CONTAINER" \
    -e POSTGRES_PASSWORD=t -e POSTGRES_USER=ralph -e POSTGRES_DB=ralph \
    -p "${HOST_PORT}:5432" postgres:16 >/dev/null || { echo "FAIL: could not start postgres"; exit 1; }

for _ in $(seq 1 60); do
    docker exec "$CONTAINER" pg_isready -h 127.0.0.1 -U ralph -d ralph >/dev/null 2>&1 && break
    sleep 2
done
docker exec "$CONTAINER" pg_isready -h 127.0.0.1 -U ralph -d ralph >/dev/null 2>&1 \
    || { echo "FAIL: postgres never became ready"; exit 1; }

# DB-Safety rule 2 verbatim: database AND port, echoed into the transcript.
echo "  target database: $(psql_q 'SELECT current_database(), inet_server_port();') (ephemeral container — NOT prod)"

docker cp "$SCHEMA" "$CONTAINER:/tmp/schema.sql" >/dev/null
docker exec -i "$CONTAINER" psql -U ralph -d ralph -q -f /tmp/schema.sql >/dev/null 2>&1
[ "$(psql_q "SELECT count(*) FROM information_schema.tables WHERE table_name='live_strategies';")" = "1" ] \
    || { echo "FAIL: schema fixture did not load"; exit 1; }

# ── seed ─────────────────────────────────────────────────────────────────────────────
# Reasons are verbatim shapes lifted from the production fleet (2026-08-10 read of
# ralph-live): two removed-gate reasons, one current-gate reason.
LEGACY_T1="exec_failed: T1 rate 0.870 below threshold 0.900"
LEGACY_PNL="exec_failed: live net P&L -412.50 <= floor 0.0 over 24 matched trade(s) (t1_rate 0.750, T2 3 diag)"
CURRENT_FD="exec_failed: entry fill-delta p95 107.15 ticks exceeds 4.0x band (32.0) over 63 matched trade(s) — fat adverse slippage tail"

SEED_OUT="$(docker exec -i "$CONTAINER" psql -U ralph -d ralph -v ON_ERROR_STOP=1 -q 2>&1 <<SQL
INSERT INTO ft_pipeline_config (id, invariant_enforced) VALUES (TRUE, TRUE)
  ON CONFLICT (id) DO UPDATE SET invariant_enforced = TRUE;
INSERT INTO sim_accounts (id, name, tradovate_account_id) VALUES (901, 'rescore-test', 'RESCORE-TEST-901') ON CONFLICT DO NOTHING;
-- live_strategies carries UNIQUE(winner_id, sim_account_id), so each seat needs its own winner.
INSERT INTO winners (id, strategy_type_id, instrument_id)
VALUES ('11111111-1111-1111-1111-111111111111', 'orb', 'MNQ.CME'),
       ('22222222-2222-2222-2222-222222222222', 'orb', 'MES.CME'),
       ('33333333-3333-3333-3333-333333333333', 'orb', 'MGC.COMEX'),
       ('44444444-4444-4444-4444-444444444444', 'orb', 'MCL.NYMEX'),
       ('55555555-5555-5555-5555-555555555555', 'orb', 'M2K.CME');

INSERT INTO live_strategies (id, winner_id, sim_account_id, role, is_enabled,
                             execution_status, fail_reason, matched_trades)
VALUES
  (401, '11111111-1111-1111-1111-111111111111', 901, 'bench', false, 'exec_failed', '$LEGACY_T1', 23),
  (402, '22222222-2222-2222-2222-222222222222', 901, 'bench', false, 'exec_failed', '$LEGACY_PNL', 24),
  (403, '33333333-3333-3333-3333-333333333333', 901, 'bench', true,  'exec_failed', '$CURRENT_FD', 63),
  (404, '44444444-4444-4444-4444-444444444444', 901, 'live',  false, 'exec_failed', '$LEGACY_T1', 20),
  (405, '55555555-5555-5555-5555-555555555555', 901, 'bench', false, 'exec_failed', '$LEGACY_T1', 21);

INSERT INTO live_positions (id, live_strategy_id, contract_symbol, quantity, avg_entry_price, closed_at)
VALUES (9001, 405, 'MNQZ26', 1, 20000, NULL);
SQL
)"
[ "$(psql_q 'SELECT count(*) FROM live_strategies WHERE id BETWEEN 401 AND 405;')" = "5" ] \
    || { echo "FAIL: seed rows did not insert"; echo "$SEED_OUT"; exit 1; }

echo "── applying migration ──"
docker cp "$MIGRATION" "$CONTAINER:/tmp/m.sql" >/dev/null
MIG_OUT="$(docker exec -i "$CONTAINER" psql -U ralph -d ralph -v ON_ERROR_STOP=1 -f /tmp/m.sql 2>&1)"
echo "$MIG_OUT" | grep -q '#1544 OK' \
    && pass "migration applies and self-verifies" \
    || fail "migration did not self-verify: $MIG_OUT"

# Idempotence: a second apply must be a clean no-op.
docker exec -i "$CONTAINER" psql -U ralph -d ralph -v ON_ERROR_STOP=1 -f /tmp/m.sql >/dev/null 2>&1 \
    && pass "migration is idempotent (re-apply is a no-op)" \
    || fail "re-applying the migration failed"

# Backfill honesty: a current-FAMILY reason must NOT be stamped with the current gate
# version. Claiming we know a pre-stamp verdict was written under today's gate is exactly
# how a seat becomes permanently un-rescorable.
[ "$(psql_q 'SELECT execution_gate_version FROM live_strategies WHERE id=401;')" = "pre-stamp:legacy-t1-rate" ] \
    && pass "backfill classifies the removed t1_rate gate" \
    || fail "seat 401 backfill = $(psql_q 'SELECT execution_gate_version FROM live_strategies WHERE id=401;')"
[ "$(psql_q 'SELECT execution_gate_version FROM live_strategies WHERE id=402;')" = "pre-stamp:legacy-realized-pnl" ] \
    && pass "backfill classifies the removed realized-P&L gate" \
    || fail "seat 402 backfill = $(psql_q 'SELECT execution_gate_version FROM live_strategies WHERE id=402;')"
[ "$(psql_q 'SELECT execution_gate_version FROM live_strategies WHERE id=403;')" = "pre-stamp:current-family" ] \
    && pass "backfill does NOT claim a pre-stamp row carries the current gate version" \
    || fail "seat 403 backfill = $(psql_q 'SELECT execution_gate_version FROM live_strategies WHERE id=403;')"

# ── 1. propose writes nothing ────────────────────────────────────────────────────────
echo "── phase 1: propose (default, read-only) ──"
RC="$(run_tool propose)"
[ "$RC" = "0" ] || fail "propose exited $RC: $(tail -5 "$WORKDIR/propose.out")"
[ "$(summary_field propose applied)" = "0" ] \
    && pass "propose applied=0" || fail "propose reported applied=$(summary_field propose applied)"
[ "$(psql_q "SELECT count(*) FROM live_strategies WHERE execution_status='exec_failed';")" = "5" ] \
    && pass "propose left every verdict untouched" || fail "propose mutated live_strategies"
[ "$(psql_q 'SELECT count(*) FROM execution_verdict_rescore_audit;')" = "0" ] \
    && pass "propose wrote no audit row" || fail "propose wrote an audit row"
grep -q 'PROPOSE-ONLY' "$WORKDIR/propose.out" \
    && pass "propose tells the operator how to persist" || fail "propose banner missing"

# ── 2-5. apply ───────────────────────────────────────────────────────────────────────
echo "── phase 2: apply ──"
RC="$(run_tool apply --apply)"
[ "$RC" = "0" ] || fail "apply exited $RC: $(tail -10 "$WORKDIR/apply.out")"
[ "$(summary_field apply applied)" = "2" ] \
    && pass "apply cleared exactly the two superseded-gate bench seats" \
    || fail "apply reported applied=$(summary_field apply applied) (expected 2)"

[ "$(psql_q 'SELECT execution_status FROM live_strategies WHERE id=401;')" = "verifying" ] \
    && pass "401 exec_failed -> verifying survives the live verification guard" \
    || fail "401 status = $(psql_q 'SELECT execution_status FROM live_strategies WHERE id=401;')"
[ "$(psql_q 'SELECT execution_status FROM live_strategies WHERE id=402;')" = "verifying" ] \
    && pass "402 exec_failed -> verifying" \
    || fail "402 status = $(psql_q 'SELECT execution_status FROM live_strategies WHERE id=402;')"
[ "$(psql_q 'SELECT execution_status FROM live_strategies WHERE id=403;')" = "exec_failed" ] \
    && pass "403 current-gate verdict NOT cleared" || fail "403 was cleared — the gate still exists"
[ "$(psql_q 'SELECT execution_status FROM live_strategies WHERE id=404;')" = "exec_failed" ] \
    && pass "404 role='live' is structurally unreachable (#1544 decision 4)" \
    || fail "404 money-path seat was mutated"
[ "$(psql_q 'SELECT execution_status FROM live_strategies WHERE id=405;')" = "exec_failed" ] \
    && pass "405 open live_positions row refuses the clear (gotcha #83 analogue)" \
    || fail "405 was cleared while holding an open position"

# The evidence epoch must be untouched: stamping it DISCARDS the seat's accrued evidence
# (the scorer floors its window at GREATEST(window_start, execution_evidence_reset_at)),
# which is the opposite of what a gate-defect re-score wants.
[ "$(psql_q 'SELECT count(*) FROM live_strategies WHERE execution_evidence_reset_at IS NOT NULL;')" = "0" ] \
    && pass "execution_evidence_reset_at untouched — no evidence was discarded" \
    || fail "the re-score stamped execution_evidence_reset_at and destroyed evidence"

# Audit trail: pre-image preserved, both gate versions recorded, actor recorded.
[ "$(psql_q 'SELECT count(*) FROM execution_verdict_rescore_audit;')" = "2" ] \
    && pass "audit trail has one row per clear" || fail "audit row count wrong"
[ "$(psql_q "SELECT count(*) FROM execution_verdict_rescore_audit WHERE prior_fail_reason LIKE '%T1 rate%' AND actor='test-apply' AND prior_execution_status='exec_failed';")" = "1" ] \
    && pass "audit row records actor + the cleared verdict's pre-image" || fail "audit row is missing provenance"
[ "$(psql_q "SELECT count(*) FROM live_strategies WHERE id=401 AND fail_reason LIKE '%Prior verdict: exec_failed: T1 rate%';")" = "1" ] \
    && pass "cleared seat keeps the pre-image in fail_reason too" || fail "pre-image lost from fail_reason"

# ── 6. the laundry-cycle brake ───────────────────────────────────────────────────────
echo "── phase 3: one-shot per gate version (the laundry-cycle brake) ──"
# Re-demote 401 under the SAME superseded gate — the exact shape of "re-run it until it
# passes". The unique index must refuse a second re-score.
psql_q "UPDATE live_strategies SET execution_status='exec_failed', fail_reason='$LEGACY_T1', execution_gate_version='pre-stamp:legacy-t1-rate' WHERE id=401;" >/dev/null
RC="$(run_tool relaunder --apply)"
[ "$RC" = "0" ] || fail "second apply exited $RC: $(tail -10 "$WORKDIR/relaunder.out")"
[ "$(summary_field relaunder applied)" = "0" ] \
    && pass "a seat re-demoted under the same gate is NOT re-opened again" \
    || fail "laundry cycle open: applied=$(summary_field relaunder applied)"
[ "$(summary_field relaunder skipped_one_shot)" = "1" ] \
    && pass "the refusal is recorded as skipped_one_shot" \
    || fail "skipped_one_shot=$(summary_field relaunder skipped_one_shot)"
[ "$(psql_q 'SELECT execution_status FROM live_strategies WHERE id=401;')" = "exec_failed" ] \
    && pass "401 stays demoted after the refused second re-score" || fail "401 was re-opened twice"
[ "$(psql_q 'SELECT count(*) FROM execution_verdict_rescore_audit;')" = "2" ] \
    && pass "no audit row written for the refused re-score" || fail "audit grew on a refusal"

# The brake is per GATE VERSION, not permanent: a NEW superseded gate re-opens the seat once.
psql_q "UPDATE live_strategies SET fail_reason='$LEGACY_PNL', execution_gate_version='pre-stamp:legacy-realized-pnl' WHERE id=401;" >/dev/null
RC="$(run_tool newgate --apply)"
[ "$(summary_field newgate applied)" = "1" ] \
    && pass "a DIFFERENT superseded gate earns one fresh re-score" \
    || fail "the brake is permanent, not per-gate: applied=$(summary_field newgate applied)"

# ── 7. --max-resets ──────────────────────────────────────────────────────────────────
echo "── phase 4: --max-resets bound ──"
psql_q "UPDATE live_strategies SET execution_status='exec_failed', fail_reason='exec_failed: T1 rate 0.500 below threshold 0.900', execution_gate_version='pre-stamp:legacy-t1-rate' WHERE id IN (402,403);" >/dev/null
psql_q "DELETE FROM execution_verdict_rescore_audit WHERE live_strategy_id IN (402,403);" >/dev/null
RC="$(run_tool bounded --apply --max-resets 1)"
[ "$(summary_field bounded applied)" = "1" ] \
    && pass "--max-resets bounds a single run" || fail "applied=$(summary_field bounded applied) under --max-resets 1"
[ "$(summary_field bounded skipped_budget)" = "1" ] \
    && pass "the bounded-out seat is reported, not silently dropped" \
    || fail "skipped_budget=$(summary_field bounded skipped_budget)"

# ── 7.5 the scorer's own stamp ───────────────────────────────────────────────────────
# The re-score path is only self-maintaining if execution_verify.py actually WRITES the
# gate version on every verdict it persists. That write is a hand-composed SET clause, so
# it is proved here against a real Postgres — a malformed clause or an unbound parameter
# would only ever surface at runtime, on the money-path scorer.
echo "── phase 4.5: execution_verify stamps the gate version ──"
# The committed schema fixture predates two columns _persist writes unconditionally
# (#1517 regime_buckets_seen, #1252 evidence_entry_model). Both exist in production
# (verified against ralph-live 2026-08-10, type text). Add them so the fixture can carry a
# real persist; this is a gap in the fixture, not in the code under test.
psql_q "ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS regime_buckets_seen TEXT;" >/dev/null
psql_q "ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS evidence_entry_model TEXT;" >/dev/null
STAMP_OUT="$(DSN="$DSN" python3 - "$REPO_ROOT" <<'PY' 2>&1
import sys
repo = sys.argv[1]
sys.path.insert(0, repo + "/scripts")
import os
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
import execution_verify as ev
from execution_gate_version import EXECUTION_GATE_VERSION

db = sessionmaker(bind=create_engine(os.environ["DSN"], future=True))()
ev._persist(db, 404, "exec_failed", "verifying", 0, 4, 1, 22, 3, 1, 2, -10.0,
            "defer: rescore stamp probe", False, None, None)
db.commit()
got = db.execute(text("SELECT execution_gate_version FROM live_strategies WHERE id=404")).scalar()
print("STAMPED" if got == EXECUTION_GATE_VERSION else f"WRONG:{got}")
db.close()
PY
)"
[ "$STAMP_OUT" = "STAMPED" ] \
    && pass "execution_verify._persist stamps the current gate version" \
    || fail "persist stamp: $STAMP_OUT"
# Restore 404 so the money-path assertions above remain the record of what this run proved.
psql_q "UPDATE live_strategies SET execution_status='exec_failed', fail_reason='$LEGACY_T1' WHERE id=404;" >/dev/null

# ── 8. pre-migration posture ─────────────────────────────────────────────────────────
echo "── phase 5: unmigrated database ──"
docker exec -i "$CONTAINER" psql -U ralph -d ralph -q \
    -c 'DROP TABLE execution_verdict_rescore_audit;' \
    -c 'ALTER TABLE live_strategies DROP COLUMN execution_gate_version;' >/dev/null 2>&1
RC="$(run_tool unmigrated)"
[ "$RC" = "0" ] \
    && pass "propose still runs against an unmigrated DB (prose classification)" \
    || fail "propose exited $RC on an unmigrated DB: $(tail -5 "$WORKDIR/unmigrated.out")"
grep -q 'execution_gate_version absent' "$WORKDIR/unmigrated.out" \
    && pass "the missing stamp is announced, not silently assumed" || fail "no unmigrated notice"
RC="$(run_tool unmigrated_apply --apply)"
[ "$RC" = "1" ] && grep -q 'REFUSED' "$WORKDIR/unmigrated_apply.out" \
    && pass "--apply REFUSES without the audit table (no untracked clears)" \
    || fail "--apply proceeded without an audit trail (rc=$RC)"

# The scorer runs on ralph-discovery/ralph-live independently of when this migration is
# applied. If the stamp were unconditional, a box on the new code and the old schema would
# fail EVERY verdict write — a money-path scorer outage caused by a reporting column. Prove
# the fallback: _persist must still succeed with the column absent.
NOSTAMP_OUT="$(DSN="$DSN" python3 - "$REPO_ROOT" <<'PY' 2>&1
import sys, os
sys.path.insert(0, sys.argv[1] + "/scripts")
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
import execution_verify as ev

db = sessionmaker(bind=create_engine(os.environ["DSN"], future=True))()
ev._persist(db, 404, "exec_failed", "verifying", 0, 3, 1, 19, 2, 1, 2, -5.0,
            "defer: unmigrated persist probe", False, None, None)
db.commit()
print(db.execute(text("SELECT fail_reason FROM live_strategies WHERE id=404")).scalar())
db.close()
PY
)"
[ "$NOSTAMP_OUT" = "defer: unmigrated persist probe" ] \
    && pass "_persist still writes verdicts when the gate-version column is absent" \
    || fail "unmigrated persist broke: $NOSTAMP_OUT"

# ── 9. the migration cannot be fooled into skipping the one-shot rule ─────────────────
# `CREATE UNIQUE INDEX IF NOT EXISTS` is a silent no-op when an index of that NAME already
# exists — including a NON-unique one. A name-only verification would pass while the
# laundry-cycle brake did not exist at all. Reproduce that exact shape and require a RAISE.
# (Cross-vendor review finding, PR #1550.)
echo "── phase 6: the one-shot verification checks the constraint, not the name ──"
# Rebuild the real objects (phase 5 dropped them), then degrade ONLY the index — the exact
# state a hand-repaired or half-applied database can be left in.
docker exec -i "$CONTAINER" psql -U ralph -d ralph -v ON_ERROR_STOP=1 -f /tmp/m.sql >/dev/null 2>&1
psql_q "DROP INDEX execution_verdict_rescore_audit_once_per_gate;" >/dev/null
psql_q "CREATE INDEX execution_verdict_rescore_audit_once_per_gate ON execution_verdict_rescore_audit (live_strategy_id, superseded_gate_version);" >/dev/null
[ "$(psql_q "SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid WHERE c.relname='execution_verdict_rescore_audit_once_per_gate' AND i.indisunique;")" = "0" ] \
    || fail "decoy setup did not actually remove uniqueness"
DECOY_OUT="$(docker exec -i "$CONTAINER" psql -U ralph -d ralph -v ON_ERROR_STOP=1 -f /tmp/m.sql 2>&1)"
echo "$DECOY_OUT" | grep -q 'no UNIQUE index' \
    && pass "a same-named NON-unique index is caught, not silently accepted" \
    || fail "migration accepted a decoy index: $(echo "$DECOY_OUT" | tail -3)"

echo
echo "── result: $PASS passed, $FAIL failed ──"
[ "$FAIL" -eq 0 ] || exit 1
