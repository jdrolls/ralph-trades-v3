#!/usr/bin/env bash
# #1584 — hermetic deployability/inertness guard for the incident observer.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_DIR="$REPO_ROOT/scripts/systemd"
SERVICE="$SYSTEMD_DIR/ralph-incident-observer.service"
TIMER="$SYSTEMD_DIR/ralph-incident-observer.timer"
MANIFEST="$SYSTEMD_DIR/UNITS_MANIFEST.tsv"
SMOKE_AUDIT="$REPO_ROOT/scripts/smoke-audit-timers.sh"

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
ok() { printf '  ✓ %s\n' "$*"; }

[[ -f "$SERVICE" && -f "$TIMER" ]] || fail "paired observer units must live in scripts/systemd/"
[[ ! -e "$REPO_ROOT/scripts/ralph-incident-observer.service" && ! -e "$REPO_ROOT/scripts/ralph-incident-observer.timer" ]] || fail "stale top-level unit copy would evade deployment"
ok "paired units are in the deploy plane"

grep -q '^ralph-incident-observer.timer'$'\t''none'$'\t' "$MANIFEST" || fail "manifest must retain box=none until schema-before-enable ordering is approved"
ok "manifest registers an explicitly inert timer"

if bash "$SMOKE_AUDIT" live --list-expected | grep -q $'^ralph-incident-observer\t'; then
    fail "inert observer must not be smoke-audit expected/force-run before schema activation"
fi
ok "inert observer is absent from active SAFE/HEAVY/DENY smoke audit lists"

grep -q '%h/live/ralph-trades-v3' "$SERVICE" || fail "service must use deploy-account-relative paths"
for unit in "$SERVICE" "$TIMER"; do
    if grep -nE '/home/(ubuntu|administrator)|/root/live/ralph-trades-v3' "$unit"; then
        fail "$(basename "$unit") has a hard-coded home path"
    fi
done
ok "service uses %h and neither unit hard-codes a home"

grep -q '^EnvironmentFile=-%h/live/ralph-trades-v3/engine/.env$' "$SERVICE" || fail "service must load engine EnvironmentFile"
grep -q '%h/live/ralph-trades-v3/engine/.venv/bin/python' "$SERVICE" || fail "service must use the engine virtualenv Python"
grep -q '^ExecStart=/usr/bin/flock -n %t/ralph-incident-observer.lock ' "$SERVICE" || fail "service must take a nonblocking runtime lock"
grep -q '^TimeoutStartSec=55$' "$SERVICE" || fail "service must have a bounded runtime"
ok "service has env, venv Python, nonblocking lock, and bounded runtime"

grep -q '^OnUnitInactiveSec=73s$' "$TIMER" || fail "timer must use its off-boundary 73-second cadence"
grep -q '^Persistent=false$' "$TIMER" || fail "timer must not boot-catch-up before an operator observes activation"
grep -q 'scripts/migrate_2026-08-13_incident_observer.sql' "$SERVICE" || fail "service must document schema application before enablement"
grep -q 'systemctl --user daemon-reload && systemctl --user enable --now ralph-incident-observer.timer' "$SERVICE" || fail "service must provide explicit manual activation command"
ok "timer remains inert pending schema-first manual activation"

printf 'PASS\n'
