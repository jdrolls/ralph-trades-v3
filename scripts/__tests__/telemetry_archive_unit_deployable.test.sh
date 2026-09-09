#!/usr/bin/env bash
# issue #1705 — Hermetic guard for telemetry-archive systemd unit deployability.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_DIR="$REPO_ROOT/scripts/systemd"
SERVICE="$SYSTEMD_DIR/ralph-telemetry-archive.service"
TIMER="$SYSTEMD_DIR/ralph-telemetry-archive.timer"
MANIFEST="$SYSTEMD_DIR/UNITS_MANIFEST.tsv"
SMOKE_AUDIT="$REPO_ROOT/scripts/smoke-audit-timers.sh"
WRAPPER="$REPO_ROOT/scripts/archive-telemetry-wrapper.sh"
DEPLOY_CONSEQUENCE="unregistered → installed with enable_mode=none on both boxes → units_failed=1 → telemetry archival never runs"
PASS=0

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }

[[ -f "$SERVICE" && -f "$TIMER" ]] \
  || die "telemetry-archive units absent from scripts/systemd/ → autodeploy will never install them"
ok "telemetry-archive units live in scripts/systemd/"

[[ -f "$WRAPPER" ]] || die "archive-telemetry-wrapper.sh missing"
ok "wrapper exists"

[[ -f "$MANIFEST" ]] || die "unit manifest missing → $DEPLOY_CONSEQUENCE"
MANIFEST_FOUND=0
MANIFEST_BOX=""
while IFS=$'\t' read -r unit box reason; do
    [[ -z "${unit//[[:space:]]/}" || "$unit" == \#* ]] && continue
    [[ "$unit" == "ralph-telemetry-archive.timer" ]] || continue
    [[ "$MANIFEST_FOUND" == "0" ]] \
      || die "telemetry-archive timer has duplicate manifest rows"
    MANIFEST_FOUND=1
    MANIFEST_BOX="$box"
    [[ "$box" == "live" ]] \
      || die "telemetry-archive timer manifest box is '$box', not 'live'"
done < "$MANIFEST"
[[ "$MANIFEST_FOUND" == "1" ]] \
  || die "telemetry-archive timer is absent from UNITS_MANIFEST.tsv → $DEPLOY_CONSEQUENCE"
ok "telemetry-archive timer is declared for ralph-live"

[[ -f "$SMOKE_AUDIT" ]] || die "smoke-audit ownership source missing → $DEPLOY_CONSEQUENCE"
if ! SMOKE_LIVE_EXPECTED="$(bash "$SMOKE_AUDIT" live --list-expected)"; then
    die "could not query live smoke-audit ownership → $DEPLOY_CONSEQUENCE"
fi
if ! printf '%s\n' "$SMOKE_LIVE_EXPECTED" | grep -q $'^ralph-telemetry-archive\tDENY$'; then
    die "telemetry-archive timer is not registered as DENY for live in smoke-audit-timers.sh — SAFE would let smoke --run DELETE production hot rows"
fi
ok "smoke-audit registers telemetry-archive for live as DENY"

if ! SMOKE_DISCOVERY_EXPECTED="$(bash "$SMOKE_AUDIT" discovery --list-expected)"; then
    die "could not query discovery smoke-audit ownership"
fi
if printf '%s\n' "$SMOKE_DISCOVERY_EXPECTED" | grep -q $'^ralph-telemetry-archive\t'; then
    die "telemetry-archive timer is also registered for discovery → ownership conflict"
fi
ok "smoke-audit does not register telemetry-archive for discovery"

[[ "$MANIFEST_BOX" == "live" ]] || die "manifest/smoke ownership disagree"
ok "manifest and smoke-audit ownership agree on live"

for unit_file in "$SERVICE" "$TIMER"; do
    if offending_lines="$(grep -n -E '/home/(administrator|ubuntu)' "$unit_file")"; then
        die "$(basename "$unit_file") leaks an absolute home path at $offending_lines; use %h"
    fi
done
ok "units contain no absolute administrator or ubuntu home paths"

ENV_LINES="$(grep -n -E '^[[:space:]]*EnvironmentFile=' "$SERVICE" || true)"
[[ -n "$ENV_LINES" ]] || die "service has no EnvironmentFile= line"
ENV_VALUE="$(printf '%s\n' "$ENV_LINES" | sed 's/^[0-9][0-9]*:[[:space:]]*EnvironmentFile=//')"
ENV_PATH="${ENV_VALUE#-}"
ENV_REPO_PATH="${ENV_PATH#%h/live/ralph-trades-v3/}"
if [[ "$ENV_REPO_PATH" == "engine/.env" ]]; then
    :
else
    die "EnvironmentFile=$ENV_VALUE does not resolve to engine/.env"
fi
ok "EnvironmentFile resolves to documented runtime path"

EXEC_LINES="$(grep -n -E '^[[:space:]]*ExecStart=' "$SERVICE" || true)"
[[ "$(printf '%s\n' "$EXEC_LINES" | wc -l | tr -d ' ')" == "1" ]] \
  || die "service has multiple ExecStart= lines"
EXEC_VALUE="$(printf '%s\n' "$EXEC_LINES" | sed 's/^[0-9][0-9]*:[[:space:]]*ExecStart=//')"
[[ "$EXEC_VALUE" == *archive-telemetry-wrapper.sh ]] \
  || die "ExecStart=$EXEC_VALUE does not run archive-telemetry-wrapper.sh"
ok "ExecStart runs the archive wrapper"

if ! awk '
    /^\[Install\][[:space:]]*$/ { in_install = 1; next }
    /^\[/ { in_install = 0 }
    in_install && /^[[:space:]]*WantedBy=timers\.target[[:space:]]*$/ { wanted = 1 }
    END { exit wanted ? 0 : 1 }
' "$TIMER"; then
    die "timer lacks [Install] WantedBy=timers.target"
fi
ok "timer is enableable through timers.target"

if ! grep -q -E '^[[:space:]]*OnCalendar=' "$TIMER"; then
    die "timer has no OnCalendar= schedule"
fi
ok "timer has an OnCalendar schedule"

echo "PASS ($PASS assertions)"
