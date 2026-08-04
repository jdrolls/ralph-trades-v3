# Live Bars Instrumentation

**Source:** issue [#309](https://github.com/jdrolls/ralph-trades-v3/issues/309)
**Status:** shipped 2026-05-19 (V5.2.4)
**Ownership:** engine / live executor + scripts/

## Why it exists

Issue #309 confirmed H3 — live and backtest disagree on EMA-input data at
both the 1m and 15m HTF state layers. Without raw bar capture in
production, drift could only be inferred from **signal outcomes**:
expensive, per-strategy, manual. With a `live_bars` table populated by
the executor's IBKR feed, the live vs backtest diff is automatable
across every live strategy at a daily cadence.

## What it ships

| Component | Path | Purpose |
|---|---|---|
| Schema | `engine/migrations/v5.2.4_live_bars.sql` | New `live_bars` table; composite PK on `(instrument_id, timeframe, bar_start_utc)` for idempotent UPSERT. |
| Writer | `engine/src/tradovate/ibkr_feed.py::IBKRFeed._record_live_bars` | Non-blocking write-through audit ledger; wired into all three bar-arrival code paths. |
| Diff script | `scripts/diff_live_vs_bt_bars.py` | Compares `live_bars` against `*_stitched.parquet` per instrument-day; emits Markdown report + Telegram on drift. |
| Wrapper | `scripts/diff-live-vs-bt-bars-wrapper.sh` | Cron wrapper with STARTING/FAILED Telegram lines (gotcha #81 + curl HTTP-status capture). |
| Timer + Service | `scripts/systemd/diff-live-vs-bt-bars.timer` + `.service` | Daily systemd timer fired at 23:35 UTC. |
| Tests | `engine/tests/test_live_bars_writer.py`, `engine/tests/test_diff_live_vs_bt_bars.py` | Idempotency + diff math. |
| Doc | `docs/forward-testing/LIVE_BARS_INSTRUMENTATION.md` | This file. |

## Schema

```sql
CREATE TABLE live_bars (
    instrument_id    TEXT          NOT NULL,
    timeframe        TEXT          NOT NULL,
    bar_start_utc    TIMESTAMPTZ   NOT NULL,
    open             DOUBLE PRECISION NOT NULL,
    high             DOUBLE PRECISION NOT NULL,
    low              DOUBLE PRECISION NOT NULL,
    close            DOUBLE PRECISION NOT NULL,
    volume           BIGINT        NOT NULL,
    captured_at      TIMESTAMPTZ   NOT NULL DEFAULT now(),
    executor_version TEXT          NOT NULL,
    PRIMARY KEY (instrument_id, timeframe, bar_start_utc),
    CHECK (timeframe IN ('1m','5m','15m','30m','1h','4h','1d')),
    CHECK (low <= open AND low <= close AND high >= open AND high >= close AND high >= low),
    CHECK (volume >= 0)
);
CREATE INDEX idx_live_bars_captured_at ON live_bars(captured_at DESC);
```

The `timeframe` column is reserved for forward-compat. Today every row
is `'1m'` — higher timeframes are derived at signal-evaluation time via
pandas resample; we capture the 1m primitives so the diff script can
re-derive them deterministically on the diff side.

## Writer integration

`engine/src/tradovate/ibkr_feed.py::IBKRFeed._record_live_bars` is
called from **three** bar-arrival paths (the executor's exhaustive
set):

1. `_process_historical_bars` — initial historical load on subscribe.
   First connect after the migration backfills ~2000 trailing bars per
   instrument.
2. `_on_bar_update(has_new_bar=True)` — steady-state live arrival; one
   DB upsert per (instrument, minute).
3. `fetch_gap_bars` + `_fetch_gap_bars_chunked` — disconnect-gap fill.

**Idempotency:** every write is `INSERT ... ON CONFLICT
(instrument_id, timeframe, bar_start_utc) DO NOTHING`. Restart-replays
and overlap between live and gap-fill are no-ops.

**Failure semantics:** all exceptions in the writer path are caught and
logged at `log.error`. The signal-evaluation path never branches on
writer success — `self._bars` in-memory buffer remains the source of
truth. A DB outage, a missing migration, or a transient PG error never
crashes the executor.

**Kill switch:** set `LIVE_BARS_WRITER_ENABLED=0` in the environment to
disable the writer at runtime (no redeploy).

**Version tag:** every row is stamped with
`LIVE_BARS_WRITER_VERSION` (currently `"v5.2.4-live-bars-instr"`) so
the diff script can attribute observed drift to a specific deploy.

## Diff script

```bash
# Today's MT business day
python3 scripts/diff_live_vs_bt_bars.py

# Specific date / instrument
python3 scripts/diff_live_vs_bt_bars.py --date 2026-05-19
python3 scripts/diff_live_vs_bt_bars.py --date 2026-05-19 --instrument NQ.v.0

# Tighter Close threshold (default 0.10 absolute price units)
python3 scripts/diff_live_vs_bt_bars.py --threshold-close 0.05

# Telegram summary when DRIFT detected (silent on PASS)
python3 scripts/diff_live_vs_bt_bars.py --telegram

# JSON line on stdout (in addition to Markdown report) for cron pipelines
python3 scripts/diff_live_vs_bt_bars.py --json
```

### What it measures (per instrument-day)

| Metric | Source |
|---|---|
| `live_bar_count` | `SELECT COUNT(*) FROM live_bars WHERE timeframe='1m' AND (bar_start_utc AT TIME ZONE 'America/Denver')::date = $date` |
| `bt_bar_count` | Rows in `{symbol}_stitched.parquet` whose MT-converted date matches `$date` |
| `matched_bars` | Inner-join on `bar_start_utc` |
| `live_only_bars`, `bt_only_bars` | Symmetric difference |
| `mean_abs_close_delta`, `max_abs_close_delta`, `p95_abs_close_delta` | `(Close_live − Close_bt).abs()` over matched bars |
| `mean_abs_volume_delta` | `(Volume_live − Volume_bt).abs()` over matched bars |

### Drift verdict

A `(instrument, day)` row is flagged **DRIFT** if any of:

- `error` set (parquet missing, query failed)
- `live_only_bars + bt_only_bars > --threshold-count` (default 5)
- `max_abs_close_delta > --threshold-close` (default 0.10)

Otherwise: **PASS**. The Markdown report shows exact numbers; the
PASS/DRIFT flag is a coarse triage signal.

### Output

- Markdown report at `~/.pai/MEMORY/REPORTS/bar-drift/YYYY-MM-DD.md`
  (parent dir created if missing). One file per day; idempotent
  overwrite on re-run.
- Telegram POST when `--telegram` is set AND drift is detected. Format:
  one-line headline + per-instrument bullets (up to 10), report path
  link.
- Exit codes: `0` = ran successfully; `2` = PG/parquet missing
  (operational blocker); `3` = `live_bars` empty for the requested date
  (stub report written, wrapper normalizes to `0`).

## Cron

```ini
# scripts/systemd/diff-live-vs-bt-bars.timer
OnCalendar=*-*-* 23:35:00
Persistent=true
```

- **Why 23:35 UTC:** market close + 90-minute settle buffer. Gate B+
  cleared — adjacent dora timers are `ralph-data-refresh` (23:00) and
  `forward-test-bench-refresh` (00:00); 23:35 is unique.
- **Persistent:** if dora was offline at firing time, the timer runs on
  next boot. Catch-up runs diff today MT (since the script defaults to
  "today in America/Denver") — idempotent.

Install:

```bash
ssh dora 'sudo cp /home/administrator/live/ralph-trades-v3/scripts/diff-live-vs-bt-bars.{service,timer} \
    /etc/systemd/user/  && sudo systemctl --user daemon-reload \
    && systemctl --user enable --now diff-live-vs-bt-bars.timer'
# Verify:
ssh dora 'systemctl --user list-timers diff-live-vs-bt-bars.timer'
```

(NOTE: ralph services on dora run as **user systemd**; this timer
matches that convention. See `docs/GOTCHAS.md` #2.)

## Gotchas honored

- **#81 `set -e + EXIT_CODE=$?` silent-failure trap** — wrapper uses
  `EXIT_CODE=0; cmd || EXIT_CODE=$?` and emits a STARTING Telegram line
  on every run so silence is diagnostic.
- **feedback_postgres_tz_cast_date_trap** — every date filter uses
  `AT TIME ZONE 'America/Denver'` so MT business day is the comparison
  unit.
- **feedback_curl_silent_telegram_failure** — Telegram POST captures
  HTTP status via `curl -w '%{http_code}'` and branches on it;
  placeholder creds (`TELEGRAM_*=your_*`) skip the POST and log to
  stderr.
- **feedback_schema_column_existence_vs_population** — writer catches
  ALL exceptions and never propagates; diff script verifies live_bars
  presence before assuming the migration is applied.

## Operations runbook

### "The 23:35 cron isn't firing"

```bash
ssh dora 'systemctl --user status diff-live-vs-bt-bars.timer'
ssh dora 'systemctl --user list-timers diff-live-vs-bt-bars.timer'
ssh dora 'journalctl --user -u diff-live-vs-bt-bars.service -n 100'
```

Look for the STARTING Telegram line — if it didn't fire, the timer
isn't enabled or the service is failing at `EnvironmentFile=` (missing
`.env` or placeholder Telegram creds).

### "I see drift in the report but I don't trust it"

Run the diff manually for one instrument and inspect the raw rows:

```bash
ssh dora 'cd ~/live/ralph-trades-v3 && \
  ~/live/ralph-trades-v3/engine/.venv/bin/python \
  scripts/diff_live_vs_bt_bars.py --date 2026-05-19 --instrument NQ.v.0 --json'
```

Then pull a few matched bars to eyeball:

```sql
SELECT bar_start_utc AT TIME ZONE 'America/Denver' AS bar_mt,
       open, high, low, close, volume, captured_at, executor_version
FROM   live_bars
WHERE  instrument_id = 'NQ.v.0'
  AND  timeframe = '1m'
  AND  (bar_start_utc AT TIME ZONE 'America/Denver')::date = '2026-05-19'
ORDER  BY bar_start_utc DESC
LIMIT  10;
```

### "Writer is generating PG load I can't afford right now"

```bash
ssh dora 'sudo systemctl set-environment LIVE_BARS_WRITER_ENABLED=0'
ssh dora 'sudo systemctl restart ralph-live'
```

Disables the writer without changing the executor binary. Re-enable by
unsetting the env and restarting.

## Future work

- **Per-instrument tick-size threshold** — current `--threshold-close`
  is absolute price units. JOIN to `instruments.tick_size` so a
  config-free run uses N-tick deltas per instrument.
- **Drift attribution to a deploy** — `executor_version` is captured;
  the diff script does not yet group by version. Useful once we have
  more than one version live (e.g., during a Syncthing rollout).
- **Retention policy** — table grows ~1440 rows / instrument / day
  (~10K / day with 7 instruments). At 90 days retention that's ~900K
  rows — small. No retention enforced today; add a monthly partition
  or pruning cron if it ever matters.
