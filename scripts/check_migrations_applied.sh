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
# =============================================================================
set -euo pipefail

REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
MIGRATIONS_GLOB="${MIGRATIONS_GLOB:-$REPO_ROOT/scripts/migrate_*.sql}"
LEDGER="${LEDGER:-$REPO_ROOT/scripts/migrations/DEFERRED_MIGRATIONS.tsv}"

LIVE_FUNCTIONS_SQL="SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname='public' AND p.prokind='f'"
if [[ -z "${RALPH_LIVE_FUNCTIONS_CMD+x}" ]]; then
    if [[ "$(hostname)" == "dora" ]]; then
        RALPH_LIVE_FUNCTIONS_CMD="PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -A -t -c \"${LIVE_FUNCTIONS_SQL}\""
    else
        RALPH_LIVE_FUNCTIONS_CMD="ssh dora 'PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -A -t -c \"${LIVE_FUNCTIONS_SQL}\"'"
    fi
fi

fatal() {
    echo "FATAL: $*" >&2
    exit 2
}

# Accept the unquoted PostgreSQL identifier form used by migrations. The match
# deliberately ends at the function name, which makes extraction unambiguous.
CREATE_FUNCTION_RE='create[[:space:]]+((or[[:space:]]+replace)[[:space:]]+)?function[[:space:]]+(public[[:space:]]*\.[[:space:]]*)?[a-z_][a-z0-9_]*'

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
for migration in $MIGRATIONS_GLOB; do
    [[ -f "$migration" ]] || continue
    while IFS= read -r declaration; do
        function_name="$(printf '%s' "$declaration" | tr '[:upper:]' '[:lower:]' | grep -Eo '[a-z_][a-z0-9_]*$')"
        if grep -Eiq "drop[[:space:]]+function([[:space:]]+if[[:space:]]+exists)?[[:space:]]+(public[[:space:]]*\.[[:space:]]*)?${function_name}([[:space:]]*\(|[^[:alnum:]_]|$)" "$migration"; then
            echo "info: skipped same-file drop: ${migration}:${function_name}"
            continue
        fi
        printf '%s\t%s\n' "$function_name" "$migration" >> "$DECLARED_SOURCE_FILE"
    done < <(grep -Eio "$CREATE_FUNCTION_RE" "$migration" || true)
done

cut -f1 "$DECLARED_SOURCE_FILE" | LC_ALL=C sort -u > "$DECLARED_NAMES_FILE"
declared_count="$(wc -l < "$DECLARED_NAMES_FILE" | tr -d '[:space:]')"
[[ -n "$declared_count" ]] || declared_count=0

if ! live_output="$(eval "$RALPH_LIVE_FUNCTIONS_CMD")"; then
    fatal "RALPH_LIVE_FUNCTIONS_CMD failed"
fi

while IFS= read -r live_name; do
    live_name="$(printf '%s' "$live_name" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//' | tr '[:upper:]' '[:lower:]')"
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

    function_name="$(printf '%s' "$function_name" | tr '[:upper:]' '[:lower:]')"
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
