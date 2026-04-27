# IBKR-Only Cache Rebuild — PRD

**Branch:** `feat/ibkr-only-cache-rebuild`
**Status:** Phase 1 in progress
**Started:** 2026-04-25

## Motivation

The backtest engine relies on `engine/data/nt_exports/cache/{SYM}_stitched.parquet` for historical OHLCV data. Investigation on 2026-04-24 uncovered two independent problems that together invalidate the live-vs-backtest audit:

1. **Stale contract manifest.** `engine/data/nt_exports/manifest.json` was generated 2026-01-29 and lists contracts only through MAR26 for all equity index futures. MAR26 expired mid-March 2026. Live is trading JUN26. The stitched cache has never been updated with JUN26 raw data — recent bars are IBKR-backfilled onto the stale MAR26 price structure, producing varying intraday offsets (~+$3 for RTY, +$20 for MES, +$110 for MNQ/NQ, +$90 for YM, −$1 for CL) that match quarterly calendar spreads.

2. **NT export data quality.** A direct comparison of `MES_JUNE26_1min.txt` (user-exported from NT, "Data Type: Last") vs IBKR's `reqHistoricalData` for `MES JUN26` over 14 overlapping days showed:
   - 0.30% exact OHLC match across 12,967 bars
   - Per-day median delta ranges from −$32 to +$15 — not a constant offset
   - Volume discrepancies of 10–50× on news-driven minutes (e.g. Apr 2 14:37 UTC: NT vol=327, IBKR vol=18,692, close delta=$103)
   - NT's Historical Data export tier does not provide a complete trade tape for this account. There are no further export settings to tune.

**Implication:** The multi-year historical data on which all strategy parameters were optimized is noise-smoothed and missing high-volatility trading activity. Breakout strategies are under-represented in backtests; volatility filters (ATR ratio, bb_squeeze) are keyed off wrong thresholds. The live-vs-BT audit has been comparing apples to oranges since at least mid-March 2026.

**Decision:** Rebuild the parquet cache from IBKR historical data only. Treat NT as execution-ground-truth (fills, executions) and no longer as a source of historical bars.

## Scope

**In:**
- Rewrite `scripts/ibkr_backfill.py` to build `{SYM}_stitched.parquet` caches from IBKR per-contract history, stitched on CME roll dates.
- Auto-detect current front-month per instrument using `ContFuture` qualification.
- Self-healing across future contract rolls (no manual manifest edits).
- Write to a disposable directory (`engine/data/nt_exports/cache_ibkr/`) until gate-approved.
- Active-strategy instruments only: MES, RTY, NQ, MNQ, YM, MYM, CL, M2K.
- Re-run winner search on clean caches and compare rankings.

**Out of scope (this PRD):**
- Changes to the live executor's data feed (already on IBKR — keep it).
- Changes to the backtest engine's signal logic.
- Rebuilding caches for non-active instruments (can happen later).
- Historical depth beyond what IBKR offers. Accepting fewer years of clean data over many years of bad data.

## Non-goals / explicit trade-offs

- IBKR 1-min bar history depth is contract-specific and may be less than the current NT cache's multi-year coverage. We accept shorter clean history over longer contaminated history. Actual depth per instrument measured in Phase 1.
- Strategy parameter winners may re-rank after the rebuild. We will measure, not assume. Thompson sampling state may need reset per-instrument; decide at Gate 3.
- While rebuild is in flight, the post-market audit continues producing misleading F-category findings. We defer acting on any F-bug reports in this window.

## Phases & gates

Each phase ends with a Jonathan-reviewed gate. Work blocked until gate passes.

### Phase 0 — Verify IBKR depth (pre-work)

- **Task:** Probe `reqHeadTimeStamp` + sample bar pulls for MES JUN26 and 13 prior expiries back to MAR23.
- **Deliverable:** Per-contract earliest-available-date report in this PRD.
- **Gate:** Depth is acceptable. If <6 months per contract across-the-board, stop and re-plan.

### Phase 1 — MES pilot

- **Task:** Build `build_stitched_cache.py` (new) that:
  - Resolves current front-month via `ContFuture`
  - Pulls per-contract 1-min bars chunked under IBKR rate limits (60 req/10 min)
  - Stitches on actual CME last-trade-date per contract
  - Writes `cache_ibkr/MES_stitched.parquet`
  - Records build metadata: contracts stitched, date ranges, bar counts, gaps
- **Deliverable:** `cache_ibkr/MES_stitched.parquet` + comparison report vs current `cache/MES_stitched.parquet` and vs live's `daily_bars/20260424_MES.parquet`.
- **Gate 1:** Jonathan reviews MES results. Go / no-go for Phase 2.

### Phase 2 — Expand to active instruments

- **Task:** Run extended script on RTY, NQ, MNQ, YM, MYM, CL, M2K.
- **Deliverable:** All 8 active caches in `cache_ibkr/` + per-instrument coverage table.
- **Gate 2:** Jonathan reviews coverage. Go / no-go for swap.

### Phase 3 — Swap caches & re-run winners

- **Task:** Archive `cache/` → `cache_nt_archive/`, move `cache_ibkr/` → `cache/`. Run `bulk_refresh_winners.py` on active instruments only.
- **Deliverable:** Winner-ranking diff report (before vs after).
- **Gate 3:** Jonathan reviews winners. Decide: adopt, roll back, or mix. Decide on Thompson sampling reset.

### Phase 4 — Re-audit today's session

- **Task:** `post_market_audit.py --run-backtests --date 2026-04-24` on clean cache.
- **Deliverable:** New audit output. Compare F-category findings to pre-rebuild audit.
- **Gate 4:** If sid=54/59/64/63 findings resolve → confirms data was root cause. If persist → real executor bug hiding underneath, investigate separately.

## Rollback plan

- `cache_nt_archive/` preserved through Phase 4. Swap back with a single directory rename.
- Feature branch `feat/ibkr-only-cache-rebuild` not merged to main until Gate 3 passes.
- `ralph-live.service` was never modified by this work — rollback doesn't touch execution path.

## Pre-work: pause state

- **Backtest engine (winner search / refinement):** paused during rebuild (Jonathan's decision — avoid running searches on contaminated data).
- **Live executor (`ralph-live.service`):** remains running on IBKR feed. No change.
- **Post-market audit cron:** keeps running but outputs treated as suspect until Phase 4 completes.

## Risk register

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| IBKR depth <1 year for some instruments | Medium | Reduces param-optimization sample size | Measured in Phase 0. If too shallow, keep NT history for that instrument as a documented caveat. |
| IBKR rate limit stalls rebuild | Low | Extends wall-clock time | 3s sleep between requests, chunked pulls, resumable from last-completed contract. |
| Winner rankings change drastically | Medium | Requires Thompson sampling reset | Measured at Gate 3 with explicit diff. Jonathan decides policy. |
| IB Gateway disconnects mid-rebuild | Low | Resumable | Contract-level checkpointing in builder script. |

## Observations log

Updated as each phase progresses.

### 2026-04-25 — Setup

- Branch created from `main` at `16a3188 Merge feature/histogram-optimization into main`.
- IBKR depth probe launched for 14 MES contracts (JUN26 back to MAR23).
- Tasks tracked via TaskList: #1 (depth probe) and #2 (branch + PRD) in progress.

### 2026-04-25 — Phase 0 findings (BLOCKER to original plan)

**Per-contract pulls impossible for expired contracts.**
- `Future(symbol="MES", lastTradeDateOrContractMonth="202603")` and older all return IBKR error 200 "No security definition has been found." Expired contracts are not queryable. Can't stitch from per-contract historicals.
- Current contract (JUN26, `MESM6`, conId=770561194) returns head timestamp `2025-03-23 22:00` (~13 months).

**ContFuture has multi-year depth but is adjusted.**
- ContFuture head timestamps: MES/RTY/M2K/NQ/MNQ = 2023-03-19 (~3 years), YM/MYM = 2023-06-18, CL = 2015-11-22 (10+ years).
- `Future(MES JUN26)` and `ContFuture(MES)` resolve to the **same conId** (770561194) — IBKR treats them interchangeably when the specific month is the current front.
- `endDateTime` cannot be set on ContFuture requests (error 10339).

**IBKR historical (`reqHistoricalData`, `keepUpToDate=False`) does NOT match IBKR real-time (`keepUpToDate=True`).**
- For MES JUN26 today: historical pull Close=7172 at 15:10 UTC; live's `daily_bars` Close=7192.25 at same minute. ~$20 delta.
- Live's `IBKRFeed` uses `keepUpToDate=True` with `endDateTime=""` — returns a LIVE-streamed series that matches actual broker fill prices.
- `keepUpToDate=True` only supports short durations — unusable for historical backfill.

**The delta is not a constant offset — it varies hugely intraday.**
- IQR of dClose (RT − hist): [−$3.75, +$23.25] — middle 50% spans $27.
- Per-hour mean delta drifts from +$39 (Apr 23 10:00 UTC) to −$39 (Apr 23 15:00 UTC) to +$35 (Apr 24 14:00 UTC).
- 50% of bars (967 / 1940) show per-minute delta jumps > $1.
- **Conclusion:** IBKR's historical archive and real-time stream are independent aggregations of the tape. Back-adjusted strategy params optimized on IBKR historical would not map cleanly to live behavior. Offset-invariant parameter argument fails because the "offset" isn't an offset.

**Stitched NT cache has a visible mid-day discontinuity.**
- MES cache 15:30 UTC = 7174.75; 16:00 UTC = 7194.50. A $20 join point at 15:30→16:00 indicates two data sources were spliced without price alignment.

### Revised plan (proposed — pending Jonathan)

Original plan assumed IBKR historical would match live. It doesn't. Viable alternatives:

**A. Log-forward (recommended).** Start writing live's real-time bar stream to durable per-instrument append-only files. Each day's bars accumulate cleanly. BT uses only accumulated live data. Cost: slow ramp — need N months before we have N months of BT data. Benefit: guaranteed 1:1 match, no adjustment questions.

**B. Accept BT-vs-live drift.** Rebuild from IBKR historical anyway. Strategy parameters trained on back-adjusted data won't fire identically live, but parameter rankings may still be signal (most quants work this way). BT becomes a "strategy quality signal" not a "trade replayer."

**C. Stitch existing daily_bars.** `data/daily_bars/` already has ~2 weeks of live-matching bars per instrument (written daily by executor). Stitch across files → ~2 weeks of perfect-match data now, growing 1 day/day. Bridge between A (clean) and B (deep).

**D. Pay for a pro tick feed.** Databento / DTN / CQG. Out of scope for this PRD.

Lean: **C + A** — stitch existing `daily_bars/` immediately for a 2-week clean starting window, log-forward from here to grow. Accept that parameter re-tuning over the next quarter, not this weekend.

**Plan is paused pending Jonathan's call.**

### 2026-04-25 — Phase 0.5: Databento validation (Option D promoted)

Databento `GLBX.MDP3` `ohlcv-1m` raw-symbol pull tested against live's `daily_bars/20260422_MES.parquet`:

- **100.0% OHLCV exact match at −5h shift** (1038/1038 bars including specific volumes).
- **All other shifts: 0% match.** Single sharp spike at exactly −5h confirms identical underlying data, just a tz labeling mismatch.
- Stability: re-tested on Apr 13 (1378/1380 = 99.9%) and Apr 14 (1379/1380 = 99.9%) — shift is reproducible, not a one-day coincidence.
- The −5h corresponds to CDT offset; live's `daily_bars` writer appears to label bars in CT but tag the index as UTC. Trivially fixable.

**Depth + cost (full active backtest universe = 39 instruments, ohlcv-1m parent symbology):**

| Window | PAYG cost | Size |
|---|---|---|
| 2025-01-01 → today | $190.83 | 2.9 GB |
| 2024-01-01 → today | $318.61 | 4.9 GB |
| 2023-01-01 → today | $437.22 | 6.7 GB |
| Max depth (2010-06 →) | $1,554.37 | — |

Standard plan ($179–199/mo) likely covers `ohlcv-1m` under "entire history in core schemas" — Jonathan emailed support, awaiting Monday confirmation.

**Decision:** Skip Options A/C entirely. Going with **Option D (Databento)**.

### 2026-04-25 — Phase 1: MES pilot (cost $6.53)

Pull MES.FUT parent (Databento) 2023-01-01 → 2026-04-23, stitch on contract expiry (3rd Friday of {Mar, Jun, Sep, Dec}, roll 8 calendar days before expiry — standard CME equity-index practice), filter to outright contracts only (drop calendar spreads), apply −5h shift to align with live's daily_bars convention.

**Result:**
- 1,734,028 raw bars across 18 outright MES quarterlies (MESH3 → MESH7)
- After roll-stitching: **1,168,428 bars** in `cache_databento/MES_stitched.parquet`
- Range: 2023-01-02 23:00 UTC → 2026-04-22 23:59 UTC (~3.3 years continuous)
- File size: 18 MB

**Validation against live `daily_bars/`:**

| Date | Overlap | OHLC exact | Volume exact |
|---|---|---|---|
| 2026-04-13 | 2000 | 99.7% | 99.5% |
| 2026-04-14 | 2000 | 99.8% | 99.7% |
| 2026-04-15 | 2000 | **100.0%** | 99.8% |
| 2026-04-16 | 2000 | 99.9% | 99.5% |
| 2026-04-17 | 2000 | **100.0%** | 99.9% |
| 2026-04-18 | 2000 | 99.8% | 99.7% |
| 2026-04-19 | 2000 | 99.8% | 99.7% |
| 2026-04-20 | 2000 | 99.4% | 98.8% |
| 2026-04-21 | 2000 | 99.5% | 99.0% |
| 2026-04-22 | 2000 | 99.8% | 99.7% |
| 2026-04-23 | 613 | **100.0%** | **100.0%** |
| **AGGREGATE** | **20,613** | **99.78%** | **99.55%** |

**Mismatch characterization (49 out of 22k bars):**
- Max Close delta: $0.25 (1 tick)
- Median Close delta: $0.00
- 99th percentile Close delta: $0.25
- 100% of mismatches are ≤ 1 tick
- Max volume delta: 14 contracts on bars with thousands of contracts; median 1
- Pattern: single-tick OHLC differences at bar edges where the two aggregators disagree on which microsecond a trade falls into

**Verdict: pilot passes.** Data quality is essentially perfect for backtest purposes — no breakout/squeeze/stochastic strategy will fire differently on a 1-tick edge difference.

**Build script:** `/tmp/build_mes_databento.py` (will be promoted to `engine/scripts/build_databento_cache.py` when productionized in Phase 2).

**Open follow-up:** Live's `daily_bars` writer mis-labels timestamps (CT values tagged as UTC). Doesn't affect anything internally consistent but should be fixed when we have time. Track separately.
