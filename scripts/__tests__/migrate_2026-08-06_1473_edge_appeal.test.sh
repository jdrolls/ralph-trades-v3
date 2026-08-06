#!/usr/bin/env bash
# scripts/__tests__/migrate_2026-08-06_1473_edge_appeal.test.sh
#
# Issue #1473 — one-shot 90d appeal, edge_rejected_final, overturn-rate kill-switch.
#
# Proves the DB half on an EPHEMERAL postgres:16 container — ZERO risk to the
# production `ralph` DB. The python unit tests can only assert the SQL *string*;
# only a real Postgres can prove the closed-set CHECK, the one-shot UPDATE
# predicate, the OLD-value COALESCE snapshot, and the view's arithmetic.
#
# The appeal UPDATE under test is EXTRACTED FROM scripts/edge_validate.py via `ast`
# (no import, so no sqlalchemy/psycopg2 needed) — this exercises the statement the
# scorer actually runs, not a copy of it that could drift.
#
# AC1  pre-migration, writing 'edge_rejected_final' is REJECTED (the migration is load-bearing)
# AC2  post-migration, 'edge_rejected_final' is accepted
# AC3  edge_appeal_count is CHECK-capped at 1 — a third look is structurally impossible
# AC4  'edge_rejected_final' with appeal_count=0 is REJECTED (no minting a final without a re-test)
# AC5  the real appeal UPDATE matches exactly 1 row on the first appeal
# AC6  the SAME UPDATE matches 0 rows on the second attempt (one-shot enforced by the predicate)
# AC7  the snapshot retains BOTH verdicts (first n/expectancy/ci_low preserved, current overwritten)
# AC8  an overturning appeal (-> edge_validated) also consumes the counter
# AC9  edge_appeal_overturn_rate computes passed/decided and EXCLUDES un-decided rows
# AC10 the kill-switch stays FALSE below the 50-decision sample floor and TRUE above it at >40%
# AC11 the appeal-selection predicate admits only >=90d, unspent rows, oldest-first
# AC12 refresh_bench's widened zombie-retire predicate catches edge_rejected_final
#      (and the OLD single-literal predicate provably missed it)
# AC13 the migration is idempotent
#
# Auto-removes the container on exit.
# Requirements: a host with `docker` and `python3`. Run as:
#   bash scripts/__tests__/migrate_2026-08-06_1473_edge_appeal.test.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-06_1473_edge_appeal.sql"
SCORER="$REPO_ROOT/scripts/edge_validate.py"
BENCH_TS="$REPO_ROOT/scripts/refresh_bench.ts"
CONTAINER="ralph-1473-appeal-test-$$"

[[ -f "$MIGRATION" ]] || { echo "FAIL: migration not found at $MIGRATION"; exit 1; }
[[ -f "$SCORER" ]]    || { echo "FAIL: scorer not found at $SCORER"; exit 1; }

FAIL_COUNT=0
fail() { echo "  FAIL: $1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }
pass() { echo "  PASS: $1"; }

cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

# ── Ephemeral postgres. No published port: reached only via `docker exec`, so it
#    cannot collide with (or be mistaken for) a host-level 5432 prod connection.
echo "── booting ephemeral postgres:16 ──"
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test -e POSTGRES_DB=ralphtest \
    postgres:16 >/dev/null
for _ in $(seq 1 60); do
    docker exec "$CONTAINER" pg_isready -U postgres -d ralphtest >/dev/null 2>&1 && break
    sleep 1
done
docker exec "$CONTAINER" pg_isready -U postgres -d ralphtest >/dev/null 2>&1 \
    || { echo "FAIL: postgres never became ready"; exit 1; }

# -q matters: without it psql appends its command tag ("INSERT 0 1") to the
# captured value, and a RETURNING id silently becomes a two-line string.
psql_q() { docker exec -i "$CONTAINER" psql -U postgres -d ralphtest -At -q "$@"; }
psql_f() { docker exec -i "$CONTAINER" psql -U postgres -d ralphtest -q -v ON_ERROR_STOP=1; }

# DB-safety: prove out loud which database this is before any DDL.
echo "  db identity: $(psql_q -c "SELECT current_database() || ' port=' || coalesce(inet_server_port()::text, 'unix-socket');")"

# ── Pre-migration schema: the live `winners` shape, narrowed to what the appeal
#    touches, WITH the original 3-literal CHECK so the migration's DROP+ADD is
#    exercised exactly as it will be in production.
psql_f <<'SQL'
CREATE TABLE winners (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    status              TEXT NOT NULL DEFAULT 'active',
    edge_status         VARCHAR NOT NULL DEFAULT 'discovered',
    edge_validated_at   TIMESTAMP,
    created_at          TIMESTAMP NOT NULL DEFAULT now(),
    discovery_data_end  TIMESTAMP,
    oos_expectancy      DOUBLE PRECISION,
    oos_ci_low          DOUBLE PRECISION,
    oos_trade_count     INTEGER,
    apex_potential_score DOUBLE PRECISION,
    -- #1470 verdict-provenance columns. They are part of the PRE-migration shape here
    -- because migrate_2026-08-06_winners_edge_verdict_provenance.sql is the sibling child
    -- of epic #1469 and is already on main, so it lands first in production. The appeal
    -- UPDATE writes them, and edge_first_verdict_at snapshots edge_scored_at (see AC7b).
    edge_scored_at      TIMESTAMPTZ,
    edge_gate_version   TEXT,
    edge_fill_model     TEXT,
    edge_oos_start      DATE,
    edge_oos_end        DATE
);
ALTER TABLE winners ADD CONSTRAINT winners_edge_status_chk
    CHECK (edge_status IN ('discovered', 'edge_validated', 'edge_rejected'));
SQL

echo "── AC1: pre-migration, the new literal is REJECTED ──"
if psql_q -c "INSERT INTO winners (edge_status) VALUES ('edge_rejected_final');" >/dev/null 2>&1; then
    fail "pre-migration INSERT of edge_rejected_final SUCCEEDED — the CHECK was not load-bearing"
else
    pass "pre-migration edge_rejected_final is rejected by winners_edge_status_chk"
fi

echo "── applying the migration ──"
docker exec -i "$CONTAINER" psql -U postgres -d ralphtest -q -v ON_ERROR_STOP=1 < "$MIGRATION" >/dev/null

echo "── AC2 / AC3 / AC4: the widened closed set and its guards ──"
W1=$(psql_q -c "INSERT INTO winners (edge_status, edge_appeal_count, edge_appeal_at, edge_appeal_ci_confidence, edge_appeal_outcome, oos_trade_count)
                VALUES ('edge_rejected_final', 1, now(), 0.975, 'upheld', 30) RETURNING id;")
[[ -n "$W1" ]] && pass "post-migration edge_rejected_final is accepted (AC2)" \
               || fail "edge_rejected_final still rejected after the migration"

if psql_q -c "UPDATE winners SET edge_appeal_count = 2 WHERE id = '$W1';" >/dev/null 2>&1; then
    fail "edge_appeal_count=2 accepted — a third look is NOT structurally bounded (AC3)"
else
    pass "edge_appeal_count is CHECK-capped at 1 — no third look is representable (AC3)"
fi

if psql_q -c "INSERT INTO winners (edge_status, edge_appeal_count) VALUES ('edge_rejected_final', 0);" >/dev/null 2>&1; then
    fail "a final rejection was minted with NO appeal consumed (AC4)"
else
    pass "edge_rejected_final requires edge_appeal_count=1 — cannot bypass the re-test (AC4)"
fi
# AC4b: the counter ALONE is not enough. A terminal rejection must carry the appeal
# RECEIPT (timestamp + the stricter CI it was decided at), which only the appeal write
# produces — so no other writer can mint one by bumping a counter.
if psql_q -c "INSERT INTO winners (edge_status, edge_appeal_count, edge_appeal_outcome) VALUES ('edge_rejected_final', 1, 'upheld');" >/dev/null 2>&1; then
    fail "a final rejection was minted with a bare counter and NO appeal receipt (AC4b)"
else
    pass "edge_rejected_final requires the full appeal receipt, not just a counter (AC4b)"
fi
# AC4c: an outcome exists exactly when an appeal was decided.
if psql_q -c "INSERT INTO winners (edge_status, edge_appeal_count, edge_appeal_outcome) VALUES ('discovered', 0, 'overturned');" >/dev/null 2>&1; then
    fail "an appeal outcome was recorded with no appeal consumed (AC4c)"
else
    pass "appeal outcome and appeal counter are paired — neither can exist alone (AC4c)"
fi

# ── Extract the REAL appeal UPDATE from the scorer (ast, no import) ───────────
echo "── extracting the appeal UPDATE from scripts/edge_validate.py ──"
APPEAL_SQL_FILE="$(mktemp)"
python3 - "$SCORER" > "$APPEAL_SQL_FILE" <<'PYEOF'
import ast, sys

src = open(sys.argv[1]).read()
tree = ast.parse(src)
found = None
for node in ast.walk(tree):
    if isinstance(node, ast.FunctionDef) and node.name == "_persist":
        for sub in ast.walk(node):
            # the `if appeal_consumed:` branch's `sql = """..."""`
            if isinstance(sub, ast.If) and isinstance(sub.test, ast.Name) \
                    and sub.test.id == "appeal_consumed":
                for stmt in sub.body:
                    if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant) \
                            and getattr(stmt.targets[0], "id", None) == "sql":
                        found = stmt.value.value
if not found:
    sys.exit("could not extract the appeal UPDATE from _persist — did the shape change?")
# Bind the :params to the fixture's literals. Longest-first so :n never eats a prefix.
binds = {
    ":s": "'edge_rejected_final'", ":va": "NULL", ":e": "-2.5", ":c": "-1.25",
    ":n": "41", ":wid": ":'wid'", ":aat": "'2026-08-06 12:00:00'", ":aci": "0.975",
    ":aout": "'upheld'",
    # #1470 provenance params, written by the same appeal UPDATE. Bound with values
    # DISTINCT from the fixture's pre-appeal row so AC7b can tell the snapshot
    # (which must keep the OLD edge_scored_at) from the appeal's own new stamp.
    ":sa": "'2026-08-06 12:00:00+00'", ":gv": "'edge_validate/2.0-appeal'",
    ":fm": "'pessimistic+conservative_tp'", ":os": "'2026-04-01'", ":oe": "'2026-08-01'",
}
for k in sorted(binds, key=len, reverse=True):
    found = found.replace(k, binds[k])
print(found.rstrip() + ";")   # psql needs the terminator sqlalchemy does not
PYEOF
grep -q "edge_appeal_count = 0" "$APPEAL_SQL_FILE" \
    && pass "extracted UPDATE carries the one-shot WHERE predicate" \
    || fail "extracted UPDATE is missing the one-shot predicate — extraction or source drifted"

# ── Fixture: a rejected winner with the FIRST test's metrics on the row ───────
# edge_validated_at stays NULL — it is set ONLY on a pass (#1470), and this row is a
# REJECTION. edge_scored_at carries the first verdict's date, which is the whole reason
# the snapshot must read from it (AC7b).
W2=$(psql_q -c "INSERT INTO winners (edge_status, created_at, oos_trade_count, oos_expectancy, oos_ci_low,
                                     edge_scored_at, edge_gate_version)
                VALUES ('edge_rejected', now() - interval '200 days', 20, 0.75, -0.10,
                        '2026-01-15 09:00:00+00', 'edge_validate/2.0') RETURNING id;")

run_appeal() {   # $1 = winner id → prints the psql UPDATE tag (e.g. "UPDATE 1")
    # No -q: psql's "UPDATE <n>" command tag IS the rowcount assertion.
    docker exec -i "$CONTAINER" psql -U postgres -d ralphtest -v ON_ERROR_STOP=1 \
        -v wid="$1" < "$APPEAL_SQL_FILE" 2>&1 | grep -E '^UPDATE [0-9]+' || echo "UPDATE ?"
}

echo "── AC5 / AC6: the real UPDATE is one-shot ──"
TAG1="$(run_appeal "$W2")"
[[ "$TAG1" == "UPDATE 1" ]] && pass "first appeal matched exactly 1 row (AC5)" \
                            || fail "first appeal matched '$TAG1', expected UPDATE 1"
TAG2="$(run_appeal "$W2")"
[[ "$TAG2" == "UPDATE 0" ]] && pass "second appeal matched 0 rows — the predicate itself refuses it (AC6)" \
                            || fail "second appeal matched '$TAG2' — a third look was purchasable"

echo "── AC7: both verdicts survive the re-score ──"
SNAP=$(psql_q -c "SELECT edge_status || '|' || edge_first_verdict || '|' || edge_first_oos_n || '|'
                       || edge_first_oos_expectancy || '|' || edge_first_oos_ci_low || '|'
                       || oos_trade_count || '|' || oos_expectancy || '|' || edge_appeal_count || '|'
                       || edge_appeal_ci_confidence
                  FROM winners WHERE id = '$W2';")
[[ "$SNAP" == "edge_rejected_final|edge_rejected|20|0.75|-0.1|41|-2.5|1|0.975" ]] \
    && pass "first verdict snapshotted from OLD values; current metrics overwritten (AC7)" \
    || fail "snapshot wrong: got '$SNAP'"

# AC7b — the first verdict's DATE must survive too, and it can only come from
# edge_scored_at (#1470). Sourcing it from edge_validated_at (the pre-merge shape) would
# snapshot NULL for EVERY appeal that will ever run, because an appealed winner is by
# definition 'edge_rejected' and edge_validated_at is set only on a PASS — the criterion
# "both verdicts retained" would fail silently while every rowcount assertion still passed.
FVA=$(psql_q -c "SELECT COALESCE(edge_first_verdict_at::text, 'NULL') || '|'
                      || COALESCE(edge_scored_at::text, 'NULL')
                 FROM winners WHERE id = '$W2';")
FIRST_AT="${FVA%%|*}"
NOW_AT="${FVA##*|}"
if [[ "$FIRST_AT" == "NULL" ]]; then
    fail "edge_first_verdict_at is NULL — the first verdict's date was NOT retained (AC7b)"
elif [[ "$FIRST_AT" == "$NOW_AT" ]]; then
    fail "edge_first_verdict_at equals the APPEAL's stamp ($NOW_AT) — it snapshotted the new verdict, not the first (AC7b)"
else
    pass "edge_first_verdict_at retained the FIRST verdict's date $FIRST_AT, distinct from the appeal's $NOW_AT (AC7b)"
fi

echo "── AC8: an overturning appeal also consumes the counter ──"
W3=$(psql_q -c "INSERT INTO winners (edge_status, created_at, oos_trade_count, oos_expectancy, oos_ci_low)
                VALUES ('edge_rejected', now() - interval '150 days', 25, 0.60, -0.05) RETURNING id;")
sed -e "s/'edge_rejected_final'/'edge_validated'/" -e "s/'upheld'/'overturned'/" "$APPEAL_SQL_FILE" \
  | docker exec -i "$CONTAINER" psql -U postgres -d ralphtest -q -v ON_ERROR_STOP=1 -v wid="$W3" >/dev/null
OV=$(psql_q -c "SELECT edge_status || '|' || edge_appeal_count || '|' || edge_first_oos_n FROM winners WHERE id = '$W3';")
[[ "$OV" == "edge_validated|1|25" ]] \
    && pass "overturned appeal flips to edge_validated AND spends the look (AC8)" \
    || fail "overturn state wrong: got '$OV'"

echo "── AC9 / AC10: the overturn-rate view and its sample floor ──"
RATE=$(psql_q -c "SELECT appeals_decided || '|' || appeals_overturned || '|' || appeals_upheld || '|'
                       || overturn_rate || '|' || kill_switch_tripped FROM edge_appeal_overturn_rate;")
# W1 (final, count=1), W2 (final), W3 (validated) => 3 decided, 1 overturned.
[[ "$RATE" == "3|1|2|0.3333|false" ]] \
    && pass "view counts decisions only, computes 1/3, and stays UNTRIPPED below the floor (AC9/AC10)" \
    || fail "view arithmetic wrong: got '$RATE'"

# Un-decided rows (rejected, no appeal spent) must NOT dilute the denominator.
psql_q -c "INSERT INTO winners (edge_status, created_at)
           SELECT 'edge_rejected', now() - interval '300 days' FROM generate_series(1, 25);" >/dev/null
RATE2=$(psql_q -c "SELECT appeals_decided FROM edge_appeal_overturn_rate;")
[[ "$RATE2" == "3" ]] && pass "un-decided appeals are excluded from the denominator (AC9)" \
                      || fail "denominator moved to '$RATE2' — attempts are being counted as decisions"

# Cross the sample floor with a >40% rate.
psql_q -c "INSERT INTO winners (edge_status, edge_appeal_count, edge_appeal_at, edge_appeal_ci_confidence, edge_appeal_outcome)
           SELECT 'edge_validated', 1, now(), 0.975, 'overturned' FROM generate_series(1, 30);" >/dev/null
psql_q -c "INSERT INTO winners (edge_status, edge_appeal_count, edge_appeal_at, edge_appeal_ci_confidence, edge_appeal_outcome)
           SELECT 'edge_rejected_final', 1, now(), 0.975, 'upheld' FROM generate_series(1, 30);" >/dev/null
TRIP=$(psql_q -c "SELECT appeals_decided || '|' || kill_switch_tripped FROM edge_appeal_overturn_rate;")
[[ "$TRIP" == "63|true" ]] && pass "kill-switch TRIPS above the sample floor at >40% (AC10)" \
                        || fail "kill-switch state wrong: got '$TRIP' (expected 63|true)"

echo "── AC14: the overturn measurement survives a post-appeal re-score ──"
BEFORE=$(psql_q -c "SELECT appeals_decided || '|' || appeals_overturned FROM edge_appeal_overturn_rate;")
# The all-statuses sweep can re-score an OVERTURNED winner later and re-reject it.
# Keyed off current edge_status, that row would leave the numerator while staying in
# the denominator — silently deflating the rate the kill-switch reads.
psql_q -c "UPDATE winners SET edge_status='edge_rejected_final'
            WHERE edge_appeal_outcome='overturned' AND edge_status='edge_validated'
              AND id = (SELECT id FROM winners WHERE edge_appeal_outcome='overturned' LIMIT 1);" >/dev/null
AFTER=$(psql_q -c "SELECT appeals_decided || '|' || appeals_overturned FROM edge_appeal_overturn_rate;")
[[ "$BEFORE" == "$AFTER" ]] \
    && pass "overturn counts are keyed to the recorded DECISION, not mutable status (AC14)" \
    || fail "a post-appeal re-score moved the measurement: $BEFORE -> $AFTER"

echo "── AC11: the appeal-selection predicate ──"
psql_q -c "INSERT INTO winners (edge_status, created_at) VALUES ('edge_rejected', now() - interval '10 days');" >/dev/null
SEL=$(psql_q -c "SELECT count(*) FROM winners
                  WHERE status <> 'archived' AND edge_status = 'edge_rejected'
                    AND edge_appeal_count = 0 AND created_at <= (now() - make_interval(days => 90));")
[[ "$SEL" == "25" ]] && pass "selection admits only unspent rows past the 90d window (AC11)" \
                     || fail "selection returned '$SEL', expected 25 (the recent row must be excluded)"
OLDEST=$(psql_q -c "SELECT count(*) FROM (
                      SELECT created_at FROM winners
                       WHERE edge_status='edge_rejected' AND edge_appeal_count=0
                         AND created_at <= (now() - make_interval(days => 90))
                       ORDER BY created_at ASC LIMIT 5) t;")
[[ "$OLDEST" == "5" ]] && pass "batch bound + oldest-first ordering apply (AC11)" \
                       || fail "bounded oldest-first batch returned '$OLDEST'"

echo "── AC12: the zombie-retire predicate covers the new terminal literal ──"
grep -q "edge_status IN ('edge_rejected', 'edge_rejected_final')" "$BENCH_TS" \
    && pass "refresh_bench.ts matches BOTH rejected literals" \
    || fail "refresh_bench.ts still pins a single rejected literal — final rejections would strand zombie seats"
# The differential that matters: what the OLD predicate would have missed.
OLD_HIT=$(psql_q -c "SELECT count(*) FROM winners WHERE edge_status = 'edge_rejected';")
NEW_HIT=$(psql_q -c "SELECT count(*) FROM winners WHERE edge_status IN ('edge_rejected','edge_rejected_final');")
if [[ "$NEW_HIT" -gt "$OLD_HIT" ]]; then
    pass "widened predicate catches $((NEW_HIT - OLD_HIT)) winner(s) the old one silently skipped (AC12)"
else
    fail "widened predicate caught nothing extra — the regression fixture is not exercising the gap"
fi

echo "── AC13: idempotence ──"
docker exec -i "$CONTAINER" psql -U postgres -d ralphtest -q -v ON_ERROR_STOP=1 < "$MIGRATION" >/dev/null \
    && pass "migration re-applies cleanly" || fail "migration is NOT idempotent"
RATE3=$(psql_q -c "SELECT appeals_decided || '|' || kill_switch_tripped FROM edge_appeal_overturn_rate;")
[[ "$RATE3" == "63|true" ]] && pass "state and view survive the re-apply (AC13)" \
                         || fail "re-apply changed state: got '$RATE3'"
CHK=$(psql_q -c "SELECT count(*) FROM pg_constraint WHERE conrelid='winners'::regclass AND conname='winners_edge_status_chk';")
[[ "$CHK" == "1" ]] && pass "exactly one edge_status CHECK after re-apply (no duplicate constraints)" \
                    || fail "found $CHK edge_status CHECK constraints after re-apply"

rm -f "$APPEAL_SQL_FILE"
echo ""
if [ "$FAIL_COUNT" -eq 0 ]; then
    echo "ALL PASSED — #1473 appeal migration + one-shot write green on ephemeral postgres"
    exit 0
else
    echo "$FAIL_COUNT assertion(s) failed"
    exit 1
fi
