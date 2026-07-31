#!/usr/bin/env bash
# issue #1224 — Hermetic guard for payout-eligibility systemd unit deployability.
# This checks only checked-out files; it never contacts a database, host, or systemd.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_DIR="$REPO_ROOT/scripts/systemd"
SERVICE="$SYSTEMD_DIR/ralph-payout-eligibility.service"
TIMER="$SYSTEMD_DIR/ralph-payout-eligibility.timer"
MANIFEST="$SYSTEMD_DIR/UNITS_MANIFEST.tsv"
SMOKE_AUDIT="$REPO_ROOT/scripts/smoke-audit-timers.sh"
DEPLOY_CONSEQUENCE="unregistered → installed with enable_mode=none on both boxes → units_failed=1 → the payout-eligibility alert stays inert exactly as in #1224"
PASS=0

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }

# The deployment installer reads only scripts/systemd/, not scripts/.
[[ -f "$SERVICE" && -f "$TIMER" ]] \
    || die "payout-eligibility units absent from scripts/systemd/ → autodeploy will never install them → the payout-eligibility alert never fires"
ok "payout-eligibility units live in scripts/systemd/"

[[ ! -e "$REPO_ROOT/scripts/ralph-payout-eligibility.service" && ! -e "$REPO_ROOT/scripts/ralph-payout-eligibility.timer" ]] \
    || die "stale top-level payout-eligibility unit copy exists → an editor can update the undeployed copy → autodeploy keeps installing stale eligibility-alert configuration"
ok "no stale top-level payout-eligibility unit copies remain"

[[ -f "$MANIFEST" ]] \
    || die "unit manifest missing → autodeploy cannot classify or install the payout-eligibility timer → the eligibility alert remains inert"
MANIFEST_FOUND=0
MANIFEST_BOX=""
while IFS=$'\t' read -r unit box reason; do
    [[ -z "${unit//[[:space:]]/}" || "$unit" == \#* ]] && continue
    [[ "$unit" == "ralph-payout-eligibility.timer" ]] || continue

    [[ "$MANIFEST_FOUND" == "0" ]] \
        || die "payout-eligibility timer has duplicate manifest rows → deployment target is ambiguous → the eligibility alert can be installed on the wrong box"
    MANIFEST_FOUND=1
    MANIFEST_BOX="$box"
    [[ "$box" == "discovery" || "$box" == "live" || "$box" == "both" || "$box" == "none" ]] \
        || die "payout-eligibility timer manifest box '$box' is invalid → autodeploy cannot route the eligibility alert predictably"
    [[ "$box" == "live" ]] \
        || die "payout-eligibility timer manifest box is '$box', not 'live' → its money-path database is on ralph-live, so autodeploy will not install the alert where it can query that database"
done < "$MANIFEST"
[[ "$MANIFEST_FOUND" == "1" ]] \
    || die "payout-eligibility timer is absent from UNITS_MANIFEST.tsv → autodeploy will never install it → the eligibility alert remains inert exactly as in #1224"
ok "payout-eligibility timer is declared for ralph-live"

[[ -f "$SMOKE_AUDIT" ]] \
    || die "smoke-audit ownership source missing → $DEPLOY_CONSEQUENCE"
if ! SMOKE_LIVE_EXPECTED="$(bash "$SMOKE_AUDIT" live --list-expected)"; then
    die "could not query live smoke-audit ownership → $DEPLOY_CONSEQUENCE"
fi
if ! printf '%s\n' "$SMOKE_LIVE_EXPECTED" | grep -q $'^ralph-payout-eligibility\tSAFE$'; then
    die "payout-eligibility timer is not registered as SAFE for live in smoke-audit-timers.sh → autodeploy assigns enable_mode=none → the eligibility alert stays inert"
fi
ok "smoke-audit registers payout-eligibility for live as SAFE"

if ! SMOKE_DISCOVERY_EXPECTED="$(bash "$SMOKE_AUDIT" discovery --list-expected)"; then
    die "could not query discovery smoke-audit ownership → $DEPLOY_CONSEQUENCE"
fi
if printf '%s\n' "$SMOKE_DISCOVERY_EXPECTED" | grep -q $'^ralph-payout-eligibility\t'; then
    die "payout-eligibility timer is also registered for discovery → ownership conflict hard-fails autodeploy → the eligibility alert cannot deploy"
fi
ok "smoke-audit does not register payout-eligibility for discovery"

SMOKE_BOX="$(printf '%s\n' "$SMOKE_LIVE_EXPECTED" | awk -F '\t' '$1 == "ralph-payout-eligibility" { print "live"; exit }')"
[[ "$SMOKE_BOX" == "live" && "$MANIFEST_BOX" == "$SMOKE_BOX" ]] \
    || die "UNITS_MANIFEST.tsv says '$MANIFEST_BOX' while smoke-audit-timers.sh says '${SMOKE_BOX:-missing}' → deployment ownership disagrees → $DEPLOY_CONSEQUENCE"
ok "manifest and smoke-audit ownership agree on live"

for unit_file in "$SERVICE" "$TIMER"; do
    if offending_lines="$(grep -n -E '/home/(administrator|ubuntu)' "$unit_file")"; then
        die "$(basename "$unit_file") leaks an absolute home path at $offending_lines → the unit cannot follow the deploy account → autodeploy installs a broken eligibility alert; use %h"
    fi
done
ok "units contain no absolute administrator or ubuntu home paths"

ENV_LINES="$(grep -n -E '^[[:space:]]*EnvironmentFile=' "$SERVICE" || true)"
[[ -n "$ENV_LINES" ]] \
    || die "service has no EnvironmentFile= line → credentials are not loaded → the deployed eligibility alert cannot notify"
[[ "$(printf '%s\n' "$ENV_LINES" | wc -l | tr -d ' ')" == "1" ]] \
    || die "service has multiple EnvironmentFile= lines ($ENV_LINES) → credentials are ambiguous → the deployed eligibility alert can start with the wrong environment"
ENV_VALUE="$(printf '%s\n' "$ENV_LINES" | sed 's/^[0-9][0-9]*:[[:space:]]*EnvironmentFile=//')"
ENV_PATH="${ENV_VALUE#-}"
ENV_REPO_PATH="${ENV_PATH#%h/live/ralph-trades-v3/}"
ENV_PARENT="$(dirname "$ENV_REPO_PATH")"
ENV_BASENAME="$(basename "$ENV_REPO_PATH")"
if [[ -f "$REPO_ROOT/$ENV_REPO_PATH" ]]; then
    :
elif [[ "$ENV_REPO_PATH" == "engine/.env" && "$ENV_BASENAME" == ".env" && -d "$REPO_ROOT/$ENV_PARENT" ]]; then
    : # engine/.env is a documented gitignored runtime credential path.
else
    die "EnvironmentFile=$ENV_VALUE does not resolve to a repository file or documented gitignored runtime path → systemd starts without alert credentials → the payout-eligibility alert cannot notify"
fi
ok "EnvironmentFile resolves to a repository or documented runtime path"

EXEC_LINES="$(grep -n -E '^[[:space:]]*ExecStart=' "$SERVICE" || true)"
[[ -n "$EXEC_LINES" ]] \
    || die "service has no ExecStart= line → systemd has nothing to run → the eligibility alert never executes"
[[ "$(printf '%s\n' "$EXEC_LINES" | wc -l | tr -d ' ')" == "1" ]] \
    || die "service has multiple ExecStart= lines ($EXEC_LINES) → launch target is ambiguous → systemd can run the wrong eligibility job"
EXEC_VALUE="$(printf '%s\n' "$EXEC_LINES" | sed 's/^[0-9][0-9]*:[[:space:]]*ExecStart=//')"
MODULE="$(awk '{ for (i = 1; i < NF; i++) if ($i == "-m") { print $(i + 1); exit } }' <<<"$EXEC_VALUE")"
[[ -n "$MODULE" ]] \
    || die "ExecStart=$EXEC_VALUE does not run '-m <module>' → systemd installs a unit without the payout-eligibility module → the eligibility alert never fires"
MODULE_REPO_PATH="engine/$(tr '.' '/' <<<"$MODULE").py"
[[ -f "$REPO_ROOT/$MODULE_REPO_PATH" ]] \
    || die "ExecStart module '$MODULE' does not resolve to '$MODULE_REPO_PATH' in this repository → systemd installs a unit that exits non-zero → the eligibility alert never fires"
ok "ExecStart runs a resolvable repository Python module"

WORKING_DIRECTORY_LINES="$(grep -n -E '^[[:space:]]*WorkingDirectory=' "$SERVICE" || true)"
[[ "$(printf '%s\n' "$WORKING_DIRECTORY_LINES" | wc -l | tr -d ' ')" == "1" && "$WORKING_DIRECTORY_LINES" == *"WorkingDirectory=%h/live/ralph-trades-v3/engine" ]] \
    || die "service WorkingDirectory is absent or not the engine root → Python starts outside the package root → the payout-eligibility module cannot resolve at runtime"
PYTHONPATH_LINES="$(grep -n -E '^[[:space:]]*Environment=PYTHONPATH=' "$SERVICE" || true)"
[[ "$(printf '%s\n' "$PYTHONPATH_LINES" | wc -l | tr -d ' ')" == "1" && "$PYTHONPATH_LINES" == *"Environment=PYTHONPATH=%h/live/ralph-trades-v3/engine" ]] \
    || die "service PYTHONPATH is absent or not the engine root → Python cannot resolve src.jobs.payout_eligibility → the eligibility alert exits before firing"
ok "WorkingDirectory and PYTHONPATH use the engine root"

if ! awk '
    /^\[Install\][[:space:]]*$/ { in_install = 1; next }
    /^\[/ { in_install = 0 }
    in_install && /^[[:space:]]*WantedBy=timers\.target[[:space:]]*$/ { wanted = 1 }
    END { exit wanted ? 0 : 1 }
' "$TIMER"; then
    die "timer lacks [Install] WantedBy=timers.target → systemctl --user enable does nothing → the eligibility alert is never installed or scheduled"
fi
ok "timer is enableable through timers.target"

if ! grep -q -E '^[[:space:]]*OnCalendar=' "$TIMER"; then
    die "timer has no OnCalendar= schedule → it can be installed but never fires → the eligibility alert remains inert"
fi
ok "timer has an OnCalendar schedule"

echo "PASS ($PASS assertions)"
