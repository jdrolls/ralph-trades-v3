#!/usr/bin/env bash
# Verify that scripts/systemd timer units and their manifest stay in sync.
# ALLOWLIST — unit files that legitimately live outside scripts/systemd/.
# Each entry needs a stated reason; silence is not an allowlist entry.
#   engine/ralph-live.service — SYSTEM-level unit (`sudo systemctl`, gotcha #8/#25),
#     installed to /etc/systemd/system, NOT to ~/.config/systemd/user. The autodeploy
#     user-unit rail would mis-install it; it is deliberately out of that plane.
#   scripts/ralph-campaign-reverse-checks.{service,timer} — TEMPORARY. In-flight PR
#     #1420 relocates this pair into scripts/systemd/ (with %h paths and a manifest
#     row). #1421 deliberately does not touch it, to keep the two PRs conflict-free.
#     DELETE these two entries once #1420 lands; a stale entry naming a file that no
#     longer exists is inert, but it is still debt.
UNIT_LOCATION_ALLOWLIST=(
    "engine/ralph-live.service"
    "scripts/ralph-campaign-reverse-checks.service"
    "scripts/ralph-campaign-reverse-checks.timer"
)

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNITS_SYSTEMD_DIR="${UNITS_SYSTEMD_DIR:-$REPO_ROOT/scripts/systemd}"
UNITS_MANIFEST_FILE="${UNITS_MANIFEST_FILE:-$UNITS_SYSTEMD_DIR/UNITS_MANIFEST.tsv}"
UNIT_SCAN_ROOT="${UNIT_SCAN_ROOT:-$REPO_ROOT}"

violations=""
fail() {
    violations+="$*"$'\n'
}

is_unit_location_allowlisted() {
    local candidate="$1" allowed
    for allowed in "${UNIT_LOCATION_ALLOWLIST[@]}"; do
        [[ "$candidate" == "$allowed" ]] && return 0
    done
    return 1
}

if [[ ! -d "$UNITS_SYSTEMD_DIR" ]]; then
    fail "SYSTEMD DIRECTORY MISSING: $UNITS_SYSTEMD_DIR"
fi
if [[ ! -f "$UNITS_MANIFEST_FILE" ]]; then
    fail "MANIFEST FILE MISSING: $UNITS_MANIFEST_FILE"
fi
if [[ ! -d "$UNIT_SCAN_ROOT" ]]; then
    fail "UNIT SCAN ROOT MISSING: $UNIT_SCAN_ROOT"
fi

# `%h` follows the systemd user account on both boxes. Comments are deliberately
# exempt so unit-history notes may accurately describe paths that no longer run.
if [[ -d "$UNITS_SYSTEMD_DIR" ]]; then
    while IFS= read -r unit_path; do
        [[ -n "$unit_path" ]] || continue
        line_number=0
        while IFS= read -r line || [[ -n "$line" ]]; do
            line_number=$((line_number + 1))
            [[ "$line" =~ ^[[:space:]]*# ]] && continue
            offending_path="$(printf '%s\n' "$line" | grep -oE '(/home/[a-z][a-z0-9_-]*|/root)/live/ralph-trades-v3' | head -1 || true)"
            [[ -n "$offending_path" ]] || continue
            fail "ABSOLUTE HOME-ROOTED REPO PATH: $(basename "$unit_path") line $line_number: $offending_path — use %h"
        done < "$unit_path"
    done < <(find "$UNITS_SYSTEMD_DIR" -type f \( -name '*.service' -o -name '*.timer' \) -print)
fi

# A unit outside this rail can be edited without being installed by autodeploy.
# Keep the allowlist short and reasoned above rather than silently accepting it.
#
# IN-PLANE is the UNION of two dirs on purpose. `UNITS_SYSTEMD_DIR` is a fixture
# seam that sibling suites (e.g. health_check_unit_drift.test.sh) point at a temp
# tree while leaving `UNIT_SCAN_ROOT` on the real repo. Keying the location check
# on the overridden dir alone made every real scripts/systemd/ unit read as
# "outside", which is a false positive that fires only under another suite's
# fixture — so also treat the scan root's own scripts/systemd/ as in-plane.
UNITS_SYSTEMD_DIR_CANONICAL="$UNIT_SCAN_ROOT/scripts/systemd"
if [[ -d "$UNIT_SCAN_ROOT" ]]; then
    while IFS= read -r unit_path; do
        [[ -n "$unit_path" ]] || continue
        relative_path="${unit_path#"$UNIT_SCAN_ROOT"/}"
        [[ "$unit_path" == "$UNITS_SYSTEMD_DIR"/* ]] && continue
        [[ "$unit_path" == "$UNITS_SYSTEMD_DIR_CANONICAL"/* ]] && continue
        if is_unit_location_allowlisted "$relative_path"; then
            continue
        fi
        fail "UNIT FILE OUTSIDE scripts/systemd/: $relative_path — move it into scripts/systemd/ and add a manifest row"
    done < <(find "$UNIT_SCAN_ROOT" \
        \( -type d \( -name node_modules -o -name .git -o -name .next -o -name dist \) -prune \) -o \
        -type f \( -name '*.service' -o -name '*.timer' \) -print)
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

    # A paired service is represented by its timer row. A timer-less service
    # still ships through this rail, so it needs an explicit manifest owner.
    for service_path in "$UNITS_SYSTEMD_DIR"/*.service; do
        [[ -e "$service_path" ]] || continue
        service_unit="$(basename "$service_path")"
        service_name="${service_unit%.service}"
        [[ -e "$UNITS_SYSTEMD_DIR/$service_name.timer" ]] && continue
        case $'\n'"$seen_units"$'\n' in
            *$'\n'"$service_unit"$'\n'*) ;;
            *) fail "MISSING MANIFEST ROW: $service_unit — timer-less services must have exactly one row in UNITS_MANIFEST.tsv." ;;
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
