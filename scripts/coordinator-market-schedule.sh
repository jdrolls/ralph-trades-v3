#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# coordinator-market-schedule.sh
#
# Pauses the discovery coordinator (ralph-engine, user-level systemd) during
# the live executor's RTH session so it stops competing for CPU + IBKR data
# bandwidth. On 2026-05-28 the coordinator (14 workers, load avg ~30 on a
# 16-core box) starved the live executor's cold-start: ~12-min bar-load and
# repeated IBKR reqHistoricalData timeouts (incl. MGC loading 0 bars).
#
# Reconciliation model (NOT edge-triggered): each run reads the current
# America/New_York time and ASSERTS desired state:
#   - Mon-Fri 09:00-16:15 ET -> ensure ralph-engine STOPPED (market hours)
#   - all other times        -> ensure ralph-engine RUNNING (discovery)
# Asserting state (rather than toggling it) survives reboots, missed timer
# fires, and manual drift. ralph-engine stays `enabled` on boot; the timer's
# OnBootSec reconcile corrects a mid-market auto-start within ~90s.
#
# Window: executor default session is 09:30-16:00 ET. We pause from 09:00
# (covers the pre-open cold-start/bar-load, the worst contention window) to
# 16:15 (15-min buffer past the cash close). DST handled via America/New_York.
# ---------------------------------------------------------------------------
set -uo pipefail

UNIT="ralph-engine.service"
PAUSE_START=900     # 09:00 ET (HHMM, no leading zero so arithmetic is decimal)
PAUSE_END=1615      # 16:15 ET

now=$(TZ=America/New_York date +%H%M)
hhmm=$((10#$now))
dow=$(TZ=America/New_York date +%u)   # 1=Mon .. 7=Sun

market_hours=false
if [ "$dow" -ge 1 ] && [ "$dow" -le 5 ] \
   && [ "$hhmm" -ge "$PAUSE_START" ] && [ "$hhmm" -lt "$PAUSE_END" ]; then
  market_hours=true
fi

active=$(systemctl --user is-active "$UNIT" 2>/dev/null || true)
ts=$(date -u +%FT%TZ)

if [ "$market_hours" = true ]; then
  if [ "$active" = "active" ]; then
    echo "$ts market-hours (ET $now): stopping $UNIT"
    systemctl --user stop "$UNIT"
  else
    echo "$ts market-hours (ET $now): $UNIT already stopped"
  fi
else
  if [ "$active" != "active" ]; then
    echo "$ts off-hours (ET $now): starting $UNIT"
    systemctl --user start "$UNIT"
  else
    echo "$ts off-hours (ET $now): $UNIT already running"
  fi
fi
