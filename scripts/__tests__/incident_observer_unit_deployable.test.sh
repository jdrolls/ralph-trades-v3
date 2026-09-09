#!/usr/bin/env bash
# #1584 — hermetic live deployment guard for the monitoring-only incident observer.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_DIR="$REPO_ROOT/scripts/systemd"
SERVICE="$SYSTEMD_DIR/ralph-incident-observer.service"
TIMER="$SYSTEMD_DIR/ralph-incident-observer.timer"
FAILURE_HANDLER="$SYSTEMD_DIR/ralph-incident-observer-onfailure@.service"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-13_incident_observer.sql"
PREFLIGHT="$REPO_ROOT/scripts/incident_observer_preflight.py"
MANIFEST="$SYSTEMD_DIR/UNITS_MANIFEST.tsv"
SMOKE_AUDIT="$REPO_ROOT/scripts/smoke-audit-timers.sh"

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
ok() { printf '  ✓ %s\n' "$*"; }

[[ -f "$SERVICE" && -f "$TIMER" && -f "$FAILURE_HANDLER" && -f "$PREFLIGHT" ]] || fail "observer units, preflight, and failure handler must live in the deploy plane"
[[ ! -e "$REPO_ROOT/scripts/ralph-incident-observer.service" && ! -e "$REPO_ROOT/scripts/ralph-incident-observer.timer" && ! -e "$REPO_ROOT/scripts/ralph-incident-observer-onfailure@.service" ]] || fail "stale top-level unit copy would evade deployment"
ok "observer units and failure handler are in the deploy plane"

grep -q '^ralph-incident-observer.timer'$'\t''live'$'\t' "$MANIFEST" || fail "manifest must deploy the observer timer to live"
grep -q '^ralph-incident-observer-onfailure@.service'$'\t''live'$'\t' "$MANIFEST" || fail "manifest must deploy the timer-less failure handler to live"
ok "manifest deploys the observer and its failure handler to live"

bash "$SMOKE_AUDIT" live --list-expected | grep -qx $'ralph-incident-observer\tSAFE' || fail "live observer must be SAFE smoke-audit expected"
if bash "$SMOKE_AUDIT" discovery --list-expected | grep -q $'^ralph-incident-observer\t'; then
    fail "observer must not be registered on discovery"
fi
ok "observer is live SAFE and absent from discovery"

grep -q '%h/live/ralph-trades-v3' "$SERVICE" || fail "service must use deploy-account-relative paths"
for unit in "$SERVICE" "$TIMER" "$FAILURE_HANDLER"; do
    if grep -nE '/home/(ubuntu|administrator)|/root/live/ralph-trades-v3' "$unit"; then
        fail "$(basename "$unit") has a hard-coded home path"
    fi
done
ok "service uses %h and neither unit hard-codes a home"

grep -q '^EnvironmentFile=-%h/live/ralph-trades-v3/engine/.env$' "$SERVICE" || fail "service must load engine EnvironmentFile"
grep -Fxq 'ExecStartPre=%h/live/ralph-trades-v3/engine/.venv/bin/python %h/live/ralph-trades-v3/scripts/incident_observer_preflight.py' "$SERVICE" || fail "service must fail through the exact schema preflight before every run"
if grep -q '^ExecCondition=' "$SERVICE"; then
    fail "schema drift must fail the service and trigger OnFailure, not silently skip through ExecCondition"
fi
grep -Fq 'from incident_observer import _db_connect' "$PREFLIGHT" || fail "preflight must share incident observer DB connection settings"
grep -Fq 'FACTS_SQL' "$PREFLIGHT" || fail "preflight must contain its read-only catalog query"
grep -q '%h/live/ralph-trades-v3/engine/.venv/bin/python' "$SERVICE" || fail "service must use the engine virtualenv Python"
grep -q '^ExecStart=/usr/bin/flock -n %t/ralph-incident-observer.lock ' "$SERVICE" || fail "service must take a nonblocking runtime lock"
grep -Fq '%h/live/ralph-trades-v3/scripts/incident_observer.py --limit 500' "$SERVICE" || fail "service must run only the bounded incident observer projection command"
if grep -Eq '^ExecStart=.*--(apply|execute|live)([ =]|$)' "$SERVICE"; then
    fail "observer command must not request an action-capable mode"
fi
grep -q '^TimeoutStartSec=55$' "$SERVICE" || fail "service must have a bounded runtime"
ok "service has env, venv Python, nonblocking lock, bounded runtime, and monitoring-only command"

grep -q '^OnFailure=ralph-incident-observer-onfailure@%n.service$' "$SERVICE" || fail "failed observer must wire its templated failure handler"
grep -q '^OnFailureJobMode=replace$' "$SERVICE" || fail "failure hook must use bounded replacement job mode"
grep -q '^Type=oneshot$' "$FAILURE_HANDLER" || fail "failure handler must be a oneshot"
grep -q '^EnvironmentFile=-%h/live/ralph-trades-v3/engine/.env$' "$FAILURE_HANDLER" || fail "failure handler must load notification credentials from engine EnvironmentFile"
grep -q '^ExecStart=%h/live/ralph-trades-v3/scripts/notify.sh ' "$FAILURE_HANDLER" || fail "failure handler must invoke the approved notify.sh chokepoint through %h"
grep -q -- '--severity WARNING' "$FAILURE_HANDLER" || fail "failure handler must notify at WARNING"
grep -q -- '--subject %i' "$FAILURE_HANDLER" || fail "failure handler must include the raw failed unit identity (%i)"
# %I path-unescapes '-' to '/', mangling the subject (issue #1747).
if grep -q -- '--subject %I' "$FAILURE_HANDLER"; then
    fail "failure handler must not use the path-unescaped %I specifier"
fi
if grep -q '^OnFailure=' "$FAILURE_HANDLER"; then
    fail "failure handler must not wire another OnFailure hook"
fi
if grep -q '^\[Install\]' "$FAILURE_HANDLER"; then
    fail "failure handler must not be independently enabled"
fi
ok "failed observer routes WARNING notification through a non-recursive install-only handler"

grep -q '^OnBootSec=73s$' "$TIMER" || fail "timer must use its 73-second initial delay"
grep -q '^OnUnitInactiveSec=73s$' "$TIMER" || fail "timer must use its off-boundary 73-second cadence"
grep -q '^Persistent=false$' "$TIMER" || fail "timer must not boot-catch-up"
grep -q 'scripts/migrate_2026-08-13_incident_observer.sql' "$SERVICE" || fail "service must retain tested schema application documentation"
grep -Fq 'sudo -n -u postgres psql -d ralph -v ON_ERROR_STOP=1 -f scripts/migrate_2026-08-13_incident_observer.sql' "$SERVICE" || fail "service must document the verified peer-auth postgres migration invocation"
grep -Fq 'sudo -n -u postgres psql -d ralph -v ON_ERROR_STOP=1 -f scripts/migrate_2026-08-13_incident_observer.sql' "$MIGRATION" || fail "migration must document the verified peer-auth postgres invocation"
if grep -Fq 'psql -h 127.0.0.1 -d ralph' "$SERVICE" "$MIGRATION"; then
    fail "activation documentation must not retain the failed TCP postgres path"
fi
grep -q "current_user <> 'postgres'" "$MIGRATION" || fail "migration must reject the runtime role before DDL"
grep -q "pg_has_role('ralph', 'postgres', 'MEMBER')" "$MIGRATION" || fail "migration must reject ralph membership in the owner role"
grep -Fq 'ALTER TABLE public.alert_fires OWNER TO postgres;' "$MIGRATION" || fail "migration must transfer alert_fires ownership before runtime grants"
grep -Fq 'ALTER SEQUENCE public.alert_fires_id_seq OWNER TO postgres;' "$MIGRATION" || fail "migration must transfer alert_fires sequence ownership before runtime grants"
grep -Fq "RAISE EXCEPTION 'alert_fires table must be owned by postgres after migration';" "$MIGRATION" || fail "migration must assert final alert_fires ownership"
grep -Fq "RAISE EXCEPTION 'alert_fires_id_seq sequence must be owned by postgres after migration';" "$MIGRATION" || fail "migration must assert final alert_fires sequence ownership"
grep -Fq 'GRANT SELECT, INSERT ON TABLE alert_fires TO ralph;' "$MIGRATION" || fail "migration must preserve notify writer and observer reader access"
grep -Fq 'GRANT USAGE ON SEQUENCE alert_fires_id_seq TO ralph;' "$MIGRATION" || fail "migration must grant notify serial allocation without sequence read/update"
grep -Fq '{ "table": "alert_fires", "privileges": ["SELECT", "INSERT"] }' "$REPO_ROOT/scripts/runtime_privilege_manifest.json" || fail "runtime manifest must declare alert_fires reader/writer access"
grep -q 'systemctl --user daemon-reload && systemctl --user enable --now ralph-incident-observer.timer' "$SERVICE" || fail "service must provide the tested activation command"
if grep -R -q 'api\.telegram\.org' "$SERVICE" "$TIMER" "$FAILURE_HANDLER"; then
    fail "observer units must not call Telegram directly"
fi
ok "timer is deployable on live with a 73-second non-persistent cadence, peer-auth documentation, and notify.sh-only failure routing"

printf 'PASS\n'
