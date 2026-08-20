#!/usr/bin/env bash
# issue #1560 — Hermetic guard for the NT CSV direct-pull systemd unit's deployability.
# Checks only checked-out files; it never contacts a database, host, or systemd.
#
# A timer that merges into scripts/systemd/ but is unregistered installs with
# enable_mode=none and sits dark for weeks (issue #1199, and the UNITS_MANIFEST
# ownership rule in #1421). For this unit that failure is invisible: the audit would
# simply keep degrading exactly as it did on 2026-08-10.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_DIR="$REPO_ROOT/scripts/systemd"
SERVICE="$SYSTEMD_DIR/ralph-nt-csv-pull.service"
TIMER="$SYSTEMD_DIR/ralph-nt-csv-pull.timer"
MANIFEST="$SYSTEMD_DIR/UNITS_MANIFEST.tsv"
SMOKE_AUDIT="$REPO_ROOT/scripts/smoke-audit-timers.sh"
DEPLOY_CONSEQUENCE="unregistered → installed with enable_mode=none → the direct pull never runs → the audit's NT CSV layer stays degraded exactly as in #1560"
PASS=0

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }

[[ -f "$SERVICE" && -f "$TIMER" ]] \
    || die "nt-csv-pull units absent from scripts/systemd/ → autodeploy will never install them → the direct pull never runs"
ok "nt-csv-pull units live in scripts/systemd/"

MANIFEST_FOUND=0
MANIFEST_BOX=""
while IFS=$'\t' read -r unit box reason; do
    [[ -z "${unit//[[:space:]]/}" || "$unit" == \#* ]] && continue
    [[ "$unit" == "ralph-nt-csv-pull.timer" ]] || continue
    [[ "$MANIFEST_FOUND" == "0" ]] \
        || die "nt-csv-pull timer has duplicate manifest rows → deployment target is ambiguous"
    MANIFEST_FOUND=1
    MANIFEST_BOX="$box"
    [[ "$box" == "live" ]] \
        || die "nt-csv-pull timer manifest box is '$box', not 'live' → the post-market audit reads its CSV dir on ralph-live, so a pull anywhere else lands the file where nothing consumes it"
done < "$MANIFEST"
[[ "$MANIFEST_FOUND" == "1" ]] \
    || die "nt-csv-pull timer is absent from UNITS_MANIFEST.tsv → $DEPLOY_CONSEQUENCE"
ok "nt-csv-pull timer is declared for ralph-live"

SMOKE_LIVE_EXPECTED="$(bash "$SMOKE_AUDIT" live --list-expected)" \
    || die "could not query live smoke-audit ownership → $DEPLOY_CONSEQUENCE"
printf '%s\n' "$SMOKE_LIVE_EXPECTED" | grep -q $'^ralph-nt-csv-pull\tSAFE$' \
    || die "nt-csv-pull timer is not registered as SAFE for live in smoke-audit-timers.sh → autodeploy assigns enable_mode=none → $DEPLOY_CONSEQUENCE"
ok "smoke-audit registers nt-csv-pull for live as SAFE"

SMOKE_DISCOVERY_EXPECTED="$(bash "$SMOKE_AUDIT" discovery --list-expected)" \
    || die "could not query discovery smoke-audit ownership → $DEPLOY_CONSEQUENCE"
printf '%s\n' "$SMOKE_DISCOVERY_EXPECTED" | grep -q $'^ralph-nt-csv-pull\t' \
    && die "nt-csv-pull timer is also registered for discovery → ownership conflict hard-fails autodeploy"
ok "smoke-audit does not register nt-csv-pull for discovery"

for unit_file in "$SERVICE" "$TIMER"; do
    if offending_lines="$(grep -n -E '/home/(administrator|ubuntu)|/root/' "$unit_file")"; then
        die "$(basename "$unit_file") leaks an absolute home path at $offending_lines → use %h (#1421)"
    fi
done
ok "units contain no absolute home paths"

EXEC_LINES="$(grep -n -E '^[[:space:]]*ExecStart=' "$SERVICE" || true)"
[[ "$(printf '%s\n' "$EXEC_LINES" | wc -l | tr -d ' ')" == "1" ]] \
    || die "service must have exactly one ExecStart= line (got: $EXEC_LINES)"
EXEC_VALUE="$(printf '%s\n' "$EXEC_LINES" | sed 's/^[0-9][0-9]*:[[:space:]]*ExecStart=//')"
EXEC_SCRIPT="$(awk '{ print $NF }' <<<"$EXEC_VALUE")"
EXEC_REPO_PATH="${EXEC_SCRIPT#%h/live/ralph-trades-v3/}"
[[ "$EXEC_REPO_PATH" != "$EXEC_SCRIPT" ]] \
    || die "ExecStart target '$EXEC_SCRIPT' is not addressed through %h/live/ralph-trades-v3/ → the unit cannot follow the deploy account"
[[ -f "$REPO_ROOT/$EXEC_REPO_PATH" ]] \
    || die "ExecStart target '$EXEC_REPO_PATH' does not exist in this repository → systemd installs a unit that exits non-zero every run"
[[ "$EXEC_VALUE" == /bin/bash\ * ]] \
    || die "ExecStart must invoke the script through /bin/bash — the checked-out mode bit is not a deploy guarantee (#1443 killed --recover exactly this way)"
ok "ExecStart runs a resolvable repository script through /bin/bash"

ENV_LINES="$(grep -n -E '^[[:space:]]*EnvironmentFile=' "$SERVICE" || true)"
[[ "$(printf '%s\n' "$ENV_LINES" | wc -l | tr -d ' ')" == "1" ]] \
    || die "service must have exactly one EnvironmentFile= line → alert credentials would be ambiguous"
ok "service loads exactly one EnvironmentFile"

awk '
    /^\[Install\][[:space:]]*$/ { in_install = 1; next }
    /^\[/ { in_install = 0 }
    in_install && /^[[:space:]]*WantedBy=timers\.target[[:space:]]*$/ { wanted = 1 }
    END { exit wanted ? 0 : 1 }
' "$TIMER" || die "timer lacks [Install] WantedBy=timers.target → systemctl --user enable does nothing"
ok "timer is enableable through timers.target"

# The whole point of the schedule is to land the CSV BEFORE the 15:05 MT audit reads
# it, and to re-arm before the ~16:00 MT orchestrator recheck. A single run — the
# shape that let the Mac bridge miss a 54-second-late arrival on 2026-08-04 — is not
# enough, so assert the retries exist rather than merely that some schedule exists.
CAL_COUNT="$(grep -c -E '^[[:space:]]*OnCalendar=' "$TIMER" || true)"
[[ "$CAL_COUNT" -ge 2 ]] \
    || die "timer has $CAL_COUNT OnCalendar= line(s) → a single run cannot cover a late export (#1433)"
grep -q -E '^[[:space:]]*OnCalendar=.*America/Denver' "$TIMER" \
    || die "timer schedule is not anchored to America/Denver → it drifts an hour against the audit across DST"
ok "timer schedules $CAL_COUNT DST-anchored runs"

echo "PASS ($PASS assertions)"
