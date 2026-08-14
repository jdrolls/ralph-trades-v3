#!/usr/bin/env bash
# #1584 — hermetic deploy-plane guard for the inert monitoring-only responder.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_DIR="$REPO_ROOT/scripts/systemd"
SERVICE="$SYSTEMD_DIR/ralph-incident-responder.service"
TIMER="$SYSTEMD_DIR/ralph-incident-responder.timer"
FAILURE_HANDLER="$SYSTEMD_DIR/ralph-incident-responder-onfailure@.service"
MANIFEST="$SYSTEMD_DIR/UNITS_MANIFEST.tsv"
SMOKE_AUDIT="$REPO_ROOT/scripts/smoke-audit-timers.sh"
ROLE_MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-14_incident_responder_role.sql"
ROLE_INTEGRATION_TEST="$REPO_ROOT/scripts/test_incident_responder_role_migration.py"

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
ok() { printf '  ✓ %s\n' "$*"; }

[[ -f "$SERVICE" && -f "$TIMER" && -f "$FAILURE_HANDLER" ]] || fail "responder units must live in the deploy plane"
[[ "$(stat -c '%a' "$REPO_ROOT/scripts/incident_responder_service.py")" == "755" ]] || fail "runner must be executable (0755)"
[[ "$(stat -c '%a' "$0")" == "755" ]] || fail "deploy harness must be executable (0755)"
[[ "$(stat -c '%a' "$SMOKE_AUDIT")" == "755" ]] || fail "smoke audit must remain executable (0755)"
[[ -f "$ROLE_MIGRATION" && -f "$ROLE_INTEGRATION_TEST" ]] || fail "responder role migration and owned integration test are required"
for non_executable in "$SERVICE" "$TIMER" "$FAILURE_HANDLER" "$MANIFEST" "$REPO_ROOT/scripts/__tests__/test_incident_responder_service.py" "$ROLE_MIGRATION" "$ROLE_INTEGRATION_TEST"; do
    [[ "$(stat -c '%a' "$non_executable")" == "644" ]] || fail "$(basename "$non_executable") must be non-executable (0644)"
done
inert_reason='responder service stays inert until distinct ralph_responder role/secret and exact least-privilege lease grants are applied and live-verified'
expected_timer=$'ralph-incident-responder.timer\tnone\t#1584 '
expected_handler=$'ralph-incident-responder-onfailure@.service\tnone\t#1584 '
grep -Fqx "${expected_timer}${inert_reason}" "$MANIFEST" || fail "manifest must keep responder timer inert"
grep -Fqx "${expected_handler}${inert_reason}" "$MANIFEST" || fail "manifest must keep timer-less failure handler inert"
ok "manifest keeps responder units inert pending distinct credentials and grants"

for box in discovery live; do
    if bash "$SMOKE_AUDIT" "$box" --list-expected | grep -q $'^ralph-incident-responder\t'; then
        fail "responder must be absent from $box expected set"
    fi
done
ok "responder is absent from discovery and live expected sets"

for unit in "$SERVICE" "$TIMER" "$FAILURE_HANDLER"; do
    if grep -nE '/home/(ubuntu|administrator)|/root/live/ralph-trades-v3' "$unit"; then
        fail "$(basename "$unit") has a hard-coded home"
    fi
done
grep -q '^WorkingDirectory=%h/live/ralph-trades-v3/engine$' "$SERVICE" || fail "service must use %h working directory"
grep -q '^EnvironmentFile=%h/live/ralph-trades-v3/engine/.incident-responder.env$' "$SERVICE" || fail "service must require responder-only environment"
if grep -q 'engine/.env' "$SERVICE"; then
    fail "service must not load shared engine environment"
fi
grep -q '^Environment=RALPH_RESPONDER_OWNER_ID=ralph-responder$' "$SERVICE" || fail "service must declare exact responder identity"
grep -q '^ExecStart=/usr/bin/flock -n %t/ralph-incident-responder.lock ' "$SERVICE" || fail "service must use nonblocking flock"
grep -Fq '%h/live/ralph-trades-v3/engine/.venv/bin/python' "$SERVICE" || fail "service must use engine virtualenv"
grep -Fq '%h/live/ralph-trades-v3/scripts/incident_responder_service.py --limit 100 --ttl-seconds 30' "$SERVICE" || fail "service must invoke only bounded responder CLI"
if grep -Eq '^ExecStart=.*--(apply|execute|live)([ =]|$)' "$SERVICE"; then
    fail "service must not request action-capable mode"
fi
grep -q '^TimeoutStartSec=55$' "$SERVICE" || fail "service runtime must be bounded"
ok "service has bounded monitoring-only identity and command"

grep -q '^Description=Ralph monitoring-only incident responder, every 11 seconds (#1584)$' "$TIMER" || fail "timer description must state 11-second cadence"
grep -q '^OnBootSec=11s$' "$TIMER" || fail "timer must use 11-second initial delay"
grep -q '^OnUnitInactiveSec=11s$' "$TIMER" || fail "timer must use 11-second cadence"
grep -q '^AccuracySec=1s$' "$TIMER" || fail "timer accuracy must keep scheduled claims below 15 seconds"
grep -q '^Persistent=false$' "$TIMER" || fail "timer must not catch up persistently"
grep -q '^OnFailure=ralph-incident-responder-onfailure@%n.service$' "$SERVICE" || fail "service must route failures"
grep -q '^OnFailureJobMode=replace$' "$SERVICE" || fail "failure route must replace prior job"
grep -q '^Type=oneshot$' "$FAILURE_HANDLER" || fail "failure handler must be oneshot"
grep -q '^ExecStart=%h/live/ralph-trades-v3/scripts/notify.sh ' "$FAILURE_HANDLER" || fail "failure handler must call notify chokepoint only"
grep -q -- '--severity WARNING' "$FAILURE_HANDLER" || fail "failure handler must be WARNING"
if grep -q '^OnFailure=' "$FAILURE_HANDLER" || grep -q '^\[Install\]' "$FAILURE_HANDLER"; then
    fail "failure handler must be non-recursive and timer-less"
fi
ok "timer cadence and non-recursive WARNING routing are bounded"

printf 'PASS\n'
