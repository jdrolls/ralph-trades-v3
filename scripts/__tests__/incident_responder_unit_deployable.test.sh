#!/usr/bin/env bash
# #1584 — hermetic deploy-plane guard for the active discovery monitoring-only responder.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_DIR="$REPO_ROOT/scripts/systemd"
SERVICE="$SYSTEMD_DIR/ralph-incident-responder.service"
TIMER="$SYSTEMD_DIR/ralph-incident-responder.timer"
FAILURE_HANDLER="$SYSTEMD_DIR/ralph-incident-responder-onfailure@.service"
MANIFEST="$SYSTEMD_DIR/UNITS_MANIFEST.tsv"
SMOKE_AUDIT="$REPO_ROOT/scripts/smoke-audit-timers.sh"
CONTROL_PLANE="$REPO_ROOT/scripts/incident_control_plane.py"
PROVISIONER="$REPO_ROOT/scripts/provision_incident_control_plane.py"
ROLE_MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-14_incident_responder_role.sql"
ROLE_INTEGRATION_TEST="$REPO_ROOT/scripts/test_incident_responder_role_migration.py"
# Historical migration only: Buzz intake code was removed in #2121, the applied
# migration stays in history (no revoke migration is part of that change).
BUZZ_MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-14_incident_responder_buzz_intake.sql"

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
ok() { printf '  ✓ %s\n' "$*"; }

[[ -f "$SERVICE" && -f "$TIMER" && -f "$FAILURE_HANDLER" && -f "$CONTROL_PLANE" && -f "$PROVISIONER" ]] || fail "responder units, control plane, and provisioning helper must live in the deploy plane"
for retired in "$REPO_ROOT/scripts/incident_buzz_consumer.py" "$REPO_ROOT/scripts/incident_buzz_intake.py"; do
    [[ ! -e "$retired" ]] || fail "$(basename "$retired") was removed with Buzz (#2121) and must not return"
done
grep -Fqx '# #1614 active discovery monitoring-only control plane; no remediation is executed.' "$SERVICE" || fail "service comment must identify the active discovery monitoring-only control plane"
grep -Fqx "# #1584 active discovery responder's install-only, non-recursive failure handler; notification-only with no remediation." "$FAILURE_HANDLER" || fail "failure handler comment must identify the active discovery install-only non-recursive handler"
[[ "$(stat -c '%a' "$REPO_ROOT/scripts/incident_responder_service.py")" == "755" ]] || fail "runner must be executable (0755)"
[[ "$(stat -c '%a' "$0")" == "755" ]] || fail "deploy harness must be executable (0755)"
[[ "$(stat -c '%a' "$SMOKE_AUDIT")" == "755" ]] || fail "smoke audit must remain executable (0755)"
[[ -f "$ROLE_MIGRATION" && -f "$ROLE_INTEGRATION_TEST" && -f "$BUZZ_MIGRATION" ]] || fail "responder migrations and owned integration tests are required"
for non_executable in "$SERVICE" "$TIMER" "$FAILURE_HANDLER" "$MANIFEST" "$CONTROL_PLANE" "$PROVISIONER" "$REPO_ROOT/scripts/__tests__/test_incident_responder_service.py" "$REPO_ROOT/scripts/__tests__/test_incident_control_plane.py" "$REPO_ROOT/scripts/__tests__/test_incident_control_plane_provision.py" "$ROLE_MIGRATION" "$ROLE_INTEGRATION_TEST" "$BUZZ_MIGRATION"; do
    [[ "$(stat -c '%a' "$non_executable")" == "644" ]] || fail "$(basename "$non_executable") must be non-executable (0644)"
done
timer_reason='#1614 monitoring-only responder/control plane: trusted intake, containment, leases; no remediation authority'
handler_reason='#1584 monitoring-only responder OnFailure handler; install-only, never independently enabled'
expected_timer=$'ralph-incident-responder.timer\tdiscovery\t'
expected_handler=$'ralph-incident-responder-onfailure@.service\tdiscovery\t'
grep -Fqx "${expected_timer}${timer_reason}" "$MANIFEST" || fail "manifest must assign the monitoring-only responder timer to discovery"
grep -Fqx "${expected_handler}${handler_reason}" "$MANIFEST" || fail "manifest must assign the install-only responder failure handler to discovery"
ok "manifest assigns responder units to discovery with monitoring-only ownership"

bash "$SMOKE_AUDIT" discovery --list-expected | grep -Fqx $'ralph-incident-responder\tSAFE' || fail "responder must be a discovery SAFE timer"
if bash "$SMOKE_AUDIT" live --list-expected | grep -q $'^ralph-incident-responder\t'; then
    fail "responder must be absent from the live expected set"
fi
ok "responder is discovery SAFE and absent from live expected timers"

for unit in "$SERVICE" "$TIMER" "$FAILURE_HANDLER"; do
    if grep -nE '/home/(ubuntu|administrator)|/root/live/ralph-trades-v3' "$unit"; then
        fail "$(basename "$unit") has a hard-coded home"
    fi
done
grep -Fqx 'WorkingDirectory=%h/live/ralph-trades-v3/engine' "$SERVICE" || fail "service must use %h working directory"
grep -Fqx 'EnvironmentFile=%h/live/ralph-trades-v3/engine/.incident-responder.env' "$SERVICE" || fail "service must require the distinct responder-only environment"
if grep -q 'engine/.env' "$SERVICE"; then
    fail "service must not load shared engine environment"
fi
grep -Fqx 'Environment=RALPH_RESPONDER_OWNER_ID=ralph-responder' "$SERVICE" || fail "service must declare exact responder identity"
if grep -q '^Environment=RALPH_RESPONDER_BUZZ_ENV=' "$SERVICE"; then
    fail "service must not reference Buzz intake (retired #1747, removed #2121)"
fi
grep -Fqx 'Environment=RALPH_INCIDENT_CONTROL_ENV=%h/live/ralph-trades-v3/engine/.incident-control-plane.env' "$SERVICE" || fail "service must require the dedicated mode-0600 control-plane config"
grep -Fqx 'Environment=RALPH_RESPONDER_PROVIDER_STATE_FILE=%h/live/ralph-trades-v3/engine/.incident-responder-provider-state' "$SERVICE" || fail "service must read a host-local provider-state file each cycle"
if grep -q '^Environment=RALPH_RESPONDER_PROVIDER_AVAILABLE=' "$SERVICE"; then
    fail "service must not hard-code provider availability"
fi
grep -Fqx 'ExecStart=/usr/bin/flock -n %t/ralph-incident-responder.lock %h/live/ralph-trades-v3/engine/.venv/bin/python %h/live/ralph-trades-v3/scripts/incident_responder_service.py --limit 100 --ttl-seconds 30' "$SERVICE" || fail "service must invoke only the bounded monitoring-only responder CLI"
if grep -Eq '^ExecStart=.*--(apply|execute|live)([ =]|$)' "$SERVICE"; then
    fail "service must not request action-capable mode"
fi
grep -q '^TimeoutStartSec=55$' "$SERVICE" || fail "service runtime must be bounded"
# #1877: transient DB unavailability exits EX_TEMPFAIL (75) without paging; the
# runner escalates to exit 1 from a runtime-dir streak file.
grep -Fqx 'SuccessExitStatus=75' "$SERVICE" || fail "service must treat EX_TEMPFAIL (75) as a non-paging tick (#1877)"
grep -Fqx 'Environment=RALPH_RESPONDER_TEMPFAIL_STATE_FILE=%t/ralph-incident-responder.tempfail-streak' "$SERVICE" || fail "service must give the runner an absolute runtime-dir tempfail streak file (#1877)"
if grep -E '^SuccessExitStatus=' "$SERVICE" | grep -Eqv '^SuccessExitStatus=75$'; then
    fail "service must not treat any exit status other than 75 as success"
fi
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
grep -q -- '--subject %i' "$FAILURE_HANDLER" || fail "failure handler must include the raw failed unit identity (%i)"
# %I path-unescapes '-' to '/', mangling the subject (issue #1747).
if grep -q -- '--subject %I' "$FAILURE_HANDLER"; then
    fail "failure handler must not use the path-unescaped %I specifier"
fi
if grep -q '^OnFailure=' "$FAILURE_HANDLER" || grep -q '^\[Install\]' "$FAILURE_HANDLER"; then
    fail "failure handler must be non-recursive and timer-less"
fi
ok "timer cadence and non-recursive WARNING routing are bounded"

printf 'PASS\n'
