#!/usr/bin/env bash
# =============================================================================
# check_migrations_applied.sh
#
# Detects migration-declared public SQL functions that were committed but never
# applied, plus deferred migrations whose written preconditions have expired.
# Also warns when a live non-extension public function/table/view has no CREATE
# declaration anywhere in the repo's *.sql corpus (#1564). The inverse audit is
# warning-tier only: it never changes this script's exit code.
# Closes #1303: migrate_2026-07-12_inherited_bench_demotion.sql was committed
# for 16 days before its missing function was discovered in production.
#
# Exit codes:
#   0 — every persistent declared function is present; open deferrals still hold
#   1 — a function is missing, or an open deferral has expired
#   2 — configuration, ledger, precondition, or live-function query failure
#   The undeclared-object audit never influences the exit code.
#
# Gotcha #81: callers running under set -e must capture this command with
# `cmd || RC=$?`; `cmd; RC=$?` aborts before the failure can be reported.
#
# KNOWN LIMIT: This check compares functions by proname only, so it cannot
# detect a missing overload when that function name is already present.
# scripts/schema-snapshot-refresh.ts instead keys functions by
# proname(identity_arguments) and diffs the committed fixture, where a missing
# overload surfaces as a Functions REMOVED drift alert. The checks are
# complementary; neither should replace the other.
# KNOWN LIMIT: Declarations must keep `CREATE [OR REPLACE] FUNCTION <name>(` on
# one line; split declarations are rejected loudly rather than skipped silently.
# Declaration extraction and DROP scanning deliberately use two sanitized
# views of each migration. The CREATE view strips comments but retains
# dollar-quoted regions: migrate_2026-07-17_evidence_velocity_bench_reconciliation.sql
# creates evidence_velocity_ledger_reconciliation_immutable inside DO $$ ... $$,
# so stripping bodies would silently miss a real declaration. The DROP view also
# strips dollar-quoted regions, so DROP text in function bodies cannot suppress a
# declaration. Both views preserve physical line numbers for ordering comparisons.
# Identifier folding follows PostgreSQL: unquoted names are lowercased, while
# double-quoted names have their quotes stripped but retain their exact case.
# Never blanket-lowercase live names; pg_proc.proname is authoritative.
#
# Inverse-audit configuration: RALPH_LIVE_OBJECTS_CMD overrides the query used
# to list kind|name rows; UNDECLARED_LEDGER overrides
# scripts/migrations/UNDECLARED_LIVE_OBJECTS.tsv. The default object query
# excludes extension-owned objects via pg_depend.deptype='e', otherwise pgcrypto
# functions become false positives.
# =============================================================================
set -euo pipefail

REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
MIGRATIONS_GLOB="${MIGRATIONS_GLOB:-$REPO_ROOT/scripts/migrate_*.sql}"
LEDGER="${LEDGER:-$REPO_ROOT/scripts/migrations/DEFERRED_MIGRATIONS.tsv}"
UNDECLARED_LEDGER="${UNDECLARED_LEDGER:-$REPO_ROOT/scripts/migrations/UNDECLARED_LIVE_OBJECTS.tsv}"

LIVE_FUNCTIONS_SQL="SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname='public' AND p.prokind='f'"
LIVE_FUNCTIONS_CMD_OVERRIDDEN=0
[[ -n "${RALPH_LIVE_FUNCTIONS_CMD+x}" ]] && LIVE_FUNCTIONS_CMD_OVERRIDDEN=1
if [[ -z "${RALPH_LIVE_FUNCTIONS_CMD+x}" ]]; then
    # RALPH_DB_LOCAL=1 is set by scripts/systemd/ralph-schema-snapshot-refresh.service:
    # ralph-live's hostname is vps-20eea485, NOT "dora", so a hostname check can never
    # select the local branch in production — and `ssh dora` from the box itself is
    # ssh-to-self (#1303). The hostname fallback is kept for any legacy box literally
    # named dora.
    if [[ "${RALPH_DB_LOCAL:-0}" == "1" || "$(hostname)" == "dora" ]]; then
        RALPH_LIVE_FUNCTIONS_CMD="PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -A -t -c \"${LIVE_FUNCTIONS_SQL}\""
    else
        # Outer double quotes: the SQL contains single-quoted literals ('public','f'),
        # which terminate a single-quoted ssh wrapper and hand the remote shell
        # unquoted SQL (probed live: psql syntax error at "nspname=public").
        RALPH_LIVE_FUNCTIONS_CMD="ssh dora \"PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -A -t -c \\\"${LIVE_FUNCTIONS_SQL}\\\"\""
    fi
fi

fatal() {
    echo "FATAL: $*" >&2
    exit 2
}

# PostgreSQL folds unquoted identifiers but preserves the contents of quoted
# identifiers. Callers pass one identifier token, not a schema-qualified name.
normalize_identifier() {
    local identifier="$1"

    if [[ "$identifier" == \"*\" && "$identifier" == *\" ]]; then
        printf '%s\n' "${identifier:1:${#identifier}-2}"
    else
        printf '%s\n' "$identifier" | tr '[:upper:]' '[:lower:]'
    fi
}

# Extract the function token from a matched CREATE/DROP fragment, then apply
# PostgreSQL identifier folding. Schema qualification is discarded separately.
normalize_declaration_name() {
    local declaration="$1"
    local identifier

    identifier="$(printf '%s' "$declaration" | sed -E 's/.*\.[[:space:]]*//; s/.*[[:space:]]+//')"
    normalize_identifier "$identifier"
}

# Accept the PostgreSQL identifier forms used by migrations, including quoted
# public schema and function names. The match deliberately ends at the function
# name, which makes extraction unambiguous.
SQL_IDENTIFIER='("[a-z_][a-z0-9_]*"|[a-z_][a-z0-9_]*)'
PUBLIC_SCHEMA='(public|"public")'
CREATE_FUNCTION_RE="create[[:space:]]+((or[[:space:]]+replace)[[:space:]]+)?function[[:space:]]+(${PUBLIC_SCHEMA}[[:space:]]*\.[[:space:]]*)?${SQL_IDENTIFIER}"
CREATE_TABLE_RE="create[[:space:]]+table[[:space:]]+(if[[:space:]]+not[[:space:]]+exists[[:space:]]+)?(${PUBLIC_SCHEMA}[[:space:]]*\.[[:space:]]*)?${SQL_IDENTIFIER}"
CREATE_VIEW_RE="create[[:space:]]+(or[[:space:]]+replace[[:space:]]+)?(materialized[[:space:]]+)?view[[:space:]]+(if[[:space:]]+not[[:space:]]+exists[[:space:]]+)?(${PUBLIC_SCHEMA}[[:space:]]*\.[[:space:]]*)?${SQL_IDENTIFIER}"

WORK_DIR="$(mktemp -d)" || fatal "failed to create temporary workspace"
trap 'rm -rf "$WORK_DIR"' EXIT
DECLARED_SOURCE_FILE="$WORK_DIR/declared-source.tsv"
DECLARED_NAMES_FILE="$WORK_DIR/declared-names.txt"
LIVE_FUNCTIONS_RAW_FILE="$WORK_DIR/live-functions.raw"
LIVE_FUNCTIONS_FILE="$WORK_DIR/live-functions.txt"
DEFERRED_HOLDING_FILE="$WORK_DIR/deferred-holding.txt"
DECLARED_OBJECT_FUNCTIONS_FILE="$WORK_DIR/declared-object-functions.txt"
DECLARED_OBJECT_RELATIONS_FILE="$WORK_DIR/declared-object-relations.txt"
LIVE_OBJECTS_FILE="$WORK_DIR/live-objects.txt"
UNDECLARED_ACKS_FILE="$WORK_DIR/undeclared-acks.tsv"
DECLARATION_FIND_ERRORS_FILE="$WORK_DIR/declaration-find-errors.txt"
: > "$DECLARED_SOURCE_FILE"
: > "$LIVE_FUNCTIONS_RAW_FILE"
: > "$DEFERRED_HOLDING_FILE"
: > "$DECLARED_OBJECT_FUNCTIONS_FILE"
: > "$DECLARED_OBJECT_RELATIONS_FILE"
: > "$LIVE_OBJECTS_FILE"
: > "$UNDECLARED_ACKS_FILE"
: > "$DECLARATION_FIND_ERRORS_FILE"

# An unmatched glob is a literal path in bash, so skip non-files explicitly.
matched_file_count=0
extracted_declaration_count=0
DECLARATIONS_FILE="$WORK_DIR/declarations.txt"
CREATE_MATCHES_FILE="$WORK_DIR/create-matches.txt"
DROP_MATCHES_FILE="$WORK_DIR/drop-matches.txt"
CREATE_SCAN_FILE="$WORK_DIR/create-scan.sql"
DROP_SCAN_FILE="$WORK_DIR/drop-scan.sql"

# sanitize_migration <strip-dollar-quoted-regions> <migration>
# Leaves one output line per input line so CREATE and DROP line numbers remain
# comparable even when their views deliberately retain different SQL text.
sanitize_migration() {
    local strip_dollar_quoted="$1"
    local migration="$2"

    awk -v strip_dollar_quoted="$strip_dollar_quoted" '
        function line_comment_start(line) {
            if (match(line, /^[[:space:]]*--/)) {
                return RSTART
            }
            if (match(line, /[[:space:]]--/)) {
                return RSTART
            }
            return 0
        }
        function first_token(first, candidate) {
            if (candidate > 0 && (first == 0 || candidate < first)) {
                return candidate
            }
            return first
        }
        {
            line = $0
            visible = ""
            while (length(line) > 0) {
                if (in_block_comment) {
                    closing = index(line, "*/")
                    if (closing == 0) {
                        line = ""
                        break
                    }
                    line = substr(line, closing + 2)
                    in_block_comment = 0
                } else if (delimiter != "") {
                    closing = index(line, delimiter)
                    if (closing == 0) {
                        line = ""
                        break
                    }
                    line = substr(line, closing + length(delimiter))
                    delimiter = ""
                } else {
                    block_start = index(line, "/*")
                    dollar_start = 0
                    if (strip_dollar_quoted && match(line, /\$\$|\$[[:alpha:]_][[:alnum:]_]*\$/)) {
                        dollar_start = RSTART
                        dollar_delimiter = substr(line, RSTART, RLENGTH)
                    }
                    comment_start = line_comment_start(line)
                    token_start = first_token(block_start, dollar_start)
                    token_start = first_token(token_start, comment_start)

                    if (token_start == 0) {
                        visible = visible line
                        line = ""
                    } else if (token_start == comment_start) {
                        visible = visible substr(line, 1, comment_start - 1)
                        line = ""
                    } else if (token_start == block_start) {
                        visible = visible substr(line, 1, block_start - 1)
                        line = substr(line, block_start + 2)
                        in_block_comment = 1
                    } else {
                        visible = visible substr(line, 1, dollar_start - 1)
                        delimiter = dollar_delimiter
                        line = substr(line, dollar_start + length(delimiter))
                    }
                }
            }
            print visible
        }
    ' "$migration"
}

for migration in $MIGRATIONS_GLOB; do
    [[ -f "$migration" ]] || continue
    matched_file_count=$((matched_file_count + 1))
    [[ -r "$migration" ]] || fatal "migration file is not readable: $migration"

    # CREATE extraction must retain executable declarations inside DO $$ ... $$.
    # DROP scanning removes those bodies so body text cannot act like a DROP.
    if ! sanitize_migration 0 "$migration" > "$CREATE_SCAN_FILE"; then
        fatal "failed to prepare function create extraction for migration: $migration"
    fi
    if ! sanitize_migration 1 "$migration" > "$DROP_SCAN_FILE"; then
        fatal "failed to prepare function drop scan for migration: $migration"
    fi

    # grep extracts declarations one physical line at a time. Detect a CREATE
    # prefix that continues with FUNCTION on the next sanitized line rather than
    # silently omitting a valid but unreadable declaration.
    if ! split_declaration_line="$(awk '
        {
            line = tolower($0)
            # The CREATE view retains DO bodies, where declarations execute, but
            # function-source text is not a declaration. Skip a dollar-quoted
            # function body while continuing to inspect the enclosing DO block.
            if (function_body_delimiter != "") {
                if (index($0, function_body_delimiter) > 0) {
                    function_body_delimiter = ""
                }
                next
            }
            if (pending_create_line) {
                if (line ~ /^[[:space:]]*function([^[:alnum:]_]|$)/) {
                    print pending_create_line
                    exit
                }
                if (line !~ /^[[:space:]]*$/) {
                    pending_create_line = 0
                }
            }
            # The whitespace after `create` must be OPTIONAL: a line that is exactly
            # `CREATE` (bare, no trailing space) is the split-declaration case too, and
            # requiring [[:space:]]+ here made it fall through to the generic
            # zero-declaration guard with a much less useful message.
            if (line ~ /(^|[^[:alnum:]_])create([[:space:]]+or[[:space:]]+replace)?[[:space:]]*$/) {
                pending_create_line = NR
            }
            if (match(line, /create[[:space:]]+((or[[:space:]]+replace)[[:space:]]+)?function/)) {
                after_function = substr($0, RSTART + RLENGTH)
                if (match(after_function, /\$\$|\$[[:alpha:]_][[:alnum:]_]*\$/)) {
                    candidate_delimiter = substr(after_function, RSTART, RLENGTH)
                    after_delimiter = substr(after_function, RSTART + RLENGTH)
                    if (index(after_delimiter, candidate_delimiter) == 0) {
                        function_body_delimiter = candidate_delimiter
                    }
                }
            }
        }
    ' "$CREATE_SCAN_FILE")"; then
        fatal "failed to inspect split function declarations in migration: $migration"
    fi
    if [[ -n "$split_declaration_line" ]]; then
        fatal "migration declaration spans lines and therefore cannot be extracted: ${migration}:${split_declaration_line}; put CREATE [OR REPLACE] FUNCTION <name>( on a single line so the check can see it"
    fi

    if grep -Eio "$CREATE_FUNCTION_RE" "$CREATE_SCAN_FILE" > "$DECLARATIONS_FILE"; then
        :
    else
        grep_status=$?
        (( grep_status == 1 )) || fatal "failed to extract function declarations from migration: $migration"
    fi

    while IFS= read -r declaration; do
        extracted_declaration_count=$((extracted_declaration_count + 1))
        function_name="$(normalize_declaration_name "$declaration")"

        # Locate the matching declaration by its PostgreSQL-normalized name,
        # rather than with case-insensitive grep: quoted Foo and unquoted foo
        # are distinct identifiers.
        if grep -Ein "$CREATE_FUNCTION_RE" "$CREATE_SCAN_FILE" > "$CREATE_MATCHES_FILE"; then
            last_create_line=""
            while IFS=: read -r candidate_line candidate_text; do
                candidate_declaration="$(printf '%s\n' "$candidate_text" | grep -Eio "$CREATE_FUNCTION_RE" | head -n 1)"
                [[ -n "$candidate_declaration" ]] || continue
                [[ "$(normalize_declaration_name "$candidate_declaration")" == "$function_name" ]] || continue
                [[ -z "$last_create_line" || "$candidate_line" -gt "$last_create_line" ]] && last_create_line="$candidate_line"
            done < "$CREATE_MATCHES_FILE"
            [[ -n "$last_create_line" ]] || fatal "failed to locate extracted function declaration in migration: $migration"
        else
            grep_status=$?
            (( grep_status == 1 )) || fatal "failed to inspect function declarations in migration: $migration"
            fatal "failed to locate extracted function declaration in migration: $migration"
        fi

        # A same-file DROP only suppresses a declaration when it starts a SQL
        # statement line after comments and dollar-quoted bodies are removed.
        # Compare normalized names exactly to preserve quoted-identifier case.
        if grep -Ein "^[[:space:]]*drop[[:space:]]+function([[:space:]]+if[[:space:]]+exists)?[[:space:]]+(${PUBLIC_SCHEMA}[[:space:]]*\.[[:space:]]*)?${SQL_IDENTIFIER}([[:space:]]*\(|[^[:alnum:]_]|$)" "$DROP_SCAN_FILE" > "$DROP_MATCHES_FILE"; then
            last_drop_line=""
            while IFS=: read -r candidate_line candidate_text; do
                candidate_declaration="$(printf '%s\n' "$candidate_text" | grep -Eio "drop[[:space:]]+function([[:space:]]+if[[:space:]]+exists)?[[:space:]]+(${PUBLIC_SCHEMA}[[:space:]]*\.[[:space:]]*)?${SQL_IDENTIFIER}" | head -n 1)"
                [[ -n "$candidate_declaration" ]] || continue
                [[ "$(normalize_declaration_name "$candidate_declaration")" == "$function_name" ]] || continue
                [[ -z "$last_drop_line" || "$candidate_line" -gt "$last_drop_line" ]] && last_drop_line="$candidate_line"
            done < "$DROP_MATCHES_FILE"
            if [[ -n "$last_drop_line" ]] && (( last_drop_line > last_create_line )); then
                echo "info: skipped same-file drop: ${migration}:${function_name}"
                continue
            fi
        else
            grep_status=$?
            (( grep_status == 1 )) || fatal "failed to inspect function drops in migration: $migration"
        fi

        printf '%s\t%s\n' "$function_name" "$migration" >> "$DECLARED_SOURCE_FILE"
    done < "$DECLARATIONS_FILE"
done

cut -f1 "$DECLARED_SOURCE_FILE" | LC_ALL=C sort -u > "$DECLARED_NAMES_FILE"
declared_count="$(wc -l < "$DECLARED_NAMES_FILE" | tr -d '[:space:]')"
[[ -n "$declared_count" ]] || declared_count=0

(( matched_file_count > 0 )) || fatal "no migration files matched glob: ${MIGRATIONS_GLOB} (matched files: ${matched_file_count})"
(( extracted_declaration_count > 0 )) || fatal "no function declarations extracted from migration glob: ${MIGRATIONS_GLOB} (extracted declarations: ${extracted_declaration_count}; matched files: ${matched_file_count})"

if ! live_output="$(eval "$RALPH_LIVE_FUNCTIONS_CMD")"; then
    fatal "RALPH_LIVE_FUNCTIONS_CMD failed"
fi

while IFS= read -r live_name; do
    live_name="$(printf '%s' "$live_name" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
    [[ -n "$live_name" ]] || continue
    printf '%s\n' "$live_name" >> "$LIVE_FUNCTIONS_RAW_FILE"
done <<< "$live_output"
LC_ALL=C sort -u "$LIVE_FUNCTIONS_RAW_FILE" > "$LIVE_FUNCTIONS_FILE"
live_count="$(wc -l < "$LIVE_FUNCTIONS_FILE" | tr -d '[:space:]')"
[[ -n "$live_count" ]] || live_count=0

(( live_count > 0 )) || fatal "RALPH_LIVE_FUNCTIONS_CMD yielded zero function names"
[[ -f "$LEDGER" ]] || fatal "deferred-migration ledger not found: $LEDGER"

deferred_count=0
expired_deferral=0
while IFS=$'\t' read -r migration function_name precondition status note extra || [[ -n "${migration:-}" ]]; do
    [[ -z "${migration//[[:space:]]/}" || "$migration" == \#* ]] && continue
    [[ -z "${extra:-}" && -n "${migration:-}" && -n "${function_name:-}" && -n "${precondition:-}" && -n "${status:-}" ]] \
        || fatal "malformed ledger row: ${migration:-<empty>}"
    case "$status" in
        applied)
            continue
            ;;
        open)
            ;;
        *)
            fatal "invalid ledger status '${status}' for ${migration}:${function_name} (expected open or applied)"
            ;;
    esac

    precondition_holds=0
    case "$precondition" in
        pyconst:*)
            if [[ "$precondition" =~ ^pyconst:([^:]+):([A-Za-z_][A-Za-z0-9_]*):([^:[:space:]#]+)$ ]]; then
                relative_path="${BASH_REMATCH[1]}"
                constant_name="${BASH_REMATCH[2]}"
                expected_value="${BASH_REMATCH[3]}"
            else
                fatal "malformed pyconst precondition for ${migration}:${function_name}: ${precondition}"
            fi
            case "$relative_path" in
                /*|..|../*|*/../*) fatal "pyconst path is not repo-relative: ${relative_path}" ;;
            esac
            precondition_path="$REPO_ROOT/$relative_path"
            [[ -f "$precondition_path" ]] || fatal "pyconst precondition file not found: ${relative_path}"
            escaped_expected="$(printf '%s' "$expected_value" | sed 's/[][\\.^$*+?(){}|]/\\&/g')"
            if grep -Eq "^[[:space:]]*${constant_name}[[:space:]]*=[[:space:]]*${escaped_expected}[[:space:]]*(#.*)?$" "$precondition_path"; then
                precondition_holds=1
            fi
            ;;
        absent:*)
            relative_path="${precondition#absent:}"
            [[ -n "$relative_path" ]] || fatal "malformed absent precondition for ${migration}:${function_name}"
            case "$relative_path" in
                /*|..|../*|*/../*) fatal "absent path is not repo-relative: ${relative_path}" ;;
            esac
            [[ ! -e "$REPO_ROOT/$relative_path" ]] && precondition_holds=1
            ;;
        *)
            fatal "unsupported deferral precondition for ${migration}:${function_name}: ${precondition}"
            ;;
    esac

    function_name="$(normalize_identifier "$function_name")"
    if (( precondition_holds )); then
        printf '%s\n' "$function_name" >> "$DEFERRED_HOLDING_FILE"
        deferred_count=$((deferred_count + 1))
        echo "deferred (precondition holds): ${function_name} — ${precondition}"
    else
        echo "✗ DEFERRAL EXPIRED" >&2
        echo "  migration: ${migration}" >&2
        echo "  function: ${function_name}" >&2
        echo "  precondition: ${precondition}" >&2
        echo "  apply the migration or close the ledger row." >&2
        expired_deferral=1
    fi
done < "$LEDGER"

missing_count=0
while IFS= read -r function_name; do
    [[ -n "$function_name" ]] || continue
    if ! grep -qxF "$function_name" "$LIVE_FUNCTIONS_FILE" && ! grep -qxF "$function_name" "$DEFERRED_HOLDING_FILE"; then
        declared_source="$(awk -F '\t' -v name="$function_name" '$1 == name { source = $2 } END { print source }' "$DECLARED_SOURCE_FILE")"
        echo "✗ MISSING IN PROD: ${function_name}  (declared in ${declared_source})" >&2
        missing_count=$((missing_count + 1))
    fi
done < "$DECLARED_NAMES_FILE"

if (( missing_count > 0 )); then
    echo "Remediation: apply the migration on ralph-live, or record a deferral in scripts/migrations/DEFERRED_MIGRATIONS.tsv" >&2
fi

# #1564 — The forward check above proves declared ⊆ live. This deliberately
# lenient inverse scan proves the useful converse without making a warning
# capable of breaking the Sunday timer. Matching CREATE text inside a retained
# dollar-quoted body can only suppress a warning; it can never invent one.
if [[ -n "${RALPH_LIVE_OBJECTS_CMD+x}" ]]; then
    audit_objects_cmd="$RALPH_LIVE_OBJECTS_CMD"
elif (( LIVE_FUNCTIONS_CMD_OVERRIDDEN == 0 )); then
    LIVE_OBJECTS_SQL="SELECT 'function', p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname='public' AND p.prokind='f' AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid=p.oid AND d.classid='pg_proc'::regclass AND d.deptype='e') UNION ALL SELECT CASE WHEN c.relkind='r' THEN 'table' ELSE 'view' END, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname='public' AND c.relkind IN ('r','v','m') AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid=c.oid AND d.classid='pg_class'::regclass AND d.deptype='e')"
    # Keep this locality branch byte-for-byte equivalent in intent to the
    # forward query: ralph-live must never ssh to itself (#1303/#107).
    if [[ "${RALPH_DB_LOCAL:-0}" == "1" || "$(hostname)" == "dora" ]]; then
        audit_objects_cmd="PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -A -t -c \"${LIVE_OBJECTS_SQL}\""
    else
        # Outer double quotes preserve SQL's single-quoted literals through ssh.
        audit_objects_cmd="ssh dora \"PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -A -t -c \\\"${LIVE_OBJECTS_SQL}\\\"\""
    fi
else
    echo "undeclared-object audit: skipped (RALPH_LIVE_FUNCTIONS_CMD overridden without RALPH_LIVE_OBJECTS_CMD)"
    audit_objects_cmd=""
fi

if [[ -n "$audit_objects_cmd" ]]; then
    if ! live_objects_output="$(eval "$audit_objects_cmd")"; then
        echo "undeclared-object audit: skipped (live object query failed)"
    elif [[ -z "${live_objects_output//[[:space:]]/}" ]]; then
        echo "undeclared-object audit: skipped (live object query returned no rows)"
    else
        while IFS='|' read -r object_kind object_name extra; do
            object_kind="$(printf '%s' "$object_kind" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
            object_name="$(printf '%s' "$object_name" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
            [[ -n "$object_kind" && -n "$object_name" && -z "${extra:-}" ]] || continue
            case "$object_kind" in
                function|table|view) printf '%s\t%s\n' "$object_kind" "$object_name" >> "$LIVE_OBJECTS_FILE" ;;
                *) continue ;;
            esac
        done <<< "$live_objects_output"
        LC_ALL=C sort -u -o "$LIVE_OBJECTS_FILE" "$LIVE_OBJECTS_FILE"

        # Declarations intentionally span all repo SQL, not only migration files:
        # init scripts and engine migrations legitimately own live objects too.
        while IFS= read -r sql_file; do
            # Unlike the authoritative forward migration set, this is a lenient
            # best-effort corpus: a skipped file can only add false warnings.
            # Suppress the tool's per-file noise because the warning below is the
            # one warning-tier signal for this skipped SQL file.
            if ! object_scan="$(sanitize_migration 0 "$sql_file" 2>/dev/null | tr '\n' ' ')"; then
                echo "undeclared-object audit: skipped unreadable SQL file ${sql_file} (warning-tier false positives possible)" >&2
                continue
            fi
            for object_re in "$CREATE_FUNCTION_RE" "$CREATE_TABLE_RE" "$CREATE_VIEW_RE"; do
                if object_matches="$(printf '%s\n' "$object_scan" | grep -Eio "$object_re")"; then
                    while IFS= read -r object_declaration; do
                        [[ -n "$object_declaration" ]] || continue
                        object_name="$(normalize_declaration_name "$object_declaration")"
                        if [[ "$object_re" == "$CREATE_FUNCTION_RE" ]]; then
                            printf '%s\n' "$object_name" >> "$DECLARED_OBJECT_FUNCTIONS_FILE"
                        else
                            # Tables and views share one set: conflation can only
                            # suppress a warning, never create a false positive.
                            printf '%s\n' "$object_name" >> "$DECLARED_OBJECT_RELATIONS_FILE"
                        fi
                    done <<< "$object_matches"
                else
                    grep_status=$?
                    (( grep_status == 1 )) || fatal "failed to extract undeclared-object declarations from SQL file: $sql_file"
                fi
            done
        # Keep find diagnostics out of the journal's per-path stream, but retain
        # their count: an unreadable path can only cause a false UNDECLARED warning.
        done < <(find "$REPO_ROOT" -type f -name '*.sql' ! -path '*/node_modules/*' ! -path '*/.git/*' 2> "$DECLARATION_FIND_ERRORS_FILE")
        unreadable_path_count="$(wc -l < "$DECLARATION_FIND_ERRORS_FILE")"
        if (( unreadable_path_count > 0 )); then
            echo "undeclared-object audit: ${unreadable_path_count} path(s) unreadable during the declaration scan — a missed declaration can only produce a false UNDECLARED warning, never hide a missing function" >&2
        fi
        LC_ALL=C sort -u -o "$DECLARED_OBJECT_FUNCTIONS_FILE" "$DECLARED_OBJECT_FUNCTIONS_FILE"
        LC_ALL=C sort -u -o "$DECLARED_OBJECT_RELATIONS_FILE" "$DECLARED_OBJECT_RELATIONS_FILE"

        # Unlike deferrals, an absent acknowledgment ledger only makes the audit
        # noisier, never quieter, so it must not turn a warning tier into fatal.
        if [[ -f "$UNDECLARED_LEDGER" ]]; then
            while IFS=$'\t' read -r ledger_kind ledger_name ledger_reference ledger_note ledger_extra || [[ -n "${ledger_kind:-}" ]]; do
                [[ -z "${ledger_kind//[[:space:]]/}" || "$ledger_kind" == \#* ]] && continue
                [[ -z "${ledger_extra:-}" && -n "${ledger_kind:-}" && -n "${ledger_name:-}" && -n "${ledger_reference:-}" && -n "${ledger_note:-}" ]] \
                    || fatal "malformed undeclared-object ledger row: ${ledger_kind:-<empty>}"
                case "$ledger_kind" in
                    function|table|view) ;;
                    *) fatal "invalid undeclared-object ledger kind '${ledger_kind}' (expected function, table, or view)" ;;
                esac
                ledger_name="$(normalize_identifier "$ledger_name")"
                printf '%s\t%s\t%s\t%s\n' "$ledger_kind" "$ledger_name" "$ledger_reference" "$ledger_note" >> "$UNDECLARED_ACKS_FILE"
            done < "$UNDECLARED_LEDGER"
        fi

        stale_count=0
        while IFS=$'\t' read -r ledger_kind ledger_name ledger_reference ledger_note; do
            [[ -n "$ledger_kind" ]] || continue
            if ! grep -qxF "${ledger_kind}"$'\t'"${ledger_name}" "$LIVE_OBJECTS_FILE"; then
                echo "⚠ STALE ALLOWLIST ROW: ${ledger_kind} ${ledger_name} — object is not live" >&2
                echo "Remediation: remove or update the stale row in ${UNDECLARED_LEDGER}" >&2
                stale_count=$((stale_count + 1))
            elif { [[ "$ledger_kind" == function ]] && grep -qxF "$ledger_name" "$DECLARED_OBJECT_FUNCTIONS_FILE"; } \
                || { [[ "$ledger_kind" != function ]] && grep -qxF "$ledger_name" "$DECLARED_OBJECT_RELATIONS_FILE"; }; then
                echo "⚠ STALE ALLOWLIST ROW: ${ledger_kind} ${ledger_name} — object is now declared in the repo" >&2
                echo "Remediation: remove or update the stale row in ${UNDECLARED_LEDGER}" >&2
                stale_count=$((stale_count + 1))
            fi
        done < "$UNDECLARED_ACKS_FILE"

        undeclared_count=0
        acknowledged_count=0
        while IFS=$'\t' read -r object_kind object_name; do
            [[ -n "$object_kind" ]] || continue
            if { [[ "$object_kind" == function ]] && grep -qxF "$object_name" "$DECLARED_OBJECT_FUNCTIONS_FILE"; } \
                || { [[ "$object_kind" != function ]] && grep -qxF "$object_name" "$DECLARED_OBJECT_RELATIONS_FILE"; }; then
                continue
            fi
            if acknowledged_row="$(awk -F $'\t' -v kind="$object_kind" -v name="$object_name" '$1 == kind && $2 == name { print; exit }' "$UNDECLARED_ACKS_FILE")"; then
                if [[ -n "$acknowledged_row" ]]; then
                    IFS=$'\t' read -r _ _ acknowledged_reference _ <<< "$acknowledged_row"
                    echo "undeclared (acknowledged): ${object_kind} ${object_name} — ${acknowledged_reference}"
                    acknowledged_count=$((acknowledged_count + 1))
                    continue
                fi
            fi
            echo "⚠ UNDECLARED ON MAIN: ${object_kind} ${object_name}  (live in prod, no CREATE declaration in any repo *.sql)" >&2
            undeclared_count=$((undeclared_count + 1))
        done < "$LIVE_OBJECTS_FILE"
        if (( undeclared_count > 0 )); then
            echo "Remediation: land the declaring migration on main, revert the prod DDL, or acknowledge it in scripts/migrations/UNDECLARED_LIVE_OBJECTS.tsv" >&2
        fi
        echo "UNDECLARED-AUDIT: ${undeclared_count} undeclared, ${acknowledged_count} acknowledged, ${stale_count} stale"
    fi
fi

if (( expired_deferral > 0 || missing_count > 0 )); then
    exit 1
fi

echo "OK: ${declared_count} declared, ${live_count} live, ${deferred_count} deferred"
