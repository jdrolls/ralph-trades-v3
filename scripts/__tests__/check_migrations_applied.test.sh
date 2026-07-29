#!/usr/bin/env bash
# issue #1303 — Hermetic coverage for migration function presence and deferred
# migration tripwires. Exercises the real checker; never touches PostgreSQL,
# ssh, Telegram, or a live host.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/check_migrations_applied.sh"
FIXTURE="$(mktemp -d)"
PASS=0
OUTPUT=""
STATUS=0

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
trap 'rm -rf "$FIXTURE"' EXIT

[[ -f "$SCRIPT" ]] || die "migration checker not found: $SCRIPT"

setup_fixture() {
    rm -rf "$FIXTURE"
    mkdir -p "$FIXTURE/scripts/migrations"
    cat > "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql" <<'SQL'
CREATE OR REPLACE FUNCTION demote_inherited_bench_strategy() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
CREATE FUNCTION healthy_helper() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
SQL
    : > "$FIXTURE/scripts/migrations/DEFERRED_MIGRATIONS.tsv"
    printf 'INHERITANCE_OPERATOR_AUTHORIZED = False\n' > "$FIXTURE/scripts/archetype_verify.py"
    printf 'demote_inherited_bench_strategy\nhealthy_helper\n' > "$FIXTURE/live-functions.txt"
}

run_check() {
    local live_command="$1"
    if OUTPUT="$(REPO_ROOT="$FIXTURE" MIGRATIONS_GLOB="$FIXTURE/scripts/migrate_*.sql" LEDGER="$FIXTURE/scripts/migrations/DEFERRED_MIGRATIONS.tsv" RALPH_LIVE_FUNCTIONS_CMD="$live_command" bash "$SCRIPT" 2>&1)"; then
        STATUS=0
    else
        STATUS=$?
    fi
}

setup_fixture
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" ]] || die "green baseline expected exit 0; got $STATUS: $OUTPUT"
ok "green baseline finds every declared function"

setup_fixture
printf 'healthy_helper\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"demote_inherited_bench_strategy"* ]] || die "missing mutation must exit 1 and name function: $OUTPUT"
ok "missing live function mutation fails loudly"

setup_fixture
printf 'healthy_helper\n' > "$FIXTURE/live-functions.txt"
printf 'migrate_2026-07-12_inherited_bench_demotion.sql\tdemote_inherited_bench_strategy\tpyconst:scripts/archetype_verify.py:INHERITANCE_OPERATOR_AUTHORIZED:False\topen\tholding fixture\n' > "$FIXTURE/scripts/migrations/DEFERRED_MIGRATIONS.tsv"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" && "$OUTPUT" == *"deferred (precondition holds)"* ]] || die "holding deferral must cover absence: $OUTPUT"
ok "holding deferral covers an absent function"

setup_fixture
printf 'healthy_helper\n' > "$FIXTURE/live-functions.txt"
printf 'INHERITANCE_OPERATOR_AUTHORIZED = True\n' > "$FIXTURE/scripts/archetype_verify.py"
printf 'migrate_2026-07-12_inherited_bench_demotion.sql\tdemote_inherited_bench_strategy\tpyconst:scripts/archetype_verify.py:INHERITANCE_OPERATOR_AUTHORIZED:False\topen\texpired fixture\n' > "$FIXTURE/scripts/migrations/DEFERRED_MIGRATIONS.tsv"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"DEFERRAL EXPIRED"* ]] || die "flipped precondition must expire deferral: $OUTPUT"
ok "flipped precondition trips the deferral ledger"

setup_fixture
printf 'INHERITANCE_OPERATOR_AUTHORIZED = True\n' > "$FIXTURE/scripts/archetype_verify.py"
printf 'migrate_2026-07-12_inherited_bench_demotion.sql\tdemote_inherited_bench_strategy\tpyconst:scripts/archetype_verify.py:INHERITANCE_OPERATOR_AUTHORIZED:False\topen\texpired fixture\n' > "$FIXTURE/scripts/migrations/DEFERRED_MIGRATIONS.tsv"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"DEFERRAL EXPIRED"* ]] || die "present function must not suppress expired deferral: $OUTPUT"
ok "expired deferral fires even when function is present"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
cat > "$FIXTURE/scripts/migrate_2026-07-13_temp.sql" <<'SQL'
CREATE OR REPLACE FUNCTION tmp_helper() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
DROP FUNCTION IF EXISTS tmp_helper();
SQL
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" && "$OUTPUT" == *"skipped same-file drop"* ]] || die "same-file create/drop must be skipped: $OUTPUT"
ok "same-file create then drop is not a false positive"

setup_fixture
run_check "true"
[[ "$STATUS" == "2" ]] || die "empty live list must fail closed with 2: $OUTPUT"
ok "empty live list fails closed"

setup_fixture
run_check "false"
[[ "$STATUS" == "2" ]] || die "failing live command must fail closed with 2: $OUTPUT"
ok "failing live command fails closed"

setup_fixture
printf 'migrate.sql\tdemote_inherited_bench_strategy\tvibes:whatever\topen\tunsupported\n' > "$FIXTURE/scripts/migrations/DEFERRED_MIGRATIONS.tsv"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "2" && "$OUTPUT" == *"unsupported deferral precondition"* ]] || die "unsupported precondition must fail closed: $OUTPUT"
ok "unsupported precondition fails closed"

setup_fixture
printf 'migrate.sql\tdemote_inherited_bench_strategy\tpyconst:scripts/archetype_verify.py:INHERITANCE_OPERATOR_AUTHORIZED:False\tmaybe\tbad status\n' > "$FIXTURE/scripts/migrations/DEFERRED_MIGRATIONS.tsv"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "2" && "$OUTPUT" == *"invalid ledger status"* ]] || die "malformed status must fail closed: $OUTPUT"
ok "malformed ledger status fails closed"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
printf 'CREATE OR REPLACE FUNCTION Public.Foo() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;\n' > "$FIXTURE/scripts/migrate_2026-07-14_mixed_case.sql"
printf 'foo\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" ]] || die "public prefix and mixed case must match live foo: $OUTPUT"
ok "public prefix and mixed-case declaration match"

echo "PASS ($PASS assertions)"
