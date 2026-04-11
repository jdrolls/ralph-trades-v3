#!/bin/bash
# V4.1.9: Deployment gate — blocks deploys during Regular Trading Hours
#
# Prevents mid-session restarts that cause order rejections and signal loss.
# Emergency deploys can bypass with --force.
#
# Usage:
#   ./scripts/deploy-gate.sh          # Check if deploy is safe
#   ./scripts/deploy-gate.sh --force  # Bypass for emergency
#
# Integrate into deploy scripts:
#   bash scripts/deploy-gate.sh || exit 1

set -euo pipefail

FORCE=false
for arg in "$@"; do
    if [ "$arg" = "--force" ]; then
        FORCE=true
    fi
done

# Get current Eastern Time hour
ET_HOUR=$(TZ="America/New_York" date +%-H)
ET_MIN=$(TZ="America/New_York" date +%-M)
ET_TIME=$(TZ="America/New_York" date +"%H:%M ET")
DOW=$(date +%u)  # 1=Monday, 7=Sunday

# RTH is 09:00-16:30 ET, Monday-Friday
IS_RTH=false
if [ "$DOW" -le 5 ]; then
    if [ "$ET_HOUR" -ge 9 ] && [ "$ET_HOUR" -lt 16 ]; then
        IS_RTH=true
    elif [ "$ET_HOUR" -eq 16 ] && [ "$ET_MIN" -le 30 ]; then
        IS_RTH=true
    fi
fi

if [ "$IS_RTH" = true ]; then
    if [ "$FORCE" = true ]; then
        echo "WARNING: Deploying during RTH ($ET_TIME) with --force flag"
        echo "Live executor will restart — expect signal loss and possible rejections"
        exit 0
    else
        echo "BLOCKED: Cannot deploy during Regular Trading Hours ($ET_TIME)"
        echo "RTH window: 09:00-16:30 ET, Monday-Friday"
        echo "Use --force to override for emergency fixes"
        exit 1
    fi
fi

echo "OK: Outside RTH ($ET_TIME) — safe to deploy"
exit 0
