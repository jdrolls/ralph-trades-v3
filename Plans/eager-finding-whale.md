# Plan: Prevent IBKR CLOSE-WAIT Zombie Saturation and Warmup Crash

## Context

On 2026-04-09, the executor was restarted to fix a contract month bug. After restart:
1. **~50 CLOSE-WAIT zombie TCP connections** on port 4001 from the killed executor prevented the new instance from connecting to IBKR Gateway. IBKR retried every 60s for 10+ minutes — no trades could execute until we manually ran `docker restart ib-gateway`.
2. **Pandas tz-aware/tz-naive comparison crash** in `_warmup_position_state()` killed the executor on startup. `session_start_utc` was tz-aware (UTC) but IBKR bar indices are tz-naive `datetime64[us]`.

Both issues combined caused ~15 minutes of downtime during market hours.

## Changes

### 1. Graceful IBKR Disconnection on Shutdown

**File:** `engine/src/live/executor.py`

- Register `SIGTERM`/`SIGINT` handlers in `run()` using `loop.add_signal_handler()`
- New `_graceful_shutdown(sig)` method: sets `running=False`, calls `self.stop()` with 10s timeout
- Ensures IBKR TCP connections are properly closed (FIN sent) before process exits, preventing CLOSE-WAIT zombies

### 2. Systemd Service Hardening

**File:** `engine/ralph-live.service`

- Add `TimeoutStopSec=15` (graceful shutdown has 10s, +5s buffer before SIGKILL)
- Add `KillMode=mixed` + `KillSignal=SIGTERM` (SIGTERM to main process, SIGKILL to stragglers after timeout)

### 3. Pre-Connect CLOSE-WAIT Detection + Auto-Recovery

**File:** `engine/src/tradovate/ibkr_feed.py`

- New `_check_gateway_health(port, threshold=10)` — runs `ss -tn state close-wait dst :PORT` and counts zombie connections
- New `_restart_gateway(container_name="ib-gateway")` — runs `docker restart`, waits for startup
- Called at top of `connect()` — if CLOSE-WAIT count >= 10, auto-restarts gateway before attempting connection

### 4. Watchdog: SIGTERM Before SIGKILL

**File:** `engine/src/live/executor.py`

- Change watchdog kill from immediate SIGKILL to SIGTERM first
- If still alive after 12s, SIGKILL as fallback
- Gives the graceful shutdown handler a chance to cleanly disconnect IBKR

### 5. Robust Timezone Handling in Warmup

**File:** `engine/src/live/executor.py`

- New `_ensure_tz_naive_utc(ts)` helper — converts tz-aware to tz-naive UTC, passes through tz-naive
- Apply to `session_start_utc` construction in `_warmup_position_state()`
- Defensive normalization of signals/bars index before comparison

### 6. PreMarketCheck Skill: CLOSE-WAIT and IBKR Handshake Checks

**File:** `~/.claude/skills/PreMarketCheck/Workflows/Check.md`

- New **Step 2f**: `ss -tn state close-wait dst :4001` — count zombie connections, auto-restart gateway if >= 10
- New **Step 2g**: Python IBKR API handshake test using `ib_async` with clientId=99 and 5s timeout

## Implementation Order

1. `executor.py` — `_ensure_tz_naive_utc` helper + warmup fix (smallest, safest)
2. `executor.py` — `_graceful_shutdown()` + signal handlers
3. `executor.py` — Watchdog SIGTERM-first change
4. `ibkr_feed.py` — `_check_gateway_health()` + `_restart_gateway()` + call from `connect()`
5. `ralph-live.service` — TimeoutStopSec, KillMode, KillSignal
6. `Check.md` — Steps 2f + 2g
7. Deploy: rsync + `sudo systemctl daemon-reload` + restart

## Verification

1. **Graceful shutdown:** `systemctl stop ralph-live` → logs show `graceful_shutdown_received` + `ibkr_stopped`, CLOSE-WAIT count = 0
2. **Auto-recovery:** SIGKILL executor several times → restart → logs show `ibkr_close_wait_detected` + `ibkr_gateway_restarted` → connection succeeds
3. **Warmup:** Restart during market hours → `warmup_complete` without TypeError
4. **PreMarketCheck:** Run `/pre-market-check` → output includes CLOSE-WAIT count and IBKR handshake result

## Critical Files

- `engine/src/live/executor.py` (lines: ~44 for helper, ~1715-1723 for warmup, ~1870 for signal handlers, ~2250 for watchdog)
- `engine/src/tradovate/ibkr_feed.py` (lines: ~177 for connect())
- `engine/ralph-live.service`
- `~/.claude/skills/PreMarketCheck/Workflows/Check.md`
