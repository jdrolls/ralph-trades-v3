# Parquet Cache — Data Plane Reference

The `_stitched.parquet` cache is the canonical source of historical 1-minute
bars consumed by:

- Backtests (`engine/src/main.py` discovery loop and refinement)
- Post-market audit (`scripts/post_market_audit.py`)
- Live executor data-validation step (`engine/src/live/executor.py`)
- Forward-test bench (`scripts/refresh_bench.ts`)
- Most ad-hoc dashboard and CLI tools that ask "what was the bar at time T?"

Location on dora:
`/home/administrator/live/ralph-trades-v3/engine/data/nt_exports/cache/<SYM>_stitched.parquet`

One file per active instrument base symbol (no `.v.0` suffix in filename —
the stitcher drops it).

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
| `ralph-sunday-ibkr-backfill.timer` | Sat 23:00 UTC | `scripts/sunday-ibkr-backfill.sh` | `--days 365` + `--reenable` + `--restart-engine` | Weekly full re-baseline, instrument-lifecycle changes, engine restart (issues #181, #268) |

Both wrappers:

- Hold a distinct `/tmp/*.lock` file (so they cannot collide if windows ever overlap)
- Probe `nc -z 127.0.0.1 4001` before spending time in venv activation
- Use `EXIT_CODE=0; python3 ... || EXIT_CODE=$?` (gotcha #81 — `set -e + EXIT_CODE=$?` silently drops non-zero exits)
- Send STARTING / COMPLETED / FAILED to Telegram with HTML-escaped last-20-log-lines on failure
- HTML-escape `&` first, then `<` and `>` (Python tracebacks include `<Future ...>` etc. that would otherwise 400 the Telegram API)

The daily wrapper additionally skips US federal holidays via
`pandas.tseries.holiday.USFederalHolidayCalendar`, posting a SKIPPED line
so the absence of a COMPLETED on a non-holiday weekday is itself diagnostic.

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

## Related

- Issue #349 — daily timer + Gate 7b tightening + Section 9b
- Issue #181 — Sunday backfill silent-failure history (informs the loud-Telegram pattern)
- Issue #223 — pre-market hard Gate 7
- Issue #268 — Sunday timer reschedule (Sun 22:30 → Sat 23:00 UTC, IBKR maintenance window)
- Gotcha #81 — `set -e + EXIT_CODE=$?` silent-failure trap
- `docs/IBKR_DATA_INTEGRATION.md` — broader IBKR integration reference
