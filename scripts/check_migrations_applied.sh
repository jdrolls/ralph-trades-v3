#!/usr/bin/env bash
# =============================================================================
# check_migrations_applied.sh
#
# Detects migration-declared public SQL functions that were committed but never
# applied, plus deferred migrations whose written preconditions have expired.
# Closes #1303: migrate_2026-07-12_inherited_bench_demotion.sql was committed
# for 16 days before its missing function was discovered in production.
#
# Exit codes:
#   0 — every persistent declared function is present; open deferrals still hold
#   1 — a function is missing, or an open deferral has expired
#   2 — configuration, ledger, precondition, or live-function query failure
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
# =============================================================================
set -euo pipefail

REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
MIGRATIONS_GLOB="${MIGRATIONS_GLOB:-$REPO_ROOT/scripts/migrate_*.sql}"
LEDGER="${LEDGER:-$REPO_ROOT/scripts/migrations/DEFERRED_MIGRATIONS.tsv}"

LIVE_FUNCTIONS_SQL="SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname='public' AND p.prokind='f'"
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

WORK_DIR="$(mktemp -d)" || fatal "failed to create temporary workspace"
trap 'rm -rf "$WORK_DIR"' EXIT
DECLARED_SOURCE_FILE="$WORK_DIR/declared-source.tsv"
DECLARED_NAMES_FILE="$WORK_DIR/declared-names.txt"
LIVE_FUNCTIONS_RAW_FILE="$WORK_DIR/live-functions.raw"
LIVE_FUNCTIONS_FILE="$WORK_DIR/live-functions.txt"
DEFERRED_HOLDING_FILE="$WORK_DIR/deferred-holding.txt"
: > "$DECLARED_SOURCE_FILE"
: > "$LIVE_FUNCTIONS_RAW_FILE"
: > "$DEFERRED_HOLDING_FILE"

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

if (( expired_deferral > 0 || missing_count > 0 )); then
    exit 1
fi

echo "OK: ${declared_count} declared, ${live_count} live, ${deferred_count} deferred"
