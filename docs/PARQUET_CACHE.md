# Parquet Cache — Data Plane Reference

The `_stitched.parquet` cache is the canonical source of historical 1-minute
bars consumed by:

- Backtests (`engine/src/main.py` discovery loop and refinement)
- Post-market audit (`scripts/post_market_audit.py`)
- Live executor data-validation step (`engine/src/live/executor.py`)
- Forward-test bench (`scripts/refresh_bench.ts`)
- Regime-capacity snapshot producer (`scripts/regime_capacity_snapshot.py`, consumed by the forward-test bench)
- Most ad-hoc dashboard and CLI tools that ask "what was the bar at time T?"

Location on dora:
`/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/cache/<SYM>_stitched.parquet`

One file per active instrument base symbol (no `.v.0` suffix in filename —
the stitcher drops it).

## Forward-test regime capacity (issue #1462)

Before the forward-test bench refresh, `regime_capacity_snapshot.py` classifies
the parquet cache with the certifier's own classifier and writes a local JSON
snapshot. This is the certifier-equivalent capacity source: it avoids treating
executor-captured `live_bars` preloads and uptime gaps as the historical bar
population that certification will replay. If the snapshot is absent, stale, or
invalid, the allocator deliberately fails open to its documented `live_bars`
fallback.

`bun scripts/regime_capacity.ts --json` reports the source alongside its rows
(`source`, `generated_at`, and `rows`); its JSON output is therefore an object,
not the historical bare array.

Capacity is keyed by UTC calendar date, exactly matching non-wrap certifier
seats. ASIA-wrap re-keying remains a bounded per-seat property: it is not
applied to instrument-level capacity, so this residual is intentional and
visible rather than silently conflated with the common non-wrap path.

---

## Canonical Writer: IBKR

The IBKR pipeline (`scripts/ibkr_backfill.py`) is the **canonical writer** of
`<SYM>_stitched.parquet`. It fetches 1-minute bars from IB Gateway
(127.0.0.1:4001) for every instrument in `INSTRUMENT_MAP`, chunks them into
20-day windows (the IBKR API limit for 1m granularity), stitches them onto
the existing cache file, and writes atomically.

Two scheduled triggers:

| Timer | Schedule | Wrapper | Window | Purpose |
|-------|----------|---------|--------|---------|
| `ralph-daily-ibkr-backfill.timer` | Mon-Fri 22:30 UTC | `scripts/daily-ibkr-backfill.sh` | `--gap-driven --days 7` | Daily incremental refresh — each instrument's window self-sizes from its cache gap, clamped `[7, 20]`d, so one successful run heals an orphaned evening up to ~20 days old (issues #349, #925, #928) |
| `ralph-sunday-ibkr-backfill.timer` | Sat 23:00 UTC | `scripts/sunday-ibkr-backfill.sh` | `--days 365` + `--reenable` | Weekly full re-baseline and instrument-lifecycle changes (issues #181, #268); the discovery-host data-ready sync pauses and restores the active `ralph-engine` after receipt validation |

Both wrappers:

- Hold a distinct `/tmp/*.lock` file (so they cannot collide if windows ever overlap)
- Probe `nc -z 127.0.0.1 4001` before spending time in venv activation
- Use `EXIT_CODE=0; python3 ... || EXIT_CODE=$?` (gotcha #81 — `set -e + EXIT_CODE=$?` silently drops non-zero exits)
- Send STARTING / COMPLETED / FAILED to Telegram with HTML-escaped last-20-log-lines on failure
- HTML-escape `&` first, then `<` and `>` (Python tracebacks include `<Future ...>` etc. that would otherwise 400 the Telegram API)

Every `<SYM>_stitched.parquet` writer also takes the same per-cache advisory
lock. The lock covers the complete read/merge/write transaction, so the daily
and Sunday jobs cannot lose one another's update even though their wrapper-level
locks are distinct. Publication writes a same-directory temporary parquet,
flushes it, and atomically replaces the final path. A reader therefore sees the
old complete artifact or the new complete artifact, never a partially written
parquet. If an existing cache is unreadable, backfill fails closed instead of
replacing years of history with the current short fetch window.

The daily wrapper additionally skips US federal holidays via
`pandas.tseries.holiday.USFederalHolidayCalendar`, posting a SKIPPED line
so the absence of a COMPLETED on a non-holiday weekday is itself diagnostic.

## Legacy NinjaTrader source rebuilds

`DataLoader` can still reconstruct a cache on hosts that retain
`<SYMBOL>_<CONTRACT>_1min.txt` exports. These rebuilds use the versioned
`nt-history-roll-v1` policy rather than glob order:

- Equity indices switch eight calendar days before the delivery month's third
  Friday, matching the historical Databento cache-builder convention.
- Non-index quarterly financial contracts switch on delivery-month day 15.
- Physical-delivery contracts switch on day 25 of the prior month; CL/MCL use
  day 18 to retain the repository's seven-day early-roll override.
- Each contract owns `[the prior listed contract's roll, its own roll)` (the
  earliest available contract has an open start and the latest has an open
  end); source filename order is never an input to precedence.

Before a source is admitted, the loader requires it to be quiescent and proves
that size and nanosecond mtime remain unchanged across read and parse. Any
matched source that is unstable, malformed, empty, duplicated, or has an
unparseable/invalid contract identity rejects the new snapshot as a whole. The
loader fails loudly instead of handing callers a stale cache or silently falling
through to another data plane. A previously published complete cache remains on
disk for explicit recovery; no partial source is silently omitted.

NinjaTrader timestamps are interpreted as America/New_York exchange-local
time. A lone timestamp in the repeated autumn hour maps to the standard-time
occurrence; a sparse timestamp in the nonexistent spring-forward hour advances
by one hour while retaining its minutes. These choices are part of
`nt-history-roll-v1` so timezone-library inference cannot change a rebuild's
output.

A successful NT rebuild atomically publishes both the parquet and
`<SYM>_stitched.manifest.json`. The canonical JSON sidecar records the policy
version, contract identity, source filename, byte/hash identity, filesystem and
bar timestamps, selected interval/count, output bounds, and a deterministic
dataset/manifest hash. Manifested cache hits re-hash both source bytes and the
loaded dataset, and source files are revalidated as one set immediately before
publication. Symlinks, non-regular/oversized files, invalid OHLCV, and
same-stat content swaps fail admission. Legacy fresh caches without a sidecar retain their
mtime-based fast path: deploying the manifest feature does not replace newer
IBKR caches with old NT exports merely because those caches predate this schema.

### Manual Recovery

If the cache goes stale (Gate 7 pre-market hard fail, or Section 7b soft
alert in `live-trading-check.sh`), the recovery command is the same as the
weekly wrapper invokes:

```bash
ssh ralph-discovery
cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate
python3 ../scripts/ibkr_backfill.py --days 90
```

Use `--days 90` for a normal recovery; `--days 365` only when the cache is
empty or you suspect bar corruption. The daily wrapper uses `--gap-driven`
(with a `--days 7` fresh-instrument fallback) — do not copy those flags for a
recovery, they self-size to the incremental gap and will not force a
multi-day re-baseline.

---

## Retired Writer: Tradovate Demo

`engine/src/jobs/data_refresh.py` is the V4.0 Tradovate Demo daily refresh.
It writes a **different file path** (`<sym>_1m.parquet`, NOT
`<SYM>_stitched.parquet`) and a different schema. Its Tradovate Demo session
has been returning 0 bars on every symbol since approximately
mid-2026-04 — the authenticated login is a free TRIAL TradingView plugin with
**no REST market-data entitlement**, so `/md/getchart` returns HTTP 200 with an
empty `bars` array plus `{"errorCode": "OperationNotSupported", "mode": "None"}`
(diagnosed in issue #371). **Nothing consumes `<sym>_1m.parquet`** — the live
scoring/backtest pipeline reads `<SYM>_stitched.parquet` (IBKR/NinjaTrader).

**Status: RETIRED (issue #371, Option A). Do not add new callers.**

The `ralph-data-refresh.timer` was **disabled and removed** by issue #371 on
2026-06-05. Earlier notes claiming issue #349 already disabled it were
inaccurate — the timer was still `enabled`/`active` on dora and firing a
degenerate (0-bar) cycle nightly, emitting a `🚨 data_refresh FAILED` Telegram
alert each run. Retirement removes that recurring false alarm. The unit files
(`scripts/ralph-data-refresh.service`, `scripts/ralph-data-refresh.timer`) are
deleted from the repo; the operator action on dora is
`systemctl --user disable --now ralph-data-refresh.timer` plus removing the
installed unit files.

The Tradovate `data_refresh.py` code path remains in the repo (manual
invocations and tests may still touch it; the #371 error-field logging
improvement landed there), but the scheduled job is gone. Reviving the
Tradovate path would require a **paid Tradovate market-data subscription** that
grants REST `getchart` and a trading account attached to the login — a manual
billing action, not a code change. If IBKR ever goes long-term down, prefer
`scripts/ibkr_backfill.py` for recovery; do not assume restoring this timer
"just works."

---

## Monitoring

Two layers in `scripts/live-trading-check.sh`:

| Layer | Threshold | Behavior |
|-------|-----------|----------|
| **Gate 7 (pre-market hard gate)** | 7 days | `log_critical GATE_7` → exit 2 → refuses session open. Recovery: `python3 scripts/ibkr_backfill.py --days 90`. |
| **Section 7b (every-30-min soft alert)** | 2 days (#349; was 3d) | Telegram WARN, exit 0. A single missed daily run shows up the next morning instead of the next Tuesday. |

Plus the daily wrapper itself: a missed STARTING + COMPLETED pair on
Telegram between 22:30 and 23:30 UTC any weekday is a P1 — open
`scripts/ibkr_backfill.log` on dora, look for the last `Backfill complet*`
line, and check `journalctl --user -u ralph-daily-ibkr-backfill` for the
systemd-side story.

The critical timer-health check (Section 9b in `live-trading-check.sh`)
also catches the case where the daily timer is `disabled` outright —
e.g. someone ran `systemctl --user disable ralph-daily-ibkr-backfill.timer`
during an incident and forgot to re-enable it. Disabled timers do not fire
STARTING lines at all, so the heartbeat-monitor approach above misses them;
Section 9b is the explicit `is-enabled` query that surfaces this case.

---

## Active-instrument cache watchdog — severity bands (issue #1342)

`ralph-backfill-silent-watchdog.timer` (ralph-live, 15:00 UTC daily) runs
`scripts/backfill_silent_watchdog.sh`, which measures every `instruments.active = true`
symbol's stitched parquet and hands the numbers to `scripts/cache_watchdog_decide.py`.
The split exists so the suppression logic is testable without pandas or a parquet
fixture (`scripts/test_backfill_silent_watchdog.sh`).

| Band | Trigger | Telegram severity | Suppressible? |
|---|---|---|---|
| `target` | span < `RALPH_MIN_SPAN_DAYS` (300) | WARNING | yes |
| `degraded` | span < `RALPH_DEGRADED_SPAN_DAYS` (120), or data end older than `RALPH_MAX_DATA_END_AGE_DAYS` (3) | WARNING | yes |
| `critical` | span < `RALPH_HARD_FLOOR_SPAN_DAYS` (60) — the floor that drops the instrument out of the weekend sweep — or a missing/unreadable parquet | CRITICAL | **never while it persists** (re-fires at most every `RALPH_WATCHDOG_CRITICAL_REFIRE_HOURS`, default 20) |

A symbol backing an enabled `live_strategies` seat (roles from
`RALPH_WATCHDOG_SEAT_ROLES`, default `live`) **escalates one band** and the alert names
the seat id + sim account. The ~75 enabled `bench` seats are excluded by default because
escalating them would re-create the alert fatigue #1342 exists to remove.

Re-alert triggers, checked against the JSON snapshot of the **last alerted** state at
`~/.ralph-state/backfill-silent-alerted-at`: the unhealthy symbol set changing, any symbol
crossing into a worse band, any symbol losing `RALPH_WATCHDOG_SPAN_DROP_DAYS` (30) of span,
a `critical` band persisting, the seat lookup failing (it will not suppress blind), or a
heartbeat after `RALPH_WATCHDOG_HEARTBEAT_RUNS` (7 ≈ weekly on a daily timer) consecutive
suppressed runs. The alerted snapshot is deliberately **not** refreshed on suppressed runs —
it is the baseline the span-drop comparison measures against, so a 1d/day decay still
accumulates. A pre-#1342 bare-sha256 state file fails to parse and is treated as "no prior
state", so the first run after deploy fires one re-baseline alert.

## Related

- Issue #1342 — severity-blind suppression (gotcha #108) + sweep coverage reporting
- Issue #349 — daily timer + Gate 7b tightening + Section 9b
- Issue #181 — Sunday backfill silent-failure history (informs the loud-Telegram pattern)
- Issue #223 — pre-market hard Gate 7
- Issue #268 — Sunday timer reschedule (Sun 22:30 → Sat 23:00 UTC, IBKR maintenance window)
- Gotcha #81 — `set -e + EXIT_CODE=$?` silent-failure trap
- `docs/IBKR_DATA_INTEGRATION.md` — broader IBKR integration reference
