#!/usr/bin/env bash
# issue #1100 — Hermetic guard for campaign reverse-check systemd deployability.
# This checks only checked-out files; it never contacts a database, host, or systemd.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_DIR="$REPO_ROOT/scripts/systemd"
SERVICE="$SYSTEMD_DIR/ralph-campaign-reverse-checks.service"
TIMER="$SYSTEMD_DIR/ralph-campaign-reverse-checks.timer"
REQUEST_SERVICE="$SYSTEMD_DIR/ralph-campaign-reverse-check-request-poll.service"
REQUEST_TIMER="$SYSTEMD_DIR/ralph-campaign-reverse-check-request-poll.timer"
MANIFEST="$SYSTEMD_DIR/UNITS_MANIFEST.tsv"
SMOKE_AUDIT="$REPO_ROOT/scripts/smoke-audit-timers.sh"
DEPLOY_CONSEQUENCE="unregistered → installed with enable_mode=none on discovery → the independent reverse-check producer stays inert and its missing receipt is misattributed to #1097 canary evidence"
PASS=0

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }

# The deployment installer reads only scripts/systemd/, not scripts/.
[[ -f "$SERVICE" && -f "$TIMER" ]] \
    || die "campaign reverse-check units absent from scripts/systemd/ → autodeploy will never install them → $DEPLOY_CONSEQUENCE"
ok "campaign reverse-check units live in scripts/systemd/"

[[ -f "$REQUEST_SERVICE" && -f "$REQUEST_TIMER" ]] \
    || die "independent drill request-poll units absent → a 120-second drill wait has no independent producer trigger"
if ! grep -q -- '--consume-drill-requests' "$REQUEST_SERVICE" || ! grep -q 'OnUnitActiveSec=15s' "$REQUEST_TIMER"; then
    die "request-poll units do not consume pending requests on a safe short cadence"
fi
if ! grep -q 'campaign-reverse-check-db.env' "$REQUEST_SERVICE"; then
    die "request-poll service lacks the separate writer credential precondition"
fi
if ! grep -q '^StateDirectory=ralph-campaign-reverse-check-request-poll$' "$REQUEST_SERVICE" \
    || ! grep -q '^CacheDirectory=ralph-campaign-reverse-check-request-poll$' "$REQUEST_SERVICE" \
    || ! grep -q '^Environment=CAMPAIGN_REVERSE_CHECK_REQUEST_POLL_STATE_FILE=' "$REQUEST_SERVICE" \
    || ! grep -q '^Environment=CAMPAIGN_REVERSE_CHECK_REQUEST_POLL_FALLBACK_STATE_FILE=' "$REQUEST_SERVICE"; then
    die "request-poll service lacks independent persistent failure-alert backoff state → a missing reader credential pages every 15 seconds"
fi
ok "request-poll timer independently consumes drill requests within the bounded wait"

[[ ! -e "$REPO_ROOT/scripts/ralph-campaign-reverse-checks.service" && ! -e "$REPO_ROOT/scripts/ralph-campaign-reverse-checks.timer" ]] \
    || die "stale top-level campaign reverse-check unit copy exists → an editor can update the undeployed copy → autodeploy keeps installing stale producer configuration"
ok "no stale top-level campaign reverse-check unit copies remain"

[[ -f "$MANIFEST" ]] \
    || die "unit manifest missing → autodeploy cannot classify or install the campaign reverse-check timer → $DEPLOY_CONSEQUENCE"
MANIFEST_FOUND=0
MANIFEST_BOX=""
while IFS=$'\t' read -r unit box reason extra; do
    [[ -z "${unit//[[:space:]]/}" || "$unit" == \#* ]] && continue
    [[ -z "${extra:-}" && -n "$reason" ]] \
        || die "manifest row for '$unit' is not exactly three TAB-separated fields → autodeploy cannot route timers predictably"
    [[ "$unit" == "ralph-campaign-reverse-checks.timer" ]] || continue
    [[ "$MANIFEST_FOUND" == "0" ]] \
        || die "campaign reverse-check timer has duplicate manifest rows → deployment target is ambiguous → $DEPLOY_CONSEQUENCE"
    MANIFEST_FOUND=1
    MANIFEST_BOX="$box"
    [[ "$box" == "discovery" || "$box" == "live" || "$box" == "both" || "$box" == "none" ]] \
        || die "campaign reverse-check timer manifest box '$box' is invalid → autodeploy cannot route the producer predictably"
    [[ "$box" == "discovery" ]] \
        || die "campaign reverse-check timer manifest box is '$box', not 'discovery' → the controller sequence and its engine environment are on ralph-discovery, so $DEPLOY_CONSEQUENCE"
done < "$MANIFEST"
[[ "$MANIFEST_FOUND" == "1" ]] \
    || die "campaign reverse-check timer is absent from UNITS_MANIFEST.tsv → autodeploy will never install it → $DEPLOY_CONSEQUENCE"
ok "campaign reverse-check timer is declared exactly once for discovery"

[[ -f "$SMOKE_AUDIT" ]] \
    || die "smoke-audit ownership source missing → $DEPLOY_CONSEQUENCE"
if ! SMOKE_DISCOVERY_EXPECTED="$(bash "$SMOKE_AUDIT" discovery --list-expected)"; then
    die "could not query discovery smoke-audit ownership → $DEPLOY_CONSEQUENCE"
fi
if ! printf '%s\n' "$SMOKE_DISCOVERY_EXPECTED" | grep -q $'^ralph-campaign-reverse-checks\tSAFE$'; then
    die "campaign reverse-check timer is not registered as SAFE for discovery → autodeploy assigns enable_mode=none → $DEPLOY_CONSEQUENCE"
fi
ok "smoke-audit registers campaign reverse checks for discovery as SAFE"

if ! SMOKE_LIVE_EXPECTED="$(bash "$SMOKE_AUDIT" live --list-expected)"; then
    die "could not query live smoke-audit ownership → $DEPLOY_CONSEQUENCE"
fi
if printf '%s\n' "$SMOKE_LIVE_EXPECTED" | grep -q $'^ralph-campaign-reverse-checks\t'; then
    die "campaign reverse checks are also registered for live → ownership conflict hard-fails autodeploy → $DEPLOY_CONSEQUENCE"
fi
ok "smoke-audit does not register campaign reverse checks for live"

EXEC_START="$(grep -E '^[[:space:]]*ExecStart=' "$SERVICE" || true)"
[[ "$(printf '%s\n' "$EXEC_START" | wc -l | tr -d ' ')" == "1" ]] \
    || die "service has no single ExecStart= line → systemd has nothing deterministic to run → the producer never emits a receipt"
[[ "$EXEC_START" == *"engine/.venv/"* && "$EXEC_START" == *"scripts/campaign_reverse_checks.py"* ]] \
    || die "service ExecStart does not use the engine venv and campaign_reverse_checks.py → #1158 sqlalchemy regression returns → the producer exits before writing its receipt"
ok "ExecStart uses the engine venv and campaign reverse-check producer"

if ! grep -q 'campaign-reverse-check-db.env' "$SERVICE"; then
    die "service lacks the separate reverse-check DB credential file → writer identity cannot be provisioned independently"
fi
if ! grep -q 'CAMPAIGN_REVERSE_CHECK_WRITER_' "$SERVICE" || ! grep -q 'CAMPAIGN_REVERSE_CHECK_READER_' "$SERVICE"; then
    die "service does not document separate reader/writer credential contracts → receipt writes can regress to runtime identity"
fi
if grep -q 'CAMPAIGN_REVERSE_CHECK_WRITER_USER=ralph' "$SERVICE"; then
    die "service hardcodes ralph as the receipt writer → independent producer boundary is void"
fi
ok "service requires separately provisioned reader and writer DB identities"

if offending_lines="$(grep -n -E '/root/|/home/administrator/' "$SERVICE" "$TIMER")"; then
    die "unit hardcodes a host home path at $offending_lines → it cannot follow the deploy account → use %h so the producer deploys on discovery"
fi
if ! grep -q '%h/live/ralph-trades-v3' "$SERVICE"; then
    die "service does not use %h/live/ralph-trades-v3 → it cannot resolve the deploy account home → the producer never starts"
fi
ok "units use %h instead of hardcoded host home paths"

if ! grep -q -E '^[[:space:]]*SuccessExitStatus=2[[:space:]]*$' "$SERVICE"; then
    die "service lacks SuccessExitStatus=2 → a ran-and-found-degradation watchdog result becomes a unit failure → liveness is misreported"
fi
ok "service accepts exit 2 as a completed degradation watchdog run"

if ! grep -q -E '^[[:space:]]*Persistent=true[[:space:]]*$' "$TIMER"; then
    die "timer lacks Persistent=true → downtime skips the daily producer run → missing receipts can remain silent"
fi
if ! awk '
    /^\[Install\][[:space:]]*$/ { in_install = 1; next }
    /^\[/ { in_install = 0 }
    in_install && /^[[:space:]]*WantedBy=timers\.target[[:space:]]*$/ { wanted = 1 }
    END { exit wanted ? 0 : 1 }
' "$TIMER"; then
    die "timer lacks [Install] WantedBy=timers.target → systemctl --user enable does nothing → $DEPLOY_CONSEQUENCE"
fi
ok "timer is persistent and enableable through timers.target"

echo "PASS ($PASS assertions)"
