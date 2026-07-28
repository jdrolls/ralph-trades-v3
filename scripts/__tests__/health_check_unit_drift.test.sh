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

CATCHUP_DISCOVERY=0
while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -z "${line//[[:space:]]/}" || "$line" == \#* ]] && continue

    FIELD_COUNT="$(awk -F $'\t' '{ print NF }' <<< "$line")"
    [[ "$FIELD_COUNT" == "3" ]] || die "manifest row must have exactly 3 tab-separated fields: $line"

    IFS=$'\t' read -r unit box reason <<< "$line"
    [[ "$box" == "discovery" || "$box" == "live" || "$box" == "both" || "$box" == "none" ]] \
        || die "manifest row has invalid box '$box': $line"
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

echo "PASS ($PASS assertions)"
