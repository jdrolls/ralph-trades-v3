#!/usr/bin/env bash
# Verify that scripts/systemd timer units and their manifest stay in sync.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNITS_SYSTEMD_DIR="${UNITS_SYSTEMD_DIR:-$REPO_ROOT/scripts/systemd}"
UNITS_MANIFEST_FILE="${UNITS_MANIFEST_FILE:-$UNITS_SYSTEMD_DIR/UNITS_MANIFEST.tsv}"

violations=""
fail() {
    violations+="$*"$'\n'
}

if [[ ! -d "$UNITS_SYSTEMD_DIR" ]]; then
    fail "SYSTEMD DIRECTORY MISSING: $UNITS_SYSTEMD_DIR"
fi
if [[ ! -f "$UNITS_MANIFEST_FILE" ]]; then
    fail "MANIFEST FILE MISSING: $UNITS_MANIFEST_FILE"
fi

if [[ -d "$UNITS_SYSTEMD_DIR" && -f "$UNITS_MANIFEST_FILE" ]]; then
    seen_units=""
    duplicate_units=""
    manifest_rows=0

    while IFS= read -r line || [[ -n "$line" ]]; do
        IFS=$'\t' read -r unit _ <<< "$line"
        [[ -z "${unit//[[:space:]]/}" || "$unit" == \#* ]] && continue

        manifest_rows=$((manifest_rows + 1))
        field_count="$(awk -F $'\t' '{ print NF }' <<< "$line")"
        if [[ "$field_count" != "3" ]]; then
            fail "INVALID MANIFEST ROW (expected exactly 3 tab-separated fields): $line"
        fi

        remainder="${line#*$'\t'}"
        box="${remainder%%$'\t'*}"
        reason="${remainder#*$'\t'}"

        case "$box" in
            discovery|live|both|none) ;;
            *) fail "INVALID BOX '$box' FOR UNIT: $unit" ;;
        esac

        [[ -n "$reason" ]] || fail "EMPTY REASON FOR UNIT: $unit"
        [[ -f "$UNITS_SYSTEMD_DIR/$unit" ]] || fail "MANIFEST UNIT FILE MISSING: $unit"

        case $'\n'"$seen_units"$'\n' in
            *$'\n'"$unit"$'\n'*)
                case $'\n'"$duplicate_units"$'\n' in
                    *$'\n'"$unit"$'\n'*) ;;
                    *) duplicate_units+="$unit"$'\n' ;;
                esac
                ;;
        esac
        seen_units+="$unit"$'\n'
    done < "$UNITS_MANIFEST_FILE"

    if [[ -n "$duplicate_units" ]]; then
        while IFS= read -r unit; do
            [[ -n "$unit" ]] || continue
            unit_count=0
            while IFS= read -r seen_unit; do
                [[ "$seen_unit" == "$unit" ]] && unit_count=$((unit_count + 1))
            done <<< "$seen_units"
            fail "DUPLICATE MANIFEST ROW: $unit appears $unit_count times"
        done <<< "$duplicate_units"
    fi

    timer_count=0
    for timer_path in "$UNITS_SYSTEMD_DIR"/*.timer; do
        [[ -e "$timer_path" ]] || continue
        timer_count=$((timer_count + 1))
        unit="$(basename "$timer_path")"
        case $'\n'"$seen_units"$'\n' in
            *$'\n'"$unit"$'\n'*) ;;
            *) fail "MISSING MANIFEST ROW: $unit — add a row to UNITS_MANIFEST.tsv (box = discovery|live|both|none); a deliberately-inert unit uses 'none' with a reason, never omission." ;;
        esac
    done
else
    timer_count=0
    manifest_rows=0
fi

if [[ -n "$violations" ]]; then
    while IFS= read -r violation; do
        [[ -n "$violation" ]] || continue
        printf '✗ %s\n' "$violation"
    done <<< "$violations"
    exit 1
fi

printf '✓ units manifest in sync (%s timer units, %s manifest rows)\n' "$timer_count" "$manifest_rows"
