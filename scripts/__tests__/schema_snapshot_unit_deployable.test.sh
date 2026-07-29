#!/usr/bin/env bash
# issue #1303 — Hermetic guard for schema-snapshot systemd unit deployability.
# This checks only checked-out files; it never contacts a database, host, or systemd.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_DIR="$REPO_ROOT/scripts/systemd"
SERVICE="$SYSTEMD_DIR/ralph-schema-snapshot-refresh.service"
TIMER="$SYSTEMD_DIR/ralph-schema-snapshot-refresh.timer"
MANIFEST="$SYSTEMD_DIR/UNITS_MANIFEST.tsv"
SMOKE_AUDIT="$REPO_ROOT/scripts/smoke-audit-timers.sh"
WRAPPER="$REPO_ROOT/scripts/schema-snapshot-refresh.sh"
DEPLOY_CONSEQUENCE="unregistered → installed with enable_mode=none on both boxes → units_failed=1 → the detector stays inert exactly as in #1303"
PASS=0

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }

# The deployment installer reads only scripts/systemd/, not scripts/.
[[ -f "$SERVICE" && -f "$TIMER" ]] \
    || die "schema-snapshot units absent from scripts/systemd/ → autodeploy will never install them → the detector stays inert exactly as it was for #1303"
ok "schema-snapshot units live in scripts/systemd/"

[[ ! -e "$REPO_ROOT/scripts/ralph-schema-snapshot-refresh.service" && ! -e "$REPO_ROOT/scripts/ralph-schema-snapshot-refresh.timer" ]] \
    || die "stale top-level schema-snapshot unit copy exists → an editor can update the undeployed copy → autodeploy keeps installing stale detector configuration"
ok "no stale top-level schema-snapshot unit copies remain"

[[ -f "$MANIFEST" ]] \
    || die "unit manifest missing → autodeploy cannot classify or install the schema-snapshot timer → the detector remains inert"
MANIFEST_FOUND=0
MANIFEST_BOX=""
while IFS=$'\t' read -r unit box reason; do
    [[ -z "${unit//[[:space:]]/}" || "$unit" == \#* ]] && continue
    [[ "$unit" == "ralph-schema-snapshot-refresh.timer" ]] || continue

    [[ "$MANIFEST_FOUND" == "0" ]] \
        || die "schema-snapshot timer has duplicate manifest rows → deployment target is ambiguous → the detector can be installed on the wrong box"
    MANIFEST_FOUND=1
    MANIFEST_BOX="$box"
    [[ "$box" == "discovery" || "$box" == "live" || "$box" == "both" || "$box" == "none" ]] \
        || die "schema-snapshot timer manifest box '$box' is invalid → autodeploy cannot route the detector predictably"
    [[ "$box" == "live" ]] \
        || die "schema-snapshot timer manifest box is '$box', not 'live' → its database is on ralph-live, so autodeploy will not install the detector where it can query that database"
done < "$MANIFEST"
[[ "$MANIFEST_FOUND" == "1" ]] \
    || die "schema-snapshot timer is absent from UNITS_MANIFEST.tsv → autodeploy will never install it → the detector stays inert exactly as it was for #1303"
ok "schema-snapshot timer is declared for ralph-live"

[[ -f "$SMOKE_AUDIT" ]] \
    || die "smoke-audit ownership source missing → $DEPLOY_CONSEQUENCE"
if ! SMOKE_LIVE_EXPECTED="$(bash "$SMOKE_AUDIT" live --list-expected)"; then
    die "could not query live smoke-audit ownership → $DEPLOY_CONSEQUENCE"
fi
if ! printf '%s\n' "$SMOKE_LIVE_EXPECTED" | grep -q $'^ralph-schema-snapshot-refresh\tSAFE$'; then
    die "schema-snapshot timer is not registered as SAFE for live in smoke-audit-timers.sh → $DEPLOY_CONSEQUENCE"
fi
ok "smoke-audit registers schema-snapshot for live as SAFE"

if ! SMOKE_DISCOVERY_EXPECTED="$(bash "$SMOKE_AUDIT" discovery --list-expected)"; then
    die "could not query discovery smoke-audit ownership → $DEPLOY_CONSEQUENCE"
fi
if printf '%s\n' "$SMOKE_DISCOVERY_EXPECTED" | grep -q $'^ralph-schema-snapshot-refresh\t'; then
    die "schema-snapshot timer is also registered for discovery → ownership conflict → $DEPLOY_CONSEQUENCE"
fi
ok "smoke-audit does not register schema-snapshot for discovery"

SMOKE_BOX="$(printf '%s\n' "$SMOKE_LIVE_EXPECTED" | awk -F '\t' '$1 == "ralph-schema-snapshot-refresh" { print "live"; exit }')"
[[ "$SMOKE_BOX" == "live" && "$MANIFEST_BOX" == "$SMOKE_BOX" ]] \
    || die "UNITS_MANIFEST.tsv says '$MANIFEST_BOX' while smoke-audit-timers.sh says '${SMOKE_BOX:-missing}' — disagreement means one of the two sources is lying about where it runs → $DEPLOY_CONSEQUENCE"
ok "manifest and smoke-audit ownership agree on live"

for unit_file in "$SERVICE" "$TIMER"; do
    if offending_lines="$(grep -n -E '/home/(administrator|ubuntu)' "$unit_file")"; then
        die "$(basename "$unit_file") leaks an absolute home path at $offending_lines → the unit cannot follow the deploy account and autodeploy installs a broken detector; use %h"
    fi
done
ok "units contain no absolute administrator or ubuntu home paths"

ENV_LINES="$(grep -n -E '^[[:space:]]*EnvironmentFile=' "$SERVICE" || true)"
[[ -n "$ENV_LINES" ]] \
    || die "service has no EnvironmentFile= line → credentials are not loaded → the deployed detector cannot alert on drift"
[[ "$(printf '%s\n' "$ENV_LINES" | wc -l | tr -d ' ')" == "1" ]] \
    || die "service has multiple EnvironmentFile= lines ($ENV_LINES) → credentials are ambiguous → the deployed detector can start with the wrong environment"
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
    die "EnvironmentFile=$ENV_VALUE does not resolve to a repository file or documented gitignored runtime path → systemd will start without the detector credentials"
fi
ok "EnvironmentFile resolves to a repository or documented runtime path"

EXEC_LINES="$(grep -n -E '^[[:space:]]*ExecStart=' "$SERVICE" || true)"
[[ -n "$EXEC_LINES" ]] \
    || die "service has no ExecStart= line → systemd has nothing to run → the detector never executes"
[[ "$(printf '%s\n' "$EXEC_LINES" | wc -l | tr -d ' ')" == "1" ]] \
    || die "service has multiple ExecStart= lines ($EXEC_LINES) → launch target is ambiguous → autodeploy can run the wrong detector wrapper"
EXEC_VALUE="$(printf '%s\n' "$EXEC_LINES" | sed 's/^[0-9][0-9]*:[[:space:]]*ExecStart=//')"
EXEC_TARGET="$(printf '%s\n' "$EXEC_VALUE" | awk '{ print $2 }')"
[[ -n "$EXEC_TARGET" ]] \
    || die "ExecStart=$EXEC_VALUE has no wrapper target → systemd cannot execute the detector"
EXEC_REPO_PATH="${EXEC_TARGET#%h/live/ralph-trades-v3/}"
[[ -f "$REPO_ROOT/$EXEC_REPO_PATH" && -x "$REPO_ROOT/$EXEC_REPO_PATH" ]] \
    || die "ExecStart target '$EXEC_TARGET' is absent or not executable in this repository → autodeploy installs a unit that systemd cannot run → the detector stays inert"
ok "ExecStart targets an executable repository wrapper"

if ! awk '
    /^\[Install\][[:space:]]*$/ { in_install = 1; next }
    /^\[/ { in_install = 0 }
    in_install && /^[[:space:]]*WantedBy=timers\.target[[:space:]]*$/ { wanted = 1 }
    END { exit wanted ? 0 : 1 }
' "$TIMER"; then
    die "timer lacks [Install] WantedBy=timers.target → systemctl --user enable does nothing → the detector is never installed or scheduled"
fi
ok "timer is enableable through timers.target"

if ! grep -q -E '^[[:space:]]*OnCalendar=' "$TIMER"; then
    die "timer has no OnCalendar= schedule → it can be installed but never fires → the drift detector remains inert"
fi
ok "timer has an OnCalendar schedule"

[[ -f "$WRAPPER" ]] \
    || die "schema-snapshot wrapper missing → the service has no deployable detector command"
if offending_lines="$(grep -n '/home/administrator/.bun' "$WRAPPER")"; then
    die "wrapper hardcodes another user's bun at $offending_lines → the live account cannot launch the detector after deployment"
fi
if ! grep -q -E '^[[:space:]]*BUN_BIN="\$\{BUN_BIN:-\$HOME/' "$WRAPPER"; then
    die "wrapper BUN_BIN default is not \$HOME-relative → deployment depends on a fixed user home and the detector cannot launch under the service account"
fi
ok "wrapper uses a service-account-relative bun default"

echo "PASS ($PASS assertions)"
