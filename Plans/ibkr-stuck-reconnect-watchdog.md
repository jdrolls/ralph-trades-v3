# IBKR Stuck-Reconnect Auto-Recovery

**Status:** Proposed
**Created:** 2026-04-10
**Trigger incident:** 2026-04-10 pre-market check caught a 22-hour IBKR feed outage that no existing monitor detected.

---

## Problem

On 2026-04-09 at 14:20:33 UTC, the executor last successfully connected to IBKR. At the 2026-04-10 09:00 UTC daily gateway restart, the executor tried to reconnect with `clientId=10` and got:

```
ERROR ib_async.wrapper: Error 326 — Unable to connect as the client id is already in use
ERROR ib_async.client: Peer closed connection. clientId 10 already in use?
INFO  src.tradovate.ibkr_feed: ibkr_reconnecting: delay=60.0s
```

The executor then retried every 60 seconds, logging 211 identical failures over 3h 45m, until the 12:47 UTC pre-market check manually restarted the gateway.

**Existing monitors that MISSED this:**
- `executor_heartbeat` — healthy (loop_age=0s, strategies=33). Process was alive, just blind.
- V4.1.8 CLOSE-WAIT check — zero zombies (not the saturation case).
- V4.1.5 stale bar detector — bars were never subscribed, so there was no "stale" state to compare against. It only checks instruments that previously received updates.
- V4.1.5 session gate — the check only runs 08:00–18:00 ET, but the gateway restart happens at 05:00 ET and the failure window (09:00–12:47 UTC = 05:00–08:47 ET) straddles the session start.
- `live-trading-check.sh` cron — **had the right check but it was silently broken.** Line 101:
  ```bash
  BARS_LOADED=$(tail -200 "$LOG_FILE" | grep -c "ibkr_bars_loaded" || echo "0")
  ```
  When grep finds zero matches it prints `0` and exits 1, so `|| echo "0"` appended a second `0`, giving `BARS_LOADED="0\n0"`. The subsequent `[[ "$BARS_LOADED" -eq 0 ]]` errored with a bash syntax error (visible in `/tmp/ralph-health.log`) and fell through to `ALL_OK=true`. 44 consecutive "All systems OK" reports were sent during the 22-hour outage, including the daily Telegram `--report` at 13:00 UTC this morning. Also, the check only grepped for `ibkr_connection_refused` — today's failure mode (`TimeoutError` + `clientId 10 already in use`) didn't match any of the patterns being counted. **Fixed inline 2026-04-10** (sanitization + broader grep + stuck-reconnect age check) — not part of this plan.

**Root cause of the stuck state (probable):**
The gateway's daily restart at 09:00 UTC tore down the TCP sockets cleanly (no CLOSE-WAIT zombies) but left `clientId=10` registered internally as "in use." Every subsequent reconnect from the executor completed the TCP handshake and server version exchange, then got rejected at the application-layer client-id check. An independent handshake with `clientId=99` worked fine, confirming the gateway itself was healthy — only slot 10 was wedged.

A gateway container restart (`docker restart ib-gateway`) cleared the wedged slot and the executor auto-reconnected on its next 60s cycle.

## Detection Gap

We need a monitor that answers: **"Has the executor been unable to establish an IBKR connection for longer than N minutes?"** — independent of CLOSE-WAIT count, heartbeat health, or bar staleness.

## Proposed Fix

### 1. Track last successful IBKR connection in `IBKRFeed`

**File:** `engine/src/tradovate/ibkr_feed.py`

Add instance state:
- `self._last_successful_connect: float | None = None` (monotonic timestamp of the most recent `ibkr_connected` log line)
- `self._consecutive_connect_failures: int = 0`

Update `connect()` loop:
- On successful `connectAsync` + post-qualify: `self._last_successful_connect = monotonic()`, `self._consecutive_connect_failures = 0`
- On any exception (`TimeoutError`, generic `Exception`, `ConnectionRefusedError`) inside the loop: `self._consecutive_connect_failures += 1`

Expose read accessors:
- `def seconds_since_last_connect(self) -> float | None` — returns None if never connected (first startup), otherwise `monotonic() - self._last_successful_connect`
- `def consecutive_connect_failures(self) -> int`

### 2. Self-healing: auto-restart gateway after N failures

Inside `connect()`, after incrementing the failure counter, check:

```python
from datetime import datetime
from zoneinfo import ZoneInfo

STUCK_FAILURE_THRESHOLD = 5  # ~5 minutes at 60s reconnect delay

def _in_ibkr_maintenance_window() -> bool:
    """IBKR Gateway runs nightly maintenance 23:45-00:15 ET.
    Brief disconnects during this window are expected — do not auto-restart."""
    now_et = datetime.now(ZoneInfo("America/New_York"))
    if now_et.hour == 23 and now_et.minute >= 45:
        return True
    if now_et.hour == 0 and now_et.minute <= 15:
        return True
    return False

if self._consecutive_connect_failures >= STUCK_FAILURE_THRESHOLD:
    if _in_ibkr_maintenance_window():
        log.warning(
            "ibkr_stuck_reconnecting_during_maintenance: %d failures "
            "— skipping auto-restart (23:45-00:15 ET window)",
            self._consecutive_connect_failures,
        )
    else:
        log.error(
            "ibkr_stuck_reconnecting: %d consecutive failures — "
            "auto-restarting gateway",
            self._consecutive_connect_failures,
        )
        if self._restart_gateway():
            # Reset counter so we don't thrash-restart the gateway.
            # If this restart doesn't fix it, we'll try again after
            # another THRESHOLD failures (~5 more minutes).
            self._consecutive_connect_failures = 0
            await asyncio.sleep(15)  # Wait for gateway to accept connections
```

This reuses the existing `_restart_gateway()` and `_check_gateway_health()` helpers — no new infrastructure. The maintenance-window skip prevents thrash-restarting during the nightly 23:45–00:15 ET IBKR Gateway cleanup, when brief disconnects are expected and auto-recovery will resume 15 minutes later.

### 3. Watchdog visibility + Telegram alert

**File:** `engine/src/live/executor.py` (`_watchdog_loop`)

Add to the 30-second heartbeat block:

```python
since_last_connect = self.md_feed.seconds_since_last_connect()
consecutive_failures = self.md_feed.consecutive_connect_failures()

# Alert if we've been disconnected for >2 minutes with active failures
if since_last_connect is not None and since_last_connect > 120 and consecutive_failures > 0:
    log.warning(
        "ibkr_feed_disconnected: %.0fs since last connect, %d consecutive failures",
        since_last_connect, consecutive_failures,
    )
    # Telegram alert once per stuck episode (dedupe via self._ibkr_alert_sent flag)
    if not self._ibkr_alert_sent:
        send_telegram_alert(
            f"⚠️ Executor IBKR feed down {int(since_last_connect/60)}m "
            f"({consecutive_failures} failed reconnects). Auto-recovery "
            f"will trigger at {STUCK_FAILURE_THRESHOLD} failures."
        )
        self._ibkr_alert_sent = True
elif since_last_connect is not None and since_last_connect < 60:
    # Connection recovered — reset alert flag and send recovery notice
    if self._ibkr_alert_sent:
        send_telegram_alert("✅ Executor IBKR feed recovered")
        self._ibkr_alert_sent = False
```

Initialize `self._ibkr_alert_sent = False` in `LiveExecutor.__init__`.

### 4. Pre-market check addition (belt-and-suspenders)

**File:** `~/.claude/skills/PreMarketCheck/Workflows/Check.md`

Add to Step 2 after CLOSE-WAIT check:

```bash
ssh dora 'grep "ibkr_connected" ~/live/ralph-trades-v3/engine/live-executor.log | tail -1'
ssh dora 'tail -200 ~/live/ralph-trades-v3/engine/live-executor.log | grep -c "ibkr_reconnecting"'
```

Pass criterion: most recent `ibkr_connected` is within last 24 hours AND no more than 3 `ibkr_reconnecting` lines in the last 200 log entries.

Note: the same check was added to `live-trading-check.sh` on 2026-04-10, so this is secondary defense — but the pre-market check runs before the first cron cycle of the day, so it catches failures that happen overnight before the cron's next window.

## Files to Change

| File | Change |
|------|--------|
| `engine/src/tradovate/ibkr_feed.py` | Add state tracking + auto-restart in `connect()` loop (+35 lines) |
| `engine/src/live/executor.py` | Watchdog check + Telegram alert in `_watchdog_loop` (+25 lines) |
| `~/.claude/skills/PreMarketCheck/Workflows/Check.md` | Add reconnect-age check to Step 2 (+15 lines) |

**Total:** ~75 lines added, 0 removed, 0 files created. No schema changes, no new dependencies.

## Testing

**Unit / local:**
1. Stub `_ib.connectAsync` to always raise `TimeoutError`. Verify `_consecutive_connect_failures` increments and `_restart_gateway` is called at threshold.
2. Verify `_last_successful_connect` is set only after `_qualify_and_subscribe` succeeds (not after bare `connectAsync`).

**Integration on VPS (off-hours, e.g., Saturday):**
1. Stop ralph-live.
2. Manually connect a Python process with `clientId=10` to the gateway and hold it open.
3. Start ralph-live — it should fail to reconnect 5 times, log `ibkr_stuck_reconnecting`, restart the gateway, and succeed on the next cycle.
4. Verify Telegram alert fires on failure and on recovery.
5. Release the test clientId=10 holder.

**Regression risk:**
- Auto-restarting the gateway during normal operation if IBKR itself is down for maintenance. Mitigated by the `_in_ibkr_maintenance_window()` check above — the 23:45–00:15 ET window is skipped entirely. Outside that window, `_consecutive_connect_failures` resets to 0 after each restart, so we restart at most once per 5 minutes of downtime.
- Multiple-restart loop if the gateway is actually broken (not just wedged-slot). The cap is at most one restart per ~5 min, and each restart logs `ibkr_stuck_reconnecting` at ERROR level, so the Telegram alert (step 3) will fire and surface the situation for manual intervention.

## Rollout

1. Make changes on local branch
2. Deploy engine-only (rsync + `sudo systemctl restart ralph-live`)
3. Monitor first 24 hours for unexpected `ibkr_stuck_reconnecting` triggers
4. Add entry to CLAUDE.md gotchas as V4.1.10

## Success Criteria

- If the executor cannot establish an IBKR connection for >5 minutes, it self-recovers within 60 seconds of the threshold (gateway restart + next 60s reconnect cycle) WITHOUT manual intervention.
- Telegram alert fires within 2 minutes of the feed going down, and again when it recovers.
- Pre-market check explicitly validates `last ibkr_connected < 1 hour` before approving the pipeline.
- The 2026-04-10 incident (22-hour silent outage) is not reproducible.

## Resolved Design Decisions

**Decision 1 — Keep `clientId=10` fixed (do not randomize).**

Reasons:
- **Mutual exclusion**: a stable clientId acts as a mutex between executor processes. If a zombie executor survives a bad restart, a second process with clientId=10 fails to connect immediately — which is what we want. Random IDs would let two executors connect simultaneously, both subscribing to bars and potentially double-placing orders. Accidental double-trading is a much worse failure mode than a 5-minute recovery delay.
- **Gateway bug visibility**: the wedged-slot issue is a real gateway behavior. Randomization would hide it. Stable IDs keep the symptom observable so we can file upstream or add targeted workarounds.
- **Debuggability**: "clientId=10 is the executor" is a memorable invariant for incident response — tcpdumps, gateway logs, and `ss` output are all easier to read with a known constant.
- **Not a root-cause fix**: the self-healing gateway restart already addresses the root cause. Randomization would be a workaround layered on top.

If we ever observe a persistent "clientId=10 is permanently broken across multiple gateway restarts" state (currently hypothetical), we can add a `try clientId=11 after 3 failed gateway restarts` escape hatch without changing the default.

**Decision 2 — Did `live-trading-check.sh` have a check that should have caught this?**

Yes, but it was silently broken. See the "Existing monitors that MISSED this" section above for the root cause (bash arithmetic error on line 112 from unsanitized `grep -c` output). The 3-line sanitization fix + broadened connection-error grep + new stuck-reconnect age check were applied directly to `scripts/live-trading-check.sh` on 2026-04-10 as a separate, surgical patch — they're not part of this plan's engine changes. This plan still proceeds because we want auto-recovery in the executor itself, not just alerting from cron.

**Decision 3 — Skip auto-restart during IBKR maintenance window.**

Approved. Implementation shown in §2 above via `_in_ibkr_maintenance_window()` — skip restarts between 23:45 ET and 00:15 ET when brief disconnects are expected.
