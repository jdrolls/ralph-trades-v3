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
    mkdir -p "$FIXTURE/scripts/migrations" "$FIXTURE/engine/migrations"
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
    local migrations_glob="${2:-$FIXTURE/scripts/migrate_*.sql}"
    local objects_command="${3:-__unset__}"
    local undeclared_ledger="${4:-$FIXTURE/scripts/migrations/UNDECLARED_LIVE_OBJECTS.tsv}"
    if [[ "$objects_command" == "__unset__" ]]; then
        if OUTPUT="$(REPO_ROOT="$FIXTURE" MIGRATIONS_GLOB="$migrations_glob" LEDGER="$FIXTURE/scripts/migrations/DEFERRED_MIGRATIONS.tsv" UNDECLARED_LEDGER="$undeclared_ledger" RALPH_LIVE_FUNCTIONS_CMD="$live_command" bash "$SCRIPT" 2>&1)"; then
            STATUS=0
        else
            STATUS=$?
        fi
    elif OUTPUT="$(REPO_ROOT="$FIXTURE" MIGRATIONS_GLOB="$migrations_glob" LEDGER="$FIXTURE/scripts/migrations/DEFERRED_MIGRATIONS.tsv" UNDECLARED_LEDGER="$undeclared_ledger" RALPH_LIVE_FUNCTIONS_CMD="$live_command" RALPH_LIVE_OBJECTS_CMD="$objects_command" bash "$SCRIPT" 2>&1)"; then
        STATUS=0
    else
        STATUS=$?
    fi
}

setup_fixture
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" ]] || die "green baseline expected exit 0; got $STATUS: $OUTPUT"
ok "green baseline finds every declared function"

[[ "$OUTPUT" == *"undeclared-object audit: skipped (RALPH_LIVE_FUNCTIONS_CMD overridden without RALPH_LIVE_OBJECTS_CMD)"* ]] \
    || die "stubbed forward command must skip inverse audit without changing exit: $OUTPUT"
ok "stubbed forward command skips inverse audit hermetically"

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

setup_fixture
empty_glob="$FIXTURE/scripts/definitely_no_match_*.sql"
run_check "cat $FIXTURE/live-functions.txt" "$empty_glob"
[[ "$STATUS" == "2" && "$OUTPUT" == *"no migration files matched glob"* && "$OUTPUT" == *"$empty_glob"* ]] || die "empty glob must fail closed with 2 and name the glob (reproduced reviewer finding): $OUTPUT"
ok "empty glob fails closed (reproduced reviewer finding)"

setup_fixture
printf '%s\n' '-- migration intentionally declares no functions' > "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "2" && "$OUTPUT" == *"no function declarations extracted from migration glob"* ]] || die "glob with no declarations must fail closed with 2: $OUTPUT"
ok "matched migration files with no function declarations fail closed"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
cat > "$FIXTURE/scripts/migrate_2026-07-15_winner_name.sql" <<'SQL'
CREATE OR REPLACE FUNCTION generate_winner_name() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
DROP FUNCTION IF EXISTS generate_winner_name();
SQL
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" && "$OUTPUT" == *"skipped same-file drop"* ]] || die "drop after create must remain suppressed: $OUTPUT"
ok "drop after create is suppressed"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
cat > "$FIXTURE/scripts/migrate_2026-07-16_drop_then_recreate.sql" <<'SQL'
DROP FUNCTION IF EXISTS foo();
CREATE OR REPLACE FUNCTION foo() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
SQL
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"foo"* ]] || die "drop before create must not suppress missing foo: $OUTPUT"
ok "drop before create is checked"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
cat > "$FIXTURE/scripts/migrate_2026-07-17_drop_comment.sql" <<'SQL'
CREATE OR REPLACE FUNCTION foo() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
-- we used to DROP FUNCTION foo() here
SQL
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"foo"* ]] || die "DROP FUNCTION text in a later comment must not suppress missing foo: $OUTPUT"
ok "later DROP FUNCTION comment does not suppress a persistent function"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
cat > "$FIXTURE/scripts/migrate_2026-07-18_drop_in_body.sql" <<'SQL'
CREATE OR REPLACE FUNCTION foo() RETURNS void AS $$
BEGIN
    PERFORM 'DROP FUNCTION foo()';
END;
$$ LANGUAGE plpgsql;
SQL
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"foo"* ]] || die "DROP FUNCTION text inside a dollar-quoted body must not suppress missing foo: $OUTPUT"
ok "dollar-quoted DROP FUNCTION text does not suppress a persistent function"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
cat > "$FIXTURE/scripts/migrate_2026-07-19_real_drop.sql" <<'SQL'
CREATE OR REPLACE FUNCTION foo() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
DROP FUNCTION IF EXISTS foo();
SQL
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" && "$OUTPUT" == *"skipped same-file drop"* ]] || die "statement-start DROP FUNCTION IF EXISTS after create must suppress foo: $OUTPUT"
ok "real statement-start create then drop remains suppressed"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
cat > "$FIXTURE/scripts/migrate_2026-07-20_drop_block_comment.sql" <<'SQL'
CREATE OR REPLACE FUNCTION foo() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
/*
DROP FUNCTION foo();
*/
SQL
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"MISSING IN PROD: foo"* ]] || die "DROP FUNCTION text in a later block comment must not suppress missing foo: $OUTPUT"
ok "later multiline block-comment DROP FUNCTION does not suppress a persistent function"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
cat > "$FIXTURE/scripts/migrate_2026-07-21_drop_single_line_block_comment.sql" <<'SQL'
CREATE OR REPLACE FUNCTION foo() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
/* DROP FUNCTION foo(); */
SQL
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"MISSING IN PROD: foo"* ]] || die "DROP FUNCTION text in a single-line block comment must not suppress missing foo: $OUTPUT"
ok "single-line block-comment DROP FUNCTION does not suppress a persistent function"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
cat > "$FIXTURE/scripts/migrate_2026-07-22_real_drop_after_block_comment.sql" <<'SQL'
CREATE OR REPLACE FUNCTION foo() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
/* unrelated note */
DROP FUNCTION IF EXISTS foo();
SQL
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" && "$OUTPUT" == *"skipped same-file drop"* ]] || die "real DROP after a block comment must suppress foo: $OUTPUT"
ok "real DROP after block comment remains suppressed"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
printf 'CREATE OR REPLACE FUNCTION "foo"() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;\n' > "$FIXTURE/scripts/migrate_2026-07-23_quoted_function.sql"
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"MISSING IN PROD: foo"* && "$OUTPUT" != *'MISSING IN PROD: "foo"'* ]] || die "quoted function declaration must fail loudly without quotes in its name: $OUTPUT"
ok "quoted function identifier is extracted without quotes"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
printf 'CREATE FUNCTION public."foo"() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;\n' > "$FIXTURE/scripts/migrate_2026-07-24_schema_quoted_function.sql"
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"MISSING IN PROD: foo"* ]] || die "schema-qualified quoted function declaration must be extracted: $OUTPUT"
ok "schema-qualified quoted function identifier is extracted"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
cat > "$FIXTURE/scripts/migrate_2026-07-25_quoted_drop.sql" <<'SQL'
CREATE FUNCTION "foo"() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
DROP FUNCTION IF EXISTS "foo"();
SQL
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" && "$OUTPUT" == *"skipped same-file drop"* ]] || die "quoted DROP FUNCTION after quoted CREATE must suppress foo: $OUTPUT"
ok "quoted DROP suppresses quoted CREATE"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
printf 'CREATE FUNCTION "Foo"() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;\n' > "$FIXTURE/scripts/migrate_2026-07-31_quoted_case_sensitive.sql"
printf 'foo\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"MISSING IN PROD: Foo"* && "$OUTPUT" != *'MISSING IN PROD: "Foo"'* ]] || die "quoted Foo must not silently match lowercase foo: $OUTPUT"
ok "quoted declaration is case-sensitive and fails loudly"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
printf 'CREATE FUNCTION "Foo"() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;\n' > "$FIXTURE/scripts/migrate_2026-08-01_quoted_exact_case.sql"
printf 'Foo\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" ]] || die "quoted Foo must match an exact-case live name: $OUTPUT"
ok "quoted declaration matches its exact-case live function"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
printf 'CREATE OR REPLACE FUNCTION MyFunc() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;\n' > "$FIXTURE/scripts/migrate_2026-08-02_unquoted_fold.sql"
printf 'myfunc\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" ]] || die "unquoted MyFunc must fold to lowercase: $OUTPUT"
ok "unquoted declaration still folds"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
printf 'CREATE FUNCTION MyFunc() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;\n' > "$FIXTURE/scripts/migrate_2026-08-03_unquoted_case_mismatch.sql"
printf 'MyFunc\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"MISSING IN PROD: myfunc"* ]] || die "unquoted MyFunc must not match case-preserved live MyFunc: $OUTPUT"
ok "unquoted declaration does not match a differently-cased live entry"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
cat > "$FIXTURE/scripts/migrate_2026-08-04_quoted_drop_case.sql" <<'SQL'
CREATE FUNCTION "Foo"() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
DROP FUNCTION IF EXISTS "foo"();
SQL
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"MISSING IN PROD: Foo"* && "$OUTPUT" != *"skipped same-file drop"* ]] || die "quoted lowercase DROP must not suppress quoted Foo CREATE: $OUTPUT"
ok "quoted DROP suppresses only the same-case quoted CREATE"

setup_fixture
cat > "$FIXTURE/scripts/migrate_2026-07-26_split_declaration.sql" <<'SQL'
CREATE OR REPLACE
FUNCTION foo() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
SQL
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
printf 'foo\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "2" && "$OUTPUT" == *"migrate_2026-07-26_split_declaration.sql:1"* && "$OUTPUT" == *"declaration spans lines"* ]] || die "split CREATE OR REPLACE FUNCTION must fail closed: $OUTPUT"
ok "split CREATE OR REPLACE FUNCTION declaration fails closed"

setup_fixture
cat > "$FIXTURE/scripts/migrate_2026-07-27_bare_split_declaration.sql" <<'SQL'
CREATE
FUNCTION foo() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
SQL
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
printf 'foo\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "2" && "$OUTPUT" == *"migrate_2026-07-27_bare_split_declaration.sql:1"* && "$OUTPUT" == *"declaration spans lines"* ]] || die "split bare CREATE FUNCTION must fail closed: $OUTPUT"
ok "split bare CREATE FUNCTION declaration fails closed"

setup_fixture
cat >> "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql" <<'SQL'
-- historically this was CREATE OR REPLACE
FUNCTION historical_helper() RETURNS void;
SQL
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" ]] || die "split declaration text in a line comment must not fail closed: $OUTPUT"
ok "split declaration text in a line comment does not trigger the detector"

setup_fixture
cat >> "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql" <<'SQL'
CREATE OR REPLACE FUNCTION body_example() RETURNS void AS $body$
CREATE OR REPLACE
FUNCTION historical_helper() RETURNS void;
$body$ LANGUAGE sql;
SQL
printf 'body_example\n' >> "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" ]] || die "split declaration text in a dollar-quoted body must not fail closed: $OUTPUT"
ok "split declaration text in a dollar-quoted body does not trigger the detector"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
printf 'CREATE OR REPLACE FUNCTION foo() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;\n' > "$FIXTURE/scripts/migrate_2026-07-30_single_line_declaration.sql"
printf 'foo\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" ]] || die "single-line declaration must remain green: $OUTPUT"
ok "single-line declaration remains unaffected"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
printf 'CREATE /* note */ OR REPLACE FUNCTION foo() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;\n' > "$FIXTURE/scripts/migrate_2026-08-05_inline_block_or_replace.sql"
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"MISSING IN PROD: foo"* ]] || die "inline block comment in CREATE OR REPLACE must extract foo: $OUTPUT"
ok "inline block comment in CREATE OR REPLACE is extracted"

setup_fixture
rm "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
printf 'CREATE /* note */ FUNCTION foo() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;\n' > "$FIXTURE/scripts/migrate_2026-08-06_inline_block_simple.sql"
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"MISSING IN PROD: foo"* ]] || die "inline block comment in CREATE FUNCTION must extract foo: $OUTPUT"
ok "inline block comment in CREATE FUNCTION is extracted"

setup_fixture
printf '%s\n' '-- CREATE OR REPLACE FUNCTION commented_out() RETURNS void;' > "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "2" && "$OUTPUT" == *"no function declarations extracted from migration glob"* ]] || die "line-comment CREATE must not be extracted: $OUTPUT"
ok "line-comment CREATE is not extracted"

# Real-world case: migrate_2026-07-17_evidence_velocity_bench_reconciliation.sql
# creates a function inside a DO $$ ... $$ block.
setup_fixture
cat > "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql" <<'SQL'
DO $$
CREATE OR REPLACE FUNCTION body_only() RETURNS void;
$$;
SQL
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"MISSING IN PROD: body_only"* ]] || die "CREATE FUNCTION inside DO block must be extracted and fail when absent: $OUTPUT"
ok "CREATE FUNCTION inside a DO dollar-quoted block is a declaration"

setup_fixture
cat > "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql" <<'SQL'
DO $$
    CREATE OR REPLACE FUNCTION foo() RETURNS trigger LANGUAGE plpgsql AS $f$
    BEGIN
        RETURN NEW;
    END
    $f$;
END $$;
SQL
printf 'foo\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" ]] || die "nested dollar-quote DO shape must find a present foo: $OUTPUT"
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"MISSING IN PROD: foo"* ]] || die "nested dollar-quote DO shape must fail when foo is absent: $OUTPUT"
ok "nested dollar-quote DO shape extracts foo"

setup_fixture
cat > "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql" <<'SQL'
CREATE FUNCTION real_function() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;
-- CREATE FUNCTION commented_out() RETURNS void;
SQL
printf 'real_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "0" ]] || die "commented-out declaration must not affect a present real declaration: $OUTPUT"
printf 'unrelated_live_function\n' > "$FIXTURE/live-functions.txt"
run_check "cat $FIXTURE/live-functions.txt"
[[ "$STATUS" == "1" && "$OUTPUT" == *"MISSING IN PROD: real_function"* && "$OUTPUT" != *"commented_out"* ]] || die "only the real declaration must be checked when absent: $OUTPUT"
ok "real declaration plus commented-out declaration extracts only the real one"

setup_fixture
printf 'function|rogue_function\n' > "$FIXTURE/live-objects.txt"
run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt"
[[ "$STATUS" == "0" && "$OUTPUT" == *"⚠ UNDECLARED ON MAIN: function rogue_function"* && "$OUTPUT" == *"UNDECLARED-AUDIT: 1 undeclared, 0 acknowledged, 0 stale"* ]] || die "undeclared function must warn but remain green: $OUTPUT"
ok "undeclared live function is warning-tier only"

setup_fixture
printf 'table|rogue_table\n' > "$FIXTURE/live-objects.txt"
run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt"
[[ "$STATUS" == "0" && "$OUTPUT" == *"⚠ UNDECLARED ON MAIN: table rogue_table"* ]] || die "undeclared table must warn but remain green: $OUTPUT"
ok "undeclared live table is warning-tier only"

setup_fixture
printf 'CREATE TABLE engine_declared_table (id int);\n' > "$FIXTURE/engine/migrations/x.sql"
printf 'table|engine_declared_table\n' > "$FIXTURE/live-objects.txt"
run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt"
[[ "$STATUS" == "0" && "$OUTPUT" != *"UNDECLARED ON MAIN: table engine_declared_table"* ]] || die "non-migrate SQL declaration must suppress warning: $OUTPUT"
ok "repo-wide SQL corpus includes engine migrations"

setup_fixture
printf 'CREATE OR REPLACE FUNCTION\n  split_declared() RETURNS void AS $$ SELECT; $$ LANGUAGE sql;\n' > "$FIXTURE/engine/migrations/x.sql"
printf 'function|split_declared\n' > "$FIXTURE/live-objects.txt"
run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt"
[[ "$STATUS" == "0" && "$OUTPUT" != *"UNDECLARED ON MAIN: function split_declared"* ]] || die "joined split declaration must suppress warning: $OUTPUT"
ok "repo-wide SQL corpus joins split declarations"

setup_fixture
printf '%s\n' '-- CREATE TABLE commented_only (id int);' > "$FIXTURE/engine/migrations/x.sql"
printf 'table|commented_only\n' > "$FIXTURE/live-objects.txt"
run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt"
[[ "$STATUS" == "0" && "$OUTPUT" == *"UNDECLARED ON MAIN: table commented_only"* ]] || die "comment-only declaration must not suppress warning: $OUTPUT"
ok "comments are stripped from repo-wide declaration corpus"

setup_fixture
printf 'table|ack_table\n' > "$FIXTURE/live-objects.txt"
printf 'table\tack_table\t#1564\tdeliberate fixture\n' > "$FIXTURE/allowlist.tsv"
run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt" "$FIXTURE/allowlist.tsv"
[[ "$STATUS" == "0" && "$OUTPUT" == *"undeclared (acknowledged): table ack_table — #1564"* && "$OUTPUT" == *"UNDECLARED-AUDIT: 0 undeclared, 1 acknowledged, 0 stale"* ]] || die "allowlisted residue must acknowledge: $OUTPUT"
ok "acknowledgment ledger suppresses a known divergence"

setup_fixture
printf 'table\tstale_missing\t#1564\tfixture\n' > "$FIXTURE/allowlist.tsv"
printf 'function|demote_inherited_bench_strategy\n' > "$FIXTURE/live-objects.txt"
run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt" "$FIXTURE/allowlist.tsv"
[[ "$STATUS" == "0" && "$OUTPUT" == *"STALE ALLOWLIST ROW: table stale_missing — object is not live"* ]] || die "non-live allowlist row must be stale warning: $OUTPUT"
ok "non-live acknowledgment is stale but non-fatal"

setup_fixture
printf 'function\tdemote_inherited_bench_strategy\t#1564\tfixture\n' > "$FIXTURE/allowlist.tsv"
printf 'function|demote_inherited_bench_strategy\n' > "$FIXTURE/live-objects.txt"
run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt" "$FIXTURE/allowlist.tsv"
[[ "$STATUS" == "0" && "$OUTPUT" == *"STALE ALLOWLIST ROW: function demote_inherited_bench_strategy — object is now declared in the repo"* ]] || die "declared allowlist row must be stale warning: $OUTPUT"
ok "declared acknowledgment is stale but non-fatal"

setup_fixture
printf 'table\tbad\t#1564\n' > "$FIXTURE/allowlist.tsv"
printf 'table|bad\n' > "$FIXTURE/live-objects.txt"
run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt" "$FIXTURE/allowlist.tsv"
[[ "$STATUS" == "2" && "$OUTPUT" == *"malformed undeclared-object ledger row"* ]] || die "malformed allowlist must fail closed: $OUTPUT"
ok "malformed acknowledgment ledger fails closed"

setup_fixture
printf 'index\tbad\t#1564\tfixture\n' > "$FIXTURE/allowlist.tsv"
printf 'table|bad\n' > "$FIXTURE/live-objects.txt"
run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt" "$FIXTURE/allowlist.tsv"
[[ "$STATUS" == "2" && "$OUTPUT" == *"invalid undeclared-object ledger kind"* ]] || die "invalid allowlist kind must fail closed: $OUTPUT"
ok "invalid acknowledgment kind fails closed"

setup_fixture
printf 'table|no_ledger_table\n' > "$FIXTURE/live-objects.txt"
run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt" "$FIXTURE/missing-allowlist.tsv"
[[ "$STATUS" == "0" && "$OUTPUT" == *"UNDECLARED ON MAIN: table no_ledger_table"* ]] || die "absent allowlist must remain non-fatal: $OUTPUT"
ok "absent acknowledgment ledger is treated as empty"

setup_fixture
run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "false"
[[ "$STATUS" == "0" && "$OUTPUT" == *"undeclared-object audit: skipped (live object query failed)"* ]] || die "failed object query must not change green exit: $OUTPUT"
ok "failed inverse query is warning-tier only"

# Static guard for the default SQL branch: the hermetic harness never executes it.
grep -Fq "deptype='e'" "$SCRIPT" && grep -Fq 'pg_depend' "$SCRIPT" \
    || die "default inverse query must exclude extension-owned objects via pg_depend"
ok "default inverse query statically excludes extension-owned objects"

if [[ "$(id -u)" -eq 0 ]]; then
    echo "  ↷ skipped (root) unreadable corpus SQL is warning-tier only"
else
    setup_fixture
    printf 'CREATE TABLE skipped_unreadable_table (id int);\n' > "$FIXTURE/engine/migrations/unreadable.sql"
    printf 'function|healthy_helper\n' > "$FIXTURE/live-objects.txt"
    chmod 000 "$FIXTURE/engine/migrations/unreadable.sql"
    run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt"
    chmod 600 "$FIXTURE/engine/migrations/unreadable.sql"
    [[ "$STATUS" == "0" && "$OUTPUT" == *"undeclared-object audit: skipped unreadable SQL file $FIXTURE/engine/migrations/unreadable.sql (warning-tier false positives possible)"* && "$OUTPUT" == *"UNDECLARED-AUDIT:"* ]] \
        || die "unreadable corpus SQL must remain warning-tier with a summary: $OUTPUT"
    ok "unreadable corpus SQL is warning-tier only"
fi

if [[ "$(id -u)" -eq 0 ]]; then
    echo "  ↷ skipped (root) unreadable corpus directory remains visible"
else
    setup_fixture
    mkdir -p "$FIXTURE/engine/state/unreadable-directory"
    printf 'function|healthy_helper\n' > "$FIXTURE/live-objects.txt"
    chmod 000 "$FIXTURE/engine/state/unreadable-directory"
    run_check "cat $FIXTURE/live-functions.txt" "${FIXTURE}/scripts/migrate_*.sql" "cat $FIXTURE/live-objects.txt"
    chmod 700 "$FIXTURE/engine/state/unreadable-directory"
    [[ "$STATUS" == "0" && "$OUTPUT" == *"undeclared-object audit: 1 path(s) unreadable during the declaration scan — a missed declaration can only produce a false UNDECLARED warning, never hide a missing function"* ]] \
        || die "unreadable corpus directory must remain visible and warning-tier: $OUTPUT"
    ok "unreadable corpus directory remains visible"
fi

if [[ "$(id -u)" -eq 0 ]]; then
    echo "  ↷ skipped (root) unreadable migration fails closed"
else
    setup_fixture
    chmod 000 "$FIXTURE/scripts/migrate_2026-07-12_inherited_bench_demotion.sql"
    run_check "cat $FIXTURE/live-functions.txt"
    [[ "$STATUS" == "2" && "$OUTPUT" == *"migration file is not readable"* ]] || die "unreadable migration must fail closed with 2: $OUTPUT"
    ok "unreadable migration fails closed"
fi

echo "PASS ($PASS assertions)"
