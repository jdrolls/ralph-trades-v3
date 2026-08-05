#!/usr/bin/env bash
# Verify that scripts/systemd timer units and their manifest stay in sync.
# There is deliberately no location allowlist: a unit the deploy rail must not
# touch declares none or system:* in the manifest, not a location outside this directory (#1421 AC-4).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNITS_SYSTEMD_DIR="${UNITS_SYSTEMD_DIR:-$REPO_ROOT/scripts/systemd}"
UNITS_MANIFEST_FILE="${UNITS_MANIFEST_FILE:-$UNITS_SYSTEMD_DIR/UNITS_MANIFEST.tsv}"
UNIT_SCAN_ROOT="${UNIT_SCAN_ROOT:-$REPO_ROOT}"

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
if [[ ! -d "$UNIT_SCAN_ROOT" ]]; then
    fail "UNIT SCAN ROOT MISSING: $UNIT_SCAN_ROOT"
fi

# Read the manifest before scanning paths so system-scope units can be checked
# against the HOME of their named box. Row validation below remains authoritative.
manifest_unit_boxes=""
if [[ -f "$UNITS_MANIFEST_FILE" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
        IFS=$'\t' read -r unit _ <<< "$line"
        [[ -z "${unit//[[:space:]]/}" || "$unit" == \#* ]] && continue
        remainder="${line#*$'\t'}"
        box="${remainder%%$'\t'*}"
        manifest_unit_boxes+="$unit"$'\t'"$box"$'\n'
    done < "$UNITS_MANIFEST_FILE"
fi

box_for_unit() {
    local candidate="$1" lookup_unit lookup_box
    while IFS=$'\t' read -r lookup_unit lookup_box; do
        [[ "$lookup_unit" == "$candidate" ]] && { printf '%s\n' "$lookup_box"; return 0; }
    done <<< "$manifest_unit_boxes"

    case "$candidate" in
        *.service)
            candidate="${candidate%.service}.timer"
            while IFS=$'\t' read -r lookup_unit lookup_box; do
                [[ "$lookup_unit" == "$candidate" ]] && { printf '%s\n' "$lookup_box"; return 0; }
            done <<< "$manifest_unit_boxes"
            ;;
    esac
    return 0
}

# User units must use %h; system-scope rows must use their named box's absolute
# HOME. Comments are deliberately exempt so unit-history notes remain accurate.
if [[ -d "$UNITS_SYSTEMD_DIR" ]]; then
    while IFS= read -r unit_path; do
        [[ -n "$unit_path" ]] || continue
        unit_basename="$(basename "$unit_path")"
        unit_box="$(box_for_unit "$unit_basename")"
        line_number=0
        while IFS= read -r line || [[ -n "$line" ]]; do
            line_number=$((line_number + 1))
            [[ "$line" =~ ^[[:space:]]*# ]] && continue
            case "$unit_box" in
                system:live) expected_home="/home/ubuntu"; system_box_name="live" ;;
                system:discovery) expected_home="/root"; system_box_name="discovery" ;;
                *) expected_home=""; system_box_name="" ;;
            esac
            if [[ -n "$expected_home" ]]; then
                if [[ "$line" == *%h* ]]; then
                    fail "%h IN SYSTEM-SCOPE UNIT: $unit_basename line $line_number — the system manager expands %h to /root regardless of User=; use the absolute $expected_home path"
                fi
                # Match the WHOLE absolute path, not just its home prefix. Matching
                # the prefix alone let `/home/ubuntu/../../tmp` read as correctly
                # pinned (Forge review, HIGH): the prefix compares equal while the
                # path resolves outside HOME entirely. Any `..` component is a
                # rejection on its own — a unit has no legitimate reason to climb
                # out of the account it is pinned to.
                while IFS= read -r offending_path; do
                    [[ -n "$offending_path" ]] || continue
                    if [[ "$offending_path" == *"/../"* || "$offending_path" == */.. ]]; then
                        fail "SYSTEM UNIT PATH ESCAPES $expected_home VIA '..': $unit_basename line $line_number: $offending_path — write the resolved absolute path under $expected_home"
                        continue
                    fi
                    [[ "$offending_path" == "$expected_home" || "$offending_path" == "$expected_home"/* ]] && continue
                    fail "SYSTEM UNIT PATH NOT ROOTED AT $expected_home: $unit_basename line $line_number: $offending_path — manifest box $unit_box installs on $system_box_name, whose HOME is $expected_home"
                done < <(printf '%s\n' "$line" | grep -oE '(/home/[a-z][a-z0-9_-]*|/root)([^[:space:]"'"'"']*)' || true)
            else
                offending_path="$(printf '%s\n' "$line" | grep -oE '(/home/[a-z][a-z0-9_-]*|/root)/live/ralph-trades-v3' | head -1 || true)"
                [[ -n "$offending_path" ]] || continue
                fail "ABSOLUTE HOME-ROOTED REPO PATH: $unit_basename line $line_number: $offending_path — use %h"
            fi
        done < "$unit_path"
    done < <(find "$UNITS_SYSTEMD_DIR" -type f \( -name '*.service' -o -name '*.timer' \) -print)
fi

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
            discovery|live|both|none|system:live|system:discovery) ;;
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
            *) fail "MISSING MANIFEST ROW: $unit — add a row to UNITS_MANIFEST.tsv (box = discovery|live|both|none|system:live|system:discovery); a deliberately-inert unit uses 'none' with a reason, never omission." ;;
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
