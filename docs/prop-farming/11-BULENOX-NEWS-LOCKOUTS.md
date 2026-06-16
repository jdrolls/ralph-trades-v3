# Bulenox News Lockout — Calendar, Policy, and Operations

> **Generalized (#599):** the calendar and executor gate are now firm-keyed
> (`firm_news_calendar._NEWS_ENFORCED_FIRMS`, `executor._check_firm_news_lockout`).
> Only `bulenox` is enrolled today (behavior unchanged); see
> [14-NONRTH-DEPLOY-GATES.md](14-NONRTH-DEPLOY-GATES.md) Gate B.

**Status:** ACTIVE as of V4.1.33 (2026-05-06).
**Owner:** algorithmic-execution.
**Issue:** [#186](https://github.com/jdrolls/ralph-trades-v3/issues/186).

---

## Why this exists

Bulenox auto-locks eval and PA accounts into "administrator-only" mode around scheduled high-impact news events (FOMC, CPI, NFP, ECB, Powell pressers, Treasury refunding). Orders submitted inside a lockout window are rejected with:

```
Order can be placed by administrators only
```

This rejection only fires on the **real Bulenox account** — the CrossTrade sim master (`SimCT-Bulenox-N`) fills cleanly because Bulenox does not gate sim accounts. The result before V4.1.33 was a silent bleed: the strategy fired correctly on the master, the copy-trade was rejected on the funded leg, and we missed the trade with no recourse.

Concrete observed example: 2026-05-06 (FOMC Wednesday), `BX103090-01` rejected `Buy 2 Market`, `Sell 2 Limit @ 7382.5`, and `Sell 2 StopMarket @ 7370.5` at 15:00 ET, then a second cluster at 15:05 ET. All inside Powell's post-FOMC press-conference lockout window.

---

## What V4.1.33 ships

1. **`engine/src/core/firm_news_calendar.py`** — hardcoded calendar of Bulenox lockout windows with `is_in_lockout(firm, ts)` and `get_active_window(firm, ts)` helpers.
2. **`engine/src/core/news_exposure.py`** — `compute_news_exposure(trades_df, firm)` returning `news_safe` boolean + supporting metrics; `filter_trades_by_lockout(trades_df, firm)` for the backtest variant.
3. **`engine/src/live/executor.py`** — pre-trade gate that suppresses orders on strategies with Bulenox follower accounts when `now()` is inside a lockout window. Sim-only strategies are unaffected.
4. **`scripts/migrate_v4-1-33_news_safe.sql`** — adds `news_safe`, `news_pct_pnl`, `news_n_trades_in_lockout` columns to `winner_firm_scores`.
5. **`scripts/backfill_v4-1-33_news_safe.py`** — one-shot backfill for existing Bulenox firm-score rows.
6. **`scripts/run_bulenox_backtest_variant.py`** — backtest variant comparing raw vs lockout-filtered P&L per strategy.
7. **`scripts/news_suppression_daily_report.py`** — markdown report of would-have-traded suppressions.
8. **FindStrategy CLI** — `bulenox-eval` and `bulenox-pa` modes filter on `news_safe = true`.

---

## Calendar coverage

The hardcoded `BULENOX_LOCKOUT_WINDOWS` list covers, at minimum, **2026-01-01 through 2027-12-31**. Each window has:

| Field | Meaning |
|---|---|
| `event_name` | e.g. `"FOMC Press Conference 2026-05-07"` |
| `event_time_utc` | tz-aware UTC timestamp of the event |
| `lockout_start_utc` | when Bulenox starts blocking |
| `lockout_end_utc` | when Bulenox releases the block |
| `severity` | `high` (FOMC, CPI, NFP, ECB) / `medium` (Treasury refunding, Powell ad-hoc) / `low` (housekeeping) |
| `source_url` | Federal Reserve / BLS / ECB calendar URL |

### Default symmetry per event class

| Event class | Lockout window |
|---|---|
| FOMC press conference | event_time ± 15 min |
| FOMC statement (no presser) | event_time ± 5 min |
| CPI release | event_time ± 5 min |
| NFP / employment report | event_time ± 5 min |
| ECB rate decision | event_time ± 5 min |
| Powell ad-hoc presser | event_time ± 15 min |
| Treasury quarterly refunding | event_time ± 5 min |

These are configurable via `lockout_lead_seconds` / `lockout_trail_seconds` per `NewsWindow`. Defaults match Bulenox's published policy; tighten only if you observe Bulenox releasing the gate earlier than the default.

---

## Refresh policy

The calendar **expires**. Monthly cron + manual on-policy-change is the operational policy.

### Monthly cron (target — not yet implemented)

`scripts/refresh_news_calendar.py` is the placeholder. Today it does a sanity check: prints the count of loaded windows, the newest event date, and **exits non-zero if the newest event is fewer than 30 days in the future** (= calendar is going stale). The DORA cron will alert when this trips.

Once the calendar refresh is automated (post-V4.1.33), the cron will:

1. Pull Federal Reserve FOMC calendar.
2. Pull BLS economic-release schedule.
3. Pull ECB press-conference calendar.
4. Diff against `BULENOX_LOCKOUT_WINDOWS` and PR a calendar-only update.

Until then, **manually refresh the calendar every month** (first Monday of the month):

```bash
# 1. Open the calendar source files in your browser:
# https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
# https://www.bls.gov/schedule/news_release/
# https://www.ecb.europa.eu/press/calendars/

# 2. Add new entries to BULENOX_LOCKOUT_WINDOWS in firm_news_calendar.py.

# 3. Run the staleness check:
python scripts/refresh_news_calendar.py

# 4. Commit + deploy.
```

### Manual on-policy-change

If Bulenox publishes a new lockout-policy update (e.g., changes the FOMC ±15 min default to ±20 min, adds a new event class, etc.), update the affected `NewsWindow` defaults in `firm_news_calendar.py` and bump `CURRENT_SCORE_VERSION` in `firm_configs.py` so the nightly sweep re-scores affected winners.

---

## How the executor gate works

```
strategy fires entry signal
  │
  ▼
execute_signal()
  │
  ▼ V4.1.33 — pre-trade Bulenox news-lockout gate
  │   if any follower in strategy.follower_firms == "bulenox"
  │      AND is_in_lockout("bulenox", now_utc()) is True
  │   → suppress (skip broker call entirely)
  │   → log structured event bulenox_news_lockout_suppressed
  │   → append JSONL line to engine/data/news_suppressions/YYYYMMDD.jsonl
  │
  ▼ otherwise
  broker call → CT webhook → sim master fills → CT copy-trades to all followers
```

**Key invariants:**

- Gate fires **only** when the strategy has a Bulenox follower. Pure-sim strategies (no follower in any firm) bypass the gate completely.
- Mixed-follower strategies (e.g. Bulenox + Apex on same sim master) currently **suppress entirely** if Bulenox is locked. This is conservative — a future enhancement could split the copy-trade per-firm. For now we'd rather miss the Apex leg than have a phantom on Bulenox.
- The gate is sub-millisecond (windows pre-sorted, bisect lookup) — it adds no measurable latency to the entry path.

---

## Suppression report

Daily JSONL at `engine/data/news_suppressions/YYYYMMDD.jsonl`. One line per suppression:

```json
{"timestamp": "2026-05-06T19:00:14Z", "strategy_id": 71, "strategy_name": "Crimson Defender", "follower_account": "BX103090-01", "instrument": "MES.v.0", "side": "Buy", "window_event_name": "FOMC Press Conference 2026-05-06", "sim_master_account": "SimCT-Bulenox-1"}
```

View today's suppressions:

```bash
python scripts/news_suppression_daily_report.py
```

View an arbitrary day:

```bash
python scripts/news_suppression_daily_report.py --date 2026-05-06
```

The report is a markdown table grouped by strategy with: count of suppressions, instruments hit, lockout windows hit, and follower accounts affected. This is what tells us the **realized cost** of news lockouts per strategy — the same number the backtest variant tries to predict.

---

## Backtest variant — `firm=bulenox`

The backtest variant exists to make backtest P&L *honest*. A strategy that scores well on raw P&L but loses 30% of its alpha on Bulenox news days is not actually a 100% Bulenox-compatible strategy.

Run:

```bash
python scripts/run_bulenox_backtest_variant.py
```

Output: stdout markdown table + JSON file at `/tmp/bulenox_variant_YYYYMMDD.json`.

```
| Strategy           | Raw P&L  | Bulenox-Filtered P&L | Δ        | %Lost |
|--------------------|----------|----------------------|----------|-------|
| Crimson Defender   | $14,230  | $13,510              | -$720    | 5.1%  |
| Cosmic Flash       | $9,415   | $7,802               | -$1,613  | 17.1% |
| Ghost Warrior      | $6,520   | $6,200               | -$320    | 4.9%  |
```

`%Lost > 15%` should disqualify a strategy from new Bulenox eval purchases. The `news_safe` column on `winner_firm_scores` encodes this threshold (configurable via `RALPH_NEWS_EXPOSURE_THRESHOLD`, default 0.05 = 5%).

---

## How to add a new firm

The framework is firm-agnostic — `firm_news_calendar.py` keys all functions on a `firm` argument. To add a new firm (e.g. Trade Day, Blue Guardian):

1. Confirm the firm has a published news-lockout policy (most prop firms with funded news-trading do).
2. Add a new module-level constant: `TRADEDAY_LOCKOUT_WINDOWS = [...]`.
3. Add the firm to the dispatch dict at the top of `firm_news_calendar.py`:
   ```python
   _LOCKOUT_WINDOWS_BY_FIRM = {
       "bulenox": BULENOX_LOCKOUT_WINDOWS,
       "tradeday": TRADEDAY_LOCKOUT_WINDOWS,
   }
   ```
4. Update `engine/src/live/executor.py` `_check_bulenox_news_lockout` → rename to `_check_news_lockout` and iterate all configured firms.
5. Bump `CURRENT_SCORE_VERSION` in `firm_configs.py`.
6. Run the backfill: `python scripts/backfill_v4-1-33_news_safe.py --firm tradeday`.
7. Update FindStrategy `Recommend.ts` to filter on `news_safe` for the new firm too (already firm-agnostic — just add to the firm list).

---

## Verification — what to check on the next FOMC / CPI / NFP day

- [ ] Watch `journalctl -u ralph-live -f` for `bulenox_news_lockout_suppressed` log lines.
- [ ] Check `engine/data/news_suppressions/YYYYMMDD.jsonl` exists with the day's suppressions.
- [ ] Confirm zero `Order can be placed by administrators only` rejections in `nt_rejection_events` for any BX account.
- [ ] Run `python scripts/news_suppression_daily_report.py` and reconcile against the day's news calendar.
- [ ] Run `python scripts/run_bulenox_backtest_variant.py` and confirm the realized suppression count matches the backtest-variant predicted count (within ±20%).

The first FOMC / CPI / NFP day after V4.1.33 ships is the real test. Until then, this PR carries unit-test verification only.
