#!/usr/bin/env bash
# Behavioural regression test for issue #1496 — promotion-only verification guard.
#
# WHY THIS IS A CONTAINER TEST AND NOT A UNIT TEST:
#   The defect lives in a plpgsql BEFORE-trigger. Its failure mode — a routine
#   `UPDATE live_strategies SET daily_pnl = 0` raising and killing the caller — cannot be
#   expressed against a mock; it only exists when a real Postgres evaluates the real
#   trigger. On 2026-08-07 that exact UPDATE crash-looped ralph-live 485 times over ~9h.
#   So this test stands up an EPHEMERAL Postgres, reproduces the crash against the
#   PRE-FIX guard, applies the migration, and proves both directions:
#     (a) the housekeeping UPDATE that used to raise now succeeds, AND
#     (b) every promotion-shaped write the guard is supposed to block STILL raises.
#
#   (b) is the half that matters most. The fix NARROWS a money-path guard, and a narrowed
#   guard's new tests can only see the new intent — they cannot see protection silently
#   dropped. So `run_blocking_cases` executes the SAME six blocking cases TWICE: phase A
#   against the guard body captured from the schema fixture BEFORE the migration, phase B
#   after it. Both phases must block. Asserting only the post-fix result would show the
#   cases block *now*, not that the change preserved anything.
#
# DB-SAFETY: everything runs inside a container this script starts and removes. It never
# touches port 5432 on the host and never reaches ralph-live. The container is published on
# an explicit non-default port and every psql call goes through `docker exec`.
#
# Usage:  bash scripts/__tests__/ft_guard_promotion_only.test.sh
# Skips (exit 0) when docker is unavailable, so it is safe in CI images without it.

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-09_1496_guard_promotion_only.sql"
SCHEMA="$REPO_ROOT/engine/tests/fixtures/schema.sql"
CONTAINER="ft-guard-1496-test-$$"
HOST_PORT="${FT_GUARD_TEST_PORT:-55432}"

PASS=0
FAIL=0
pass() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
fail() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }

cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    echo "SKIP: docker unavailable — #1496 guard behaviour is unverified in this environment."
    exit 0
fi
[ -f "$MIGRATION" ] || { echo "FAIL: migration not found at $MIGRATION"; exit 1; }
[ -f "$SCHEMA" ]    || { echo "FAIL: schema fixture not found at $SCHEMA"; exit 1; }

psql_q()  { docker exec -i "$CONTAINER" psql -U ralph -d ralph -Atq -c "$1" 2>&1; }
# Returns 0 when the statement succeeded, 1 when Postgres raised. Output captured either way.
psql_try() { docker exec -i "$CONTAINER" psql -U ralph -d ralph -v ON_ERROR_STOP=1 -Atq -c "$1" 2>&1; }

echo "── booting ephemeral postgres (container=$CONTAINER port=$HOST_PORT) ──"
docker run -d --name "$CONTAINER" \
    -e POSTGRES_PASSWORD=t -e POSTGRES_USER=ralph -e POSTGRES_DB=ralph \
    -p "${HOST_PORT}:5432" postgres:16 >/dev/null || { echo "FAIL: could not start postgres"; exit 1; }

for _ in $(seq 1 60); do
    docker exec "$CONTAINER" pg_isready -U ralph -d ralph >/dev/null 2>&1 && break
    sleep 2
done
docker exec "$CONTAINER" pg_isready -U ralph -d ralph >/dev/null 2>&1 \
    || { echo "FAIL: postgres never became ready"; exit 1; }

# DB-Safety rule 2 verbatim: database AND port, echoed into the transcript.
echo "  target database: $(psql_q 'SELECT current_database(), inet_server_port();') (ephemeral container — NOT prod)"

docker cp "$SCHEMA" "$CONTAINER:/tmp/schema.sql" >/dev/null
docker exec "$CONTAINER" psql -U ralph -d ralph -q -f /tmp/schema.sql >/tmp/ft1496-schema.log 2>&1
SCHEMA_ERRS=$(grep -c '^ERROR' /tmp/ft1496-schema.log || true)
[ "$SCHEMA_ERRS" -eq 0 ] && pass "schema fixture loaded cleanly" \
                         || fail "schema fixture produced $SCHEMA_ERRS error(s) — see /tmp/ft1496-schema.log"

# ── Fixtures: reproduce the 2026-08-07 shape exactly. ────────────────────────
# invariant_enforced=TRUE (the state prod was in when it crash-looped), one live+enabled
# execution_verified seat whose winner has since been demoted to edge_rejected.
psql_q "INSERT INTO ft_pipeline_config (id, invariant_enforced) VALUES (TRUE, TRUE)
        ON CONFLICT (id) DO UPDATE SET invariant_enforced = TRUE;" >/dev/null
psql_q "INSERT INTO winners (id, name, edge_status)
        VALUES ('11111111-1111-1111-1111-111111111111', 'Demoted Seat-1496', 'edge_rejected'),
               ('22222222-2222-2222-2222-222222222222', 'Good Seat-1496',    'edge_validated');" >/dev/null
# live_strategies.sim_account_id is FK-constrained, so the seats need real sim accounts.
psql_q "INSERT INTO sim_accounts (id, name, tradovate_account_id)
        VALUES (1, 'SimRalph-1496-a', 'TV1496A'), (2, 'SimRalph-1496-b', 'TV1496B'),
               (3, 'SimRalph-1496-c', 'TV1496C'), (4, 'SimRalph-1496-d', 'TV1496D')
        ON CONFLICT (id) DO NOTHING;" >/dev/null
# The guard is a BEFORE trigger, so seed the seat with the guard temporarily disabled —
# otherwise the fixture INSERT itself is a promotion onto a demoted winner and is (correctly) blocked.
psql_q "ALTER TABLE live_strategies DISABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
psql_q "INSERT INTO live_strategies (id, winner_id, sim_account_id, role, is_enabled, execution_status, execution_verified_at)
        VALUES (544, '11111111-1111-1111-1111-111111111111', 1, 'live', TRUE, 'execution_verified', NOW());" >/dev/null
psql_q "ALTER TABLE live_strategies ENABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null

# Snapshot the PRE-fix guard body straight out of the freshly-loaded schema, so the
# differential's phase A restores the real pre-change function rather than a hand-copy that
# could drift from it.
docker exec "$CONTAINER" psql -U ralph -d ralph -Atq \
    -c "SELECT pg_get_functiondef('live_strategies_verification_guard_fn()'::regprocedure) || ';'" \
    > /tmp/ft1496-guard-prefix.sql 2>/dev/null
docker cp /tmp/ft1496-guard-prefix.sql "$CONTAINER:/tmp/schema-guard-only.sql" >/dev/null
grep -q 'live_strategies_verification_guard_fn' /tmp/ft1496-guard-prefix.sql \
    && pass "captured the pre-fix guard body for the differential" \
    || fail "could not capture the pre-fix guard body — the differential would be a replay"

SEEDED=$(psql_q "SELECT count(*) FROM live_strategies WHERE id = 544;")
[ "$SEEDED" = "1" ] && pass "fixture seat 544 seeded (live+enabled, execution_verified, demoted winner)" \
                    || fail "fixture seat not seeded (got '$SEEDED')"

# ── CASE 1 (PRE-FIX): reproduce the crash. ───────────────────────────────────
echo "── CASE 1: pre-fix guard — reproduce the risk_daily_reset crash ──"
OUT=$(psql_try "UPDATE live_strategies SET daily_pnl = 0 WHERE id = 544;")
if echo "$OUT" | grep -q 'requires its winner edge_validated'; then
    pass "pre-fix guard RAISEs on the routine daily_pnl reset (the #1496 crash reproduced)"
else
    fail "pre-fix guard did NOT raise on daily_pnl reset — cannot claim the fix changed anything. Got: $OUT"
fi

# ── Apply the migration under test. ──────────────────────────────────────────
echo "── applying migrate_2026-08-09_1496_guard_promotion_only.sql ──"
docker cp "$MIGRATION" "$CONTAINER:/tmp/mig.sql" >/dev/null
MIG_OUT=$(docker exec "$CONTAINER" psql -U ralph -d ralph -v ON_ERROR_STOP=1 -f /tmp/mig.sql 2>&1)
MIG_RC=$?
if [ "$MIG_RC" -eq 0 ]; then
    pass "migration applied cleanly (exit 0)"
else
    fail "migration FAILED to apply (exit $MIG_RC): $MIG_OUT"
    echo "$MIG_OUT"
fi
echo "$MIG_OUT" | grep -q '#1496 promotion-only guard OK' \
    && pass "migration self-verification block RAISEd its OK notice" \
    || fail "migration self-verification notice missing"
[ "$(psql_q 'SELECT invariant_enforced FROM ft_pipeline_config WHERE id = TRUE;')" = "t" ] \
    && pass "invariant_enforced re-armed to TRUE by the migration (#1496 AC5)" \
    || fail "invariant_enforced was not re-armed"

# ── CASE 2 (POST-FIX): the housekeeping UPDATE must now succeed. ─────────────
echo "── CASE 2: post-fix — housekeeping UPDATE on a demoted-but-live seat ──"
OUT=$(psql_try "UPDATE live_strategies SET daily_pnl = 0 WHERE id = 544;")
if [ $? -eq 0 ] && ! echo "$OUT" | grep -qi 'ERROR'; then
    pass "risk_daily_reset UPDATE now succeeds — a demotion no longer crash-loops the executor"
else
    fail "housekeeping UPDATE still raises after the fix: $OUT"
fi

# A second housekeeping shape: any other non-identity, non-status column.
OUT=$(psql_try "UPDATE live_strategies SET historical_pnl = historical_pnl + 1 WHERE id = 544;")
[ $? -eq 0 ] && pass "second housekeeping column UPDATE also passes" \
             || fail "non-daily_pnl housekeeping UPDATE still raises: $OUT"

# ── CASE 3: observability replaces the enforcement that was removed. ─────────
echo "── CASE 3: ft_live_seats_unvalidated_winner surfaces the demoted seat ──"
[ "$(psql_q "SELECT count(*) FROM ft_live_seats_unvalidated_winner WHERE live_strategy_id = 544;")" = "1" ] \
    && pass "demoted-but-live seat 544 is visible in the detection view" \
    || fail "detection view does NOT surface seat 544 — the removed enforcement has no replacement"
[ "$(psql_q "SELECT failing_invariant FROM ft_live_seats_unvalidated_winner WHERE live_strategy_id = 544;")" \
    = "winner_not_edge_validated" ] \
    && pass "detection view classifies the failure as winner_not_edge_validated" \
    || fail "detection view mis-classified the failing invariant"


# ── DIFFERENTIAL: everything that BLOCKED before must STILL block. ───────────
# The half a "does the fix work?" test cannot see. A narrowed guard's new tests only
# express the new intent; they are blind to protection silently dropped. So the same
# blocking cases are executed TWICE — once against the PRE-fix guard and once against the
# POST-fix guard — and both runs must block. Asserting only the post-fix result would prove
# the cases block *now*, not that the change preserved anything (#1496 review, MINOR).
#
# $1 = phase label, $2 = id offset so the two phases never collide on a primary key.
run_blocking_cases() {
    local phase="$1" off="$2" out

    # 1. Re-enable of a disabled seat onto a demoted winner (is_enabled false -> true).
    psql_q "ALTER TABLE live_strategies DISABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
    psql_q "UPDATE live_strategies SET is_enabled = FALSE WHERE id = 544;" >/dev/null
    psql_q "ALTER TABLE live_strategies ENABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
    out=$(psql_try "UPDATE live_strategies SET is_enabled = TRUE WHERE id = 544;")
    echo "$out" | grep -q 'requires its winner edge_validated' \
        && pass "[$phase] re-enable onto a demoted winner is BLOCKED" \
        || fail "[$phase] re-enable onto a demoted winner was ALLOWED. Got: $out"
    psql_q "ALTER TABLE live_strategies DISABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
    psql_q "UPDATE live_strategies SET is_enabled = TRUE WHERE id = 544;" >/dev/null
    psql_q "ALTER TABLE live_strategies ENABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null

    # 2. Fresh INSERT of a live+enabled seat onto a demoted winner.
    out=$(psql_try "INSERT INTO live_strategies (id, winner_id, sim_account_id, role, is_enabled, execution_status, execution_verified_at)
                    VALUES ($((off + 1)), '11111111-1111-1111-1111-111111111111', 2, 'live', TRUE, 'execution_verified', NOW());")
    echo "$out" | grep -q 'requires its winner edge_validated' \
        && pass "[$phase] fresh INSERT onto a demoted winner is BLOCKED" \
        || fail "[$phase] fresh INSERT onto a demoted winner was ALLOWED. Got: $out"

    # 3. Identity swap on a live seat (winner_id change) — the #520/#641 identity pin.
    out=$(psql_try "UPDATE live_strategies SET winner_id = '22222222-2222-2222-2222-222222222222' WHERE id = 544;")
    echo "$out" | grep -q 'identity pin (#520)' \
        && pass "[$phase] winner swap on an execution_verified live seat is BLOCKED (identity pin)" \
        || fail "[$phase] winner swap was ALLOWED — identity pin not firing. Got: $out"

    # 4. execution_status transition into a non-verified tier while live+enabled.
    out=$(psql_try "UPDATE live_strategies SET execution_status = 'verifying' WHERE id = 544;")
    echo "$out" | grep -q 'requires execution_status=execution_verified' \
        && pass "[$phase] moving a live+enabled seat off execution_verified is BLOCKED" \
        || fail "[$phase] status transition on a live+enabled seat was ALLOWED. Got: $out"

    # 5. HOUSEKEEPING on a live+enabled seat parked OUTSIDE a live-legal tier.
    #    This is the case the cross-vendor review caught (MAJOR): gating the whole
    #    cross-product block on v_promotion would have let a seat sitting in 'quarantined'
    #    keep taking bookkeeping writes forever. Unlike a demotion, that state cannot be
    #    produced by a nightly job — it is structural — so the ELSE branch stays ungated.
    psql_q "ALTER TABLE live_strategies DISABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
    psql_q "UPDATE live_strategies SET execution_status = 'quarantined' WHERE id = 544;" >/dev/null
    psql_q "ALTER TABLE live_strategies ENABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
    out=$(psql_try "UPDATE live_strategies SET daily_pnl = 0 WHERE id = 544;")
    echo "$out" | grep -q 'requires execution_status=execution_verified' \
        && pass "[$phase] housekeeping on a live+enabled NON-verified seat is BLOCKED" \
        || fail "[$phase] housekeeping on a live+enabled quarantined seat was ALLOWED. Got: $out"
    psql_q "ALTER TABLE live_strategies DISABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
    psql_q "UPDATE live_strategies SET execution_status = 'execution_verified', execution_verified_at = NOW() WHERE id = 544;" >/dev/null
    psql_q "ALTER TABLE live_strategies ENABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null

    # 6. A validated winner must remain promotable — the guard must not block real work.
    out=$(psql_try "INSERT INTO live_strategies (id, winner_id, sim_account_id, role, is_enabled, execution_status, execution_verified_at)
                    VALUES ($((off + 2)), '22222222-2222-2222-2222-222222222222', $((off == 9000 ? 3 : 4)), 'live', TRUE, 'execution_verified', NOW());")
    if [ $? -eq 0 ]; then
        pass "[$phase] promotion onto an edge_validated winner SUCCEEDS (no false positive)"
        psql_q "ALTER TABLE live_strategies DISABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
        psql_q "DELETE FROM live_strategies WHERE id = $((off + 2));" >/dev/null
        psql_q "ALTER TABLE live_strategies ENABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
    else
        fail "[$phase] a legitimate promotion was blocked: $out"
    fi
}

echo "── DIFFERENTIAL phase A: the SAME cases against the PRE-fix guard ──"
# Re-run against the original guard by reloading it from the schema fixture, so phase A is a
# genuine pre-change measurement rather than a replay of the post-change function.
docker exec "$CONTAINER" psql -U ralph -d ralph -q -f /tmp/schema-guard-only.sql >/dev/null 2>&1
run_blocking_cases "PRE-fix" 9000

echo "── DIFFERENTIAL phase B: the SAME cases against the POST-fix guard ──"
docker exec "$CONTAINER" psql -U ralph -d ralph -q -v ON_ERROR_STOP=1 -f /tmp/mig.sql >/dev/null 2>&1
run_blocking_cases "POST-fix" 9100

# ── The migration must REFUSE to re-arm when the trigger is not actually enforcing. ──
# Cross-vendor review MAJOR: a name-only trigger probe would treat a DISABLEd trigger as
# installed and arm invariant_enforced with nothing guarding writes.
echo "── CASE: migration refuses to arm a guard that is not enforcing ──"
psql_q "ALTER TABLE live_strategies DISABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
psql_q "UPDATE ft_pipeline_config SET invariant_enforced = FALSE WHERE id = TRUE;" >/dev/null
docker exec "$CONTAINER" psql -U ralph -d ralph -v ON_ERROR_STOP=1 -f /tmp/mig.sql >/dev/null 2>&1
if [ "$(psql_q 'SELECT tgenabled FROM pg_trigger WHERE tgname = $$trg_live_strategies_verification_guard$$ AND NOT tgisinternal;')" = "O" ]; then
    pass "migration re-created the DISABLEd trigger instead of trusting its name"
else
    fail "migration left the guard trigger disabled while arming the invariant"
fi
[ "$(psql_q 'SELECT invariant_enforced FROM ft_pipeline_config WHERE id = TRUE;')" = "t" ] \
    && pass "invariant re-armed only after the trigger was proven to enforce" \
    || fail "invariant not re-armed after the trigger was repaired"

# ── ENABLE REPLICA is not "enabled" for production writes. ──
# Cross-vendor review round 2, MAJOR: tgenabled='R' fires ONLY when
# session_replication_role='replica', never for the executor's ordinary origin-mode writes.
# A probe that accepted 'R' would arm invariant_enforced over a guard that never runs.
echo "── CASE: an ENABLE REPLICA trigger is treated as NOT enforcing ──"
psql_q "ALTER TABLE live_strategies ENABLE REPLICA TRIGGER trg_live_strategies_verification_guard;" >/dev/null
[ "$(psql_q 'SELECT tgenabled FROM pg_trigger WHERE tgname = $$trg_live_strategies_verification_guard$$ AND NOT tgisinternal;')" = "R" ] \
    && pass "fixture put the guard trigger into ENABLE REPLICA mode" \
    || fail "could not set the trigger to ENABLE REPLICA — the case would pass vacuously"
psql_q "UPDATE ft_pipeline_config SET invariant_enforced = FALSE WHERE id = TRUE;" >/dev/null
docker exec "$CONTAINER" psql -U ralph -d ralph -v ON_ERROR_STOP=1 -f /tmp/mig.sql >/dev/null 2>&1
[ "$(psql_q 'SELECT tgenabled FROM pg_trigger WHERE tgname = $$trg_live_strategies_verification_guard$$ AND NOT tgisinternal;')" = "O" ] \
    && pass "migration recreated the REPLICA-only trigger as origin-enabled" \
    || fail "migration accepted an ENABLE REPLICA trigger — the guard would not run on production writes"
# And the guard must actually fire again afterwards.
OUT=$(psql_try "INSERT INTO live_strategies (id, winner_id, sim_account_id, role, is_enabled, execution_status, execution_verified_at)
                VALUES (9300, '11111111-1111-1111-1111-111111111111', 2, 'live', TRUE, 'execution_verified', NOW());")
echo "$OUT" | grep -q 'requires its winner edge_validated' \
    && pass "the repaired trigger enforces on an ordinary origin-mode INSERT" \
    || fail "guard did not fire after repair — invariant armed over a dead trigger. Got: $OUT"

# ── The migration must REFUSE to re-arm with a seat outside a live-legal tier. ──
echo "── CASE: migration refuses to arm over an illegal-tier live seat ──"
psql_q "ALTER TABLE live_strategies DISABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
psql_q "UPDATE live_strategies SET execution_status = 'quarantined' WHERE id = 544;" >/dev/null
psql_q "UPDATE ft_pipeline_config SET invariant_enforced = FALSE WHERE id = TRUE;" >/dev/null
psql_q "ALTER TABLE live_strategies ENABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
MIG2=$(docker exec "$CONTAINER" psql -U ralph -d ralph -v ON_ERROR_STOP=1 -f /tmp/mig.sql 2>&1)
echo "$MIG2" | grep -q 'REFUSING TO RE-ARM' \
    && pass "migration refuses to re-arm over a live seat in an illegal tier" \
    || fail "migration armed the invariant over an illegal-tier live seat: $MIG2"
[ "$(psql_q 'SELECT invariant_enforced FROM ft_pipeline_config WHERE id = TRUE;')" = "f" ] \
    && pass "the refused re-arm rolled back (invariant still FALSE)" \
    || fail "invariant was armed despite the refusal — the transaction did not roll back"

# ── The detection view must not lose a seat whose winner row is missing. ──
echo "── CASE: detection view surfaces a missing-winner seat (LEFT JOIN) ──"
psql_q "ALTER TABLE live_strategies DISABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
psql_q "UPDATE live_strategies SET execution_status = 'execution_verified', execution_verified_at = NOW() WHERE id = 544;" >/dev/null
psql_q "ALTER TABLE live_strategies ENABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
psql_q "ALTER TABLE live_strategies DROP CONSTRAINT IF EXISTS live_strategies_winner_id_fkey;" >/dev/null
psql_q "ALTER TABLE live_strategies DISABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
psql_q "UPDATE live_strategies SET winner_id = '44444444-4444-4444-4444-444444444444' WHERE id = 544;" >/dev/null
psql_q "ALTER TABLE live_strategies ENABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null
[ "$(psql_q "SELECT failing_invariant FROM ft_live_seats_unvalidated_winner WHERE live_strategy_id = 544;")" \
    = "winner_row_missing" ] \
    && pass "seat with a missing winner row is surfaced as winner_row_missing" \
    || fail "detection view dropped the missing-winner seat (inner-join fail-open)"

echo
echo "── #1496 guard behaviour: $PASS passed, $FAIL failed ──"
if [ "$FAIL" -gt 0 ]; then
    echo "SOME FAILED — do NOT merge the promotion-only guard change."
    exit 1
fi
echo "ALL PASSED — promotion-only guard verified against a real Postgres."
