#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# coordinator-market-schedule.sh
#
# Reconciles the discovery coordinator (ralph-engine, user-level systemd).
# The legacy RTH pause prevented CPU + IBKR data contention when discovery and
# the live executor shared a box. On 2026-05-28 the coordinator (14 workers,
# load avg ~30 on a 16-core box) starved the live executor's cold-start:
# ~12-min bar-load and repeated IBKR reqHistoricalData timeouts (incl. MGC
# loading 0 bars).
#
# Reconciliation model (NOT edge-triggered): each run reads the current
# America/New_York time and ASSERTS desired state. By default it is a
# keep-the-engine-up watchdog; setting RALPH_COORDINATOR_MARKET_PAUSE=true
# restores the legacy schedule:
#   - Mon-Fri 08:00-16:15 ET -> ensure ralph-engine STOPPED (market hours)
#   - all other times        -> ensure ralph-engine RUNNING (discovery)
# Asserting state (rather than toggling it) survives reboots, missed timer
# fires, and manual drift. ralph-engine stays `enabled` on boot; the timer's
# OnBootSec reconcile corrects a mid-market auto-start within ~90s.
#
# Window: executor default session is 09:30-16:00 ET. We pause from 08:00
# to 16:15 (15-min buffer past the cash close). DST handled via
# America/New_York.
#
# Why 08:00 (was 09:00 until issue #621, 2026-06-15): the pre-open window is
# the executor's HEAVIEST serial IBKR bar-load (cold-load / re-subscribe), so
# it must warm its feed UNCONTENDED. The old 09:00 pause started only 30 min
# before the 09:30 RTH open, leaving the coordinator (13 workers @ ~110-119%
# CPU, load avg 49 on a 16-core box) competing through the entire warmup. On
# 2026-06-15 that starved the executor to 21.9% CPU -> Error 162 x23/30min ->
# 8 of 13 instruments could not (re)subscribe (4 funded-path). Pausing at
# 08:00 gives the executor ~75-90 min of uncontended warmup before open: the
# reconciler timer fires every 15 min (*:0/15), so the pause lands at or just
# after 08:00 ET. That is comfortably >1h ahead of the 09:30 RTH open this
# script governs (non-RTH/overnight seats are deploy-gated off today), the
# gating requirement. (Tighten the timer to *:0/5 if a hard 90-min floor is
# ever needed.)
#
# Post-dora-split (2026-07-13, issue #1046), the pause is DISABLED BY DEFAULT:
# discovery runs on ralph-discovery and live execution runs on ralph-live, so
# they no longer contend on one host. Discovery's PostgreSQL connection is an
# SSH tunnel to ralph-live, but measured headroom (ralph-live ~8% CPU, 9 pg
# connections) and separate discovery writes versus the live hot path make
# 24/7 discovery safe. Set RALPH_COORDINATOR_MARKET_PAUSE=true to opt back
# into the legacy pause.
#
# Daily winner sweeps hold their lock while the engine is intentionally stopped.
# Before starting the engine, defer to that lock so this reconciler cannot resurrect
# it mid-sweep (#1343; the #810 resurrection class).
#
# Deferred (issue #621): CPU-priority isolation (nice/CPUWeight) would protect
# the executor regardless of the engine's schedule, but ralph-live (system
# slice) and ralph-engine (user slice) sit in different cgroup subtrees, so
# cross-slice CPUWeight needs live root testing to verify — out of scope here.
# ---------------------------------------------------------------------------
set -uo pipefail

PAUSE_ENABLED="${RALPH_COORDINATOR_MARKET_PAUSE:-false}"
SWEEP_LOCK="${WEEKEND_REFRESH_LOCK:-/tmp/ralph-weekend-refresh.lock}"
UNIT="ralph-engine.service"
PAUSE_START=800     # 08:00 ET (HHMM, no leading zero so arithmetic is decimal)
PAUSE_END=1615      # 16:15 ET

now=$(TZ=America/New_York date +%H%M)
hhmm=$((10#$now))
dow=$(TZ=America/New_York date +%u)   # 1=Mon .. 7=Sun

market_hours=false
if [ "$PAUSE_ENABLED" = "true" ] && [ "$dow" -ge 1 ] && [ "$dow" -le 5 ] \
   && [ "$hhmm" -ge "$PAUSE_START" ] && [ "$hhmm" -lt "$PAUSE_END" ]; then
  market_hours=true
fi

active=$(systemctl --user is-active "$UNIT" 2>/dev/null || true)
ts=$(date -u +%FT%TZ)

if [ "$market_hours" = true ]; then
  if [ "$active" = "active" ]; then
    echo "$ts market-hours (ET $now): stopping $UNIT"
    # Under `set -uo pipefail` (no -e) a failed stop would otherwise be
    # swallowed, silently leaving the engine running into market hours — the
    # exact CPU/IBKR starvation this script exists to prevent (issue #621).
    # Emit a loud, greppable ERROR to the journal so a persistent stop failure
    # is diagnosable rather than invisible. $? is the stop's rc (left of ||).
    systemctl --user stop "$UNIT" \
      || echo "$ts ERROR: failed to stop $UNIT (rc=$?) — engine may starve live executor" >&2
  else
    echo "$ts market-hours (ET $now): $UNIT already stopped"
  fi
else
  if [ "$active" != "active" ]; then
    if [ -e "$SWEEP_LOCK" ] && ! flock -n "$SWEEP_LOCK" -c true; then
      echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') sweep holds $SWEEP_LOCK; deferring engine start to the sweep's own restart"
      exit 0
    fi
    echo "$ts off-hours (ET $now): starting $UNIT"
    systemctl --user start "$UNIT" \
      || echo "$ts ERROR: failed to start $UNIT (rc=$?) — discovery paused" >&2
  else
    echo "$ts off-hours (ET $now): $UNIT already running"
  fi
fi
