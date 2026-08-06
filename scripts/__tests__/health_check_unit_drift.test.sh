#!/usr/bin/env bash
# issue #1199 — Hermetic coverage for health-check.sh's systemd unit-install
# drift helpers and the checked-in manifest. Sources pure helpers only; never
# invokes PostgreSQL, systemd, Telegram, or a live host.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/health-check.sh"
MANIFEST="$REPO_ROOT/scripts/systemd/UNITS_MANIFEST.tsv"
PASS=0

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }

[[ -f "$SCRIPT" ]] || die "health-check script not found: $SCRIPT"
[[ -f "$MANIFEST" ]] || die "unit manifest not found: $MANIFEST"

# health-check.sh returns immediately when sourced, exposing pure helpers and
# avoiding every production integration.
# shellcheck disable=SC1090
source "$SCRIPT"

RESULT="$(unit_install_drift_alert '' discovery)"
[[ -z "$RESULT" ]] || die "empty missing list must be silent; got: $RESULT"
ok "empty missing list is silent"

RESULT="$(unit_install_drift_alert $' \t  \n' discovery)"
[[ -z "$RESULT" ]] || die "whitespace-only missing list must be silent; got: $RESULT"
ok "whitespace-only missing list is silent"

RESULT="$(unit_install_drift_alert 'ralph-weekend-refresh.timer' unknown)"
[[ -z "$RESULT" ]] || die "unknown box must be fail-safe silent; got: $RESULT"
ok "unknown box is silent"

RESULT="$(unit_install_drift_alert 'ralph-weekend-refresh.timer' '')"
[[ -z "$RESULT" ]] || die "empty box must be fail-safe silent; got: $RESULT"
ok "empty box is silent"

RESULT="$(unit_install_drift_alert 'ralph-weekend-refresh.timer' discovery)"
[[ "$RESULT" == *"SYSTEMD UNIT DRIFT - 1 unit(s)"* && "$RESULT" == *"ralph-weekend-refresh.timer"* && "$RESULT" == *"discovery"* && "$RESULT" == *"systemctl --user enable --now"* && "$RESULT" == *"issue #1199"* ]] \
    || die "single-unit alert must include count, unit, box, remediation, and issue; got: $RESULT"
ok "single discovery unit alerts with remediation"

RESULT="$(unit_install_drift_alert $'ralph-a.timer   ralph-b.timer\tralph-c.timer' live)"
[[ "$RESULT" == *"3 unit(s)"* && "$RESULT" == *"ralph-a.timer"* && "$RESULT" == *"ralph-b.timer"* && "$RESULT" == *"ralph-c.timer"* ]] \
    || die "three-unit alert must word-split and name every unit; got: $RESULT"
ok "internal whitespace produces a three-unit alert"

RALPH_BOX=live
RESULT="$(detect_ralph_box)"
unset RALPH_BOX
[[ "$RESULT" == "live" ]] || die "RALPH_BOX=live must override detection; got: $RESULT"
ok "live RALPH_BOX override wins"

RALPH_BOX=discovery
RESULT="$(detect_ralph_box)"
unset RALPH_BOX
[[ "$RESULT" == "discovery" ]] || die "RALPH_BOX=discovery must override detection; got: $RESULT"
ok "discovery RALPH_BOX override wins"

# The closed set of manifest box values is DERIVED from check-units-manifest.sh,
# never re-typed here. This file used to carry its own hardcoded copy, so adding
# `system:live` in the checker left this suite asserting the old vocabulary and
# failing a manifest the checker accepted — the same two-registries/divergent-
# vocabulary trap #1421 fixed between the manifest and the deploy rail. Extraction
# failure is fatal, not a silent fallback.
VALID_BOX_PATTERN="|$(
    sed -n 's/^[[:space:]]*\(discovery|live|both|none[^)]*\))[[:space:]]*;;.*$/\1/p' \
        "$REPO_ROOT/scripts/check-units-manifest.sh" | head -1
)|"
[[ "$VALID_BOX_PATTERN" == "|discovery|live|both|none"*"|" ]] \
    || die "could not derive the valid box set from check-units-manifest.sh (got '$VALID_BOX_PATTERN')"
ok "valid manifest box set derived from the checker: ${VALID_BOX_PATTERN//|/ }"

CATCHUP_DISCOVERY=0
while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -z "${line//[[:space:]]/}" || "$line" == \#* ]] && continue

    FIELD_COUNT="$(awk -F $'\t' '{ print NF }' <<< "$line")"
    [[ "$FIELD_COUNT" == "3" ]] || die "manifest row must have exactly 3 tab-separated fields: $line"

    IFS=$'\t' read -r unit box reason <<< "$line"
    [[ "$VALID_BOX_PATTERN" == *"|$box|"* ]] \
        || die "manifest row has invalid box '$box' (valid: ${VALID_BOX_PATTERN//|/ }): $line"
    [[ -f "$REPO_ROOT/scripts/systemd/$unit" ]] \
        || die "manifest unit does not exist: $unit"
    [[ -n "$reason" ]] || die "manifest row has empty reason: $line"

    if [[ "$unit" == "ralph-weekend-refresh-catchup.timer" && "$box" == "discovery" ]]; then
        CATCHUP_DISCOVERY=1
    fi
done < "$MANIFEST"
ok "manifest rows have valid fields, boxes, files, and reasons"

[[ "$CATCHUP_DISCOVERY" == "1" ]] \
    || die "manifest must assign ralph-weekend-refresh-catchup.timer to discovery"
ok "catchup timer is pinned to discovery"

CHECKER="$REPO_ROOT/scripts/check-units-manifest.sh"
[[ -f "$CHECKER" ]] || die "units manifest checker not found: $CHECKER"

TEMP_DIRS=""
cleanup_temp_dirs() {
    local temp_dir
    [[ -n "$TEMP_DIRS" ]] || return 0
    while IFS= read -r temp_dir; do
        [[ -n "$temp_dir" ]] || continue
        rm -rf "$temp_dir"
    done <<< "$TEMP_DIRS"
}
trap cleanup_temp_dirs EXIT

new_temp_tree() {
    TEMP_TREE="$(mktemp -d)" || die "could not create temporary systemd tree"
    TEMP_DIRS+="$TEMP_TREE"$'\n'
    cp -R "$REPO_ROOT/scripts/systemd/." "$TEMP_TREE/"
}

RC=0
CHECK_OUTPUT="$(
    cd "$REPO_ROOT"
    bash scripts/check-units-manifest.sh
)" || RC=$?
[[ "$RC" == "0" ]] || die "checker must pass against the real repo tree (rc=$RC): $CHECK_OUTPUT"
ok "units manifest checker passes against the real repo tree"

shopt -s nullglob
TIMER_PATHS=("$REPO_ROOT/scripts/systemd/"*.timer)
shopt -u nullglob
for timer_path in "${TIMER_PATHS[@]}"; do
    unit="$(basename "$timer_path")"
    ROW_COUNT="$(awk -F $'\t' -v unit="$unit" '!/^#/ && NF && $1 == unit { count++ } END { print count + 0 }' "$MANIFEST")"
    [[ "$ROW_COUNT" == "1" ]] || die "every timer must have exactly one manifest row; $unit has $ROW_COUNT"
done
ok "every systemd timer has exactly one manifest row"

ARCHETYPE_BOX="$(awk -F $'\t' '$1 == "ralph-archetype-verify.timer" { print $2 }' "$MANIFEST")"
[[ "$ARCHETYPE_BOX" == "live" ]] \
    || die "ralph-archetype-verify.timer must be assigned to live; got: $ARCHETYPE_BOX"
ok "archetype verify timer is pinned to live"

new_temp_tree
awk -F $'\t' '$1 != "ralph-archetype-verify.timer"' "$TEMP_TREE/UNITS_MANIFEST.tsv" > "$TEMP_TREE/manifest.tmp"
mv "$TEMP_TREE/manifest.tmp" "$TEMP_TREE/UNITS_MANIFEST.tsv"
RC=0
CHECK_OUTPUT="$(
    UNITS_SYSTEMD_DIR="$TEMP_TREE" UNITS_MANIFEST_FILE="$TEMP_TREE/UNITS_MANIFEST.tsv" bash "$CHECKER"
)" || RC=$?
[[ "$RC" != "0" && "$CHECK_OUTPUT" == *"ralph-archetype-verify.timer"* ]] \
    || die "deleted manifest row must fail and name ralph-archetype-verify.timer (rc=$RC): $CHECK_OUTPUT"
ok "deleted manifest row fails loudly"

new_temp_tree
touch "$TEMP_TREE/ralph-mutation-probe.timer"
RC=0
CHECK_OUTPUT="$(
    UNITS_SYSTEMD_DIR="$TEMP_TREE" UNITS_MANIFEST_FILE="$TEMP_TREE/UNITS_MANIFEST.tsv" bash "$CHECKER"
)" || RC=$?
[[ "$RC" != "0" && "$CHECK_OUTPUT" == *"ralph-mutation-probe.timer"* ]] \
    || die "unlisted timer must fail and name ralph-mutation-probe.timer (rc=$RC): $CHECK_OUTPUT"
ok "unlisted timer fails loudly"

new_temp_tree
awk -F $'\t' 'BEGIN { OFS = FS } $1 == "ralph-archetype-verify.timer" { $2 = "elsewhere" } { print }' \
    "$TEMP_TREE/UNITS_MANIFEST.tsv" > "$TEMP_TREE/manifest.tmp"
mv "$TEMP_TREE/manifest.tmp" "$TEMP_TREE/UNITS_MANIFEST.tsv"
RC=0
CHECK_OUTPUT="$(
    UNITS_SYSTEMD_DIR="$TEMP_TREE" UNITS_MANIFEST_FILE="$TEMP_TREE/UNITS_MANIFEST.tsv" bash "$CHECKER"
)" || RC=$?
[[ "$RC" != "0" ]] || die "invalid box literal must fail (rc=$RC): $CHECK_OUTPUT"
ok "invalid box literal fails"

new_temp_tree
awk -F $'\t' 'BEGIN { OFS = FS } $1 == "ralph-archetype-verify.timer" { $3 = "" } { print }' \
    "$TEMP_TREE/UNITS_MANIFEST.tsv" > "$TEMP_TREE/manifest.tmp"
mv "$TEMP_TREE/manifest.tmp" "$TEMP_TREE/UNITS_MANIFEST.tsv"
RC=0
CHECK_OUTPUT="$(
    UNITS_SYSTEMD_DIR="$TEMP_TREE" UNITS_MANIFEST_FILE="$TEMP_TREE/UNITS_MANIFEST.tsv" bash "$CHECKER"
)" || RC=$?
[[ "$RC" != "0" ]] || die "empty reason must fail (rc=$RC): $CHECK_OUTPUT"
ok "empty reason fails"

new_temp_tree
RC=0
CHECK_OUTPUT="$(
    UNITS_SYSTEMD_DIR="$TEMP_TREE" UNITS_MANIFEST_FILE="$TEMP_TREE/UNITS_MANIFEST.tsv" bash "$CHECKER"
)" || RC=$?
[[ "$RC" == "0" ]] || die "unmodified temporary tree must pass (rc=$RC): $CHECK_OUTPUT"
ok "unmodified temporary tree passes"

echo "PASS ($PASS assertions)"
