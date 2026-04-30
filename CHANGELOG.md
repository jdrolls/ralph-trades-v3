# Ralph Trades - Changelog

## [V4.1.23] - 2026-04-30 - Bracket exit order_id match + possibly-external fill classification (closes #127)

### Summary

MYM JUN26 fills on SimCT-Tradeify-2 (2026-04-30) appeared in `nt_executions` as orphans because the reconciler's 60s time-window position match had no way to definitively identify NT-native bracket SL/TP exits from Ralph's own orders vs. fills from a separate NT strategy on the same account.

Two improvements shipped:

**1. Order_id-direct position match (bypasses 60s window)**

`live_positions.stop_order_id` and `take_profit_order_id` are saved by `_try_save_bracket_order_ids` in the executor after a bracket entry fills. When the NT SL or TP fires, the webhook delivers the fill with the matching `order_id`. The reconciler now checks this before falling back to the time-window query — `POSITION_ORDER_ID_MATCH_SQL` matches the fill to the position directly, regardless of how much time elapsed since `closed_at` was set. This fixes cases where CrossTrade REST position-poll detected the close before the NT webhook fill arrived, causing the 60s window to expire before reconciliation ran.

**2. `possibly_external` classification for unrecognized order_ids**

After all match attempts fail (past grace window), if the fill carries a non-NULL `order_id` that does NOT appear in any Ralph `live_positions.stop_order_id`/`take_profit_order_id` on this account, the fill is logged as `possibly_external_fill` (INFO, not WARNING) and excluded from the orphan alert threshold. This correctly identifies fills from separate NT strategies running alongside Ralph (e.g. a manual MYM strategy on the same Tradeify account) rather than treating them as Ralph fill-misses.

Fills with NULL or zero `order_id` are conservatively treated as true orphans (existing behavior).

### Changes

**services/nt-webhook/reconciler.py**
- New `POSITION_ORDER_ID_MATCH_SQL`: matches NT fill to `live_positions` via `stop_order_id`/`take_profit_order_id` — bypasses time window for definitive bracket exit matches.
- `try_match_to_position`: tries order_id match first; falls back to time-window `POSITION_MATCH_SQL`. New `match_type="order_id"` logged for bracket exits.
- New `is_possibly_external_fill`: checks whether fill's `order_id` is absent from all Ralph bracket positions on this account. Returns False conservatively when `order_id` is NULL.
- `reconcile_once`: adds `possibly_external` counter; branches orphan block on `is_possibly_external_fill`.
- `_notify_orphan_alert`: accepts optional `external_count`; shows possibly-external count in alert body when non-zero. Alert threshold still based on true orphans only.
- Updated module docstring with `possibly_external` classification entry.

### Acceptance criteria met
- Fills whose `order_id` matches a `live_positions.stop_order_id`/`take_profit_order_id` → `matched_position` (match_type=order_id), not orphan
- Fills with unrecognized non-NULL `order_id` on a sim_account → `possibly_external_fill` log at INFO, excluded from orphan alert
- Fills with NULL `order_id` → existing orphan/pending behavior unchanged
- Telegram orphan alert threshold counts true orphans only; possibly-external count shown as footnote when >0

---

## [V4.1.17] - 2026-04-29 - Daily bar export completeness check + gap fill (closes #83)

### Summary

`engine/data/daily_bars/{YYYYMMDD}_{SYMBOL}.parquet` files for ES-family instruments ended at 14:59 UTC (09:00 MST) on 2026-04-28 even though the session ran until 20:00 UTC. Root cause: IBKR `keepUpToDate` subscription dropped at session open; the export at session close wrote the frozen in-memory buffer with no completeness check, no alert, and no recovery.

### Changes

**engine/src/live/executor.py**
- `_export_daily_bars_per_instrument` made `async`; call site updated to `await`.
- Per-instrument completeness check: computes `session_end_utc` from strategy `end_time` configs, checks `last_bar >= session_end - 5min`.
- If short: calls `await self.md_feed.fetch_gap_bars(instrument_id, gap_start)` (one-shot historical re-fetch), re-reads buffer, writes parquet regardless.
- If still short after fill: logs `daily_bar_export_short` + fires `_notify_bar_export_short` Telegram.
- Watchdog stale-bar window extended `< 16` → `< 17` ET (CME trades until 17:00 ET before maintenance).
- New `_notify_bar_export_short` Telegram helper (same pattern as `_notify_ibkr_stuck`).

**engine/src/tradovate/ibkr_feed.py**
- New `fetch_gap_bars(instrument_id, from_dt)`: one-shot `keepUpToDate=False` reqHistoricalDataAsync for a specific time window; merges bars into `_bars` buffer, updates `_last_bar_update`. Returns `[]` gracefully if not connected or contract unknown.

### Acceptance criteria met
- Export checks `last_bar >= session_end - 5min`; logs `daily_bar_export_gap_detected` and attempts fill before writing
- Telegram fires `daily_bar_export_short` if gap persists after fill attempt
- Partial parquet always written (partial > nothing)

## [V4.1.18] - 2026-04-29 - Race-fill-miss fix (closes #84)

### Summary

45 NT fills (8.4% of broker fills) were not written to Ralph DB on 2026-04-28 due to three root causes: fast-SL race window, multi-ticket partial fills, and missing NT-backed fallback recovery.

### Changes

**engine/src/live/executor.py**
- `_fast_poll_after_send`: delays changed from `(1.0, 1.5, 1.5)` (T+1/T+2.5/T+4) to `(1.0, 2.0, 2.0)` (T+1/T+3/T+5) — wider polling window catches more sub-5s open+close trades.
- New `_try_nt_execution_recovery(pending)`: called from the 60s discard path before marking an order as Discarded. Queries `nt_executions` for matching entry+exit fill pair; if both found, synthesizes a closed `live_positions` row with realized_pnl. Catches fast-SL fills that closed before all CT position-poll ticks fired.

**services/nt-webhook/reconciler.py**
- `ORDER_MATCH_SQL`: changed `quantity = %(quantity)s` to `quantity >= %(quantity)s`; exclusion subquery changed from "any match" to "qty-sum >= order qty" to allow partial fill accumulation across multiple NT tickets.
- `try_match_to_order`: returns `(order_id, order_quantity)` tuple; caller logs `partial_fill_match` when exec qty < order qty.
- New `_notify_orphan_alert`: sends Telegram message when `stats["orphan"] > ORPHAN_ALERT_THRESHOLD` (default 5, env-configurable via `RECONCILE_ORPHAN_ALERT_THRESHOLD`). Reads `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` from env; skips silently if unset.

**services/nt-webhook/.env**
- Added `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` placeholder vars for reconciler Telegram alerts.

### Acceptance criteria met
- NT execution fallback ensures entry+SL in <5s produces live_positions row with realized_pnl
- Reconciler partial fill accumulation reduces orphan count for multi-ticket orders
- Telegram alert fires when daily orphan count > 5

## [6.0.0] - 2026-04-26 - Databento Data Migration + Three-Track Reset

### Major changes (data architecture)

- **Backtest data source switched from NT-stitched cache to Databento `ohlcv-1m`** for all 39 instruments, full 16-year history (~2.1 GB total). Driven by audit findings on 2026-04-24:
  - NT historical exports were missing 10–50× the volume during news-driven minutes
  - NT-stitched cache had a stale manifest pointing at MAR26 contracts (expired Mar 2026) — every audit since the roll was comparing live to broken-contract data
  - IBKR `reqHistoricalData` (ContFuture) and IBKR `keepUpToDate=True` real-time disagree on per-bar OHLC by ~$20 for MES — independent aggregations of the tape
  - Databento validated at 100% OHLCV match vs live's `daily_bars` for MES Apr 22 (1038/1038 bars exact, including volume)

- **New cache layout**:
  - `engine/data/nt_exports/cache/` — symlink → `cache_databento/` (active engine read path)
  - `engine/data/nt_exports/cache_databento/` — Databento ohlcv-1m, 39 instruments
  - `engine/data/nt_exports/cache_databento_bbo1m/` — top-of-book BBO @ 1m, 39 instruments × 12 months (135 MB)
  - `engine/data/nt_exports/cache_databento_tbbo/` — trade + BBO at trade time, 7 indices × 12 months (~5 GB) [CL pending]
  - `engine/data/nt_exports/cache_databento_trades/` — full trade tape, 8 active instruments × 3 months (~1.1 GB)
  - `engine/data/nt_exports/cache_nt_archive/` — preserved old NT cache for rollback

- **Stitching algorithm**: switched from "3rd Friday of contract month" expiry-based rolls (correct only for quarterly index futures) to **volume-based contract selection** (highest-volume contract per day = active contract). Works for all instrument families. CL specifically uses Databento `c.0` continuous series with -4h NYMEX shift (~95% annual match to IBKR ContFuture; 5-day-per-quarter divergence during roll periods).

### Validation

- Active live instruments (7 indices) all validated at **99–100% exact OHLCV match** against `daily_bars/`:
  - MES 99.71%, NQ 99.42%, MNQ 99.37%, RTY 99.85%, YM 99.66%, MYM 100.00%
  - M2K (no daily_bars to compare; same trade tape as RTY)
- CL at 62% (mismatches confined to 5-day quarterly roll windows; data quality outside rolls is identical)

### Live-strategy decisions (Track 1 — re-evaluated 13 winners on clean data)

- **Disqualified and paused** (`is_enabled=false`):
  - sid=58, 71 — orb MES (forward_score 54.5 → 1.2 on clean data)
- **Marginal — flagged for monitoring**:
  - sid=70 — orb MNQ (forward 100 → 56.1)
  - sid=49 — trend_mtf YM (recent 100 → 82.4)
  - One of sid=54/57/65 — orb RTY (forward 100 → 79.7)
- **Hold** — all 9 other live strategies passed at 100/100/100 on clean data

### Pipeline / infrastructure

- New scripts:
  - `scripts/build_databento_ohlcv.py` — streaming chunk-write, volume-based stitch
  - `scripts/build_databento_bbo1m.py` — same approach for L1 quotes
  - `scripts/build_databento_tbbo.py` — trade-with-BBO for slippage modeling
  - `scripts/build_databento_trades.py` — raw trade tape
  - `scripts/build_databento_cl_continuous.py` — CL-specific via Databento c.0
  - `scripts/convert_v3_fast.py` — post-process to engine format (DateTime index + is_session_close)
  - `scripts/validate_active_fast.py` — sampling-based validation against daily_bars
- Killed services: `ralph-engine.service` (coordinator) + bulk_refresh_winners run that was generating new winners from contaminated NT data
- Disabled timers: `ralph-winner-reeval.timer`, `ralph-winner-refresh.timer`

### DB snapshots (forensic preservation)

- `winners_pre_databento_20260426` — full winners table snapshot before any re-evaluation (13,865 rows)
- Pending Track 2: archive `bandit_weights`, `optimizer_state`, `regime_history`, `space_exhaustion`

### Storage

- Archived `engine/data/results/` (20 GB contaminated-era trial outputs) to Jarvis at `~/dora-archive/2026-04-25-pre-databento-reset/`
- Net dora disk impact post-migration: +~9 GB (Databento data) - 20 GB (results to Jarvis after delete) = ~-11 GB net free

### Track plan (in progress)

- **Track 1** (re-evaluate live winners on clean data): COMPLETE for 13/13 active. See above.
- **Track 1b** (re-evaluate ALL ~13,865 winners on clean data): in progress, ~4–8 hr ETA.
- **Track 2** (reset learning state + parallel discovery): scheduled to start after Track 1b completes. Will TRUNCATE bandit_weights/optimizer_state/regime_history/space_exhaustion and restart coordinator on clean data.
- **Track 3** (compare contaminated-era vs clean-era winners): 4–8 weeks out.

### Pending follow-ups

- TBBO CL re-pull using c.0 approach (currently last instrument, was using broken expiry rule)
- Trades CL re-pull (same)
- BBO1M validation across all 39 instruments
- Dashboard / leaderboard audit for new cache + Track 2 reset state

---

# Ralph Trades - Changelog

## [4.0.6] - 2026-03-24 - Live Executor Faithful Execution

### Fixed
- **TP/SL units mismatch** — Tradovate bracket API `profitTarget`/`stopLoss` expect POINTS, but executor was passing raw tick counts. For ES/MES (tick_size=0.25), this caused 4x wider targets (16pt TP instead of 4pt, 39pt SL instead of 9.75pt). Now correctly converts: `tp_points = tp_ticks * tick_size`. Discovered via Golden Eagle live trading loss (-$12,562 in one day).
- **Missing multi-timeframe filter** — Live executor passed a single 1m DataFrame to `generate_signals()` for all strategies, but MTF strategies (e.g., `trend_mtf`) expect a dict `{"1m": df, "15m": df_15m}`. Without the dict, the 15m HTF trend filter was silently disabled, doubling signal count with unfiltered noise. Executor now checks `module.required_timeframes` and resamples 1m bars to build higher timeframes.
- **Position stacking** — Executor had no flat-position check before entry, allowing multiple entries on rapid signals (stacking to 10 contracts). Backtester only enters when flat (`position == 0`). Added `if strategy.current_position != 0: return None` gate to `generate_signal()`.

### Changed
- `TradovateTrader.place_bracket()` parameters renamed from `take_profit_ticks`/`stop_loss_ticks` (int) to `take_profit_points`/`stop_loss_points` (float) with updated docstring.
- `LiveStrategy` dataclass gains `tick_size` field, computed from `instruments.tick_value / instruments.point_value` at startup.
- Both `engine/src/executor.py` and `engine/src/live/executor.py` updated with all three fixes.

## [5.0.0] - 2026-03-12 - Apex 4.0 Engine Overhaul

### Added
- **V5 composite scoring** (0-100): 60% market edge (Sharpe/Sortino/MaxDD) + 30% PA sustainability + 10% eval pass rate. Replaces old 3-phase additive scoring (0-300).
- **Apex 4.0 simulator** — 2-mode system (Eval + PA) replacing 3-phase (Sprint/PA Builder/Income). Eval has no consistency rule, no min days. PA has contract scaling, safety net floor, 50% consistency.
- **EOD drawdown support** — End-of-Day trailing drawdown option alongside existing intraday trailing.
- **Legacy winner archival** — 3,050 pre-V5 winners archived (`status = 'archived'`, `rule_version = 'legacy'`). Accessible via `?include_legacy=true` API parameter.
- **"Show Legacy" toggle** on leaderboard — defaults to V5-only winners, toggle reveals archived winners for live trading use.
- **Dashboard V5 update** — Navigation shows "RALPH V5.0", V5 score labels (Eval Pass Rate, PA Sustainability, Payout Cycles), phase indicators use V5 thresholds, tooltips rewritten.
- **DB views** for legacy toggle: `category_summary_all` and `category_leaderboard_all` include archived winners.
- **V5 reset timestamp** (`2026-03-12 17:26:00 UTC`) — all stats/leaderboard queries filter to post-reset runs only.

### Changed
- **Score field semantics**: `optimization_score` is now the primary V5 composite (0-100). `phase1_score`/`phase2_score`/`phase3_score` repurposed for eval/PA/payout metrics (0-100 each). Old `apex_potential_score` (0-300) still populated for backward compatibility.
- **Metals suspended** — GC, SI, SIL, MGC, HG, PL flagged inactive (Apex-wide ban, no return date). 32 active instruments (was 38).
- **Fresh learning** — `bandit_weights` and `optimizer_state` truncated for clean V5 start.

### Fixed
- **Leaderboard showing legacy winners** — `category_summary` view updated to exclude archived winners by default.
- **Phase pass rates showing 10000%+** — V5 phase scores are 0-100 (not 0-1), API now divides by 100 for display.
- **Total runs count inflated** — Stats queries now filter to post-V5-reset timestamp instead of all-time.

## [4.0.4] - 2026-02-16 - Live Trading Fixes

### Fixed
- **Winner status filter** — `winners-available` endpoint now includes `validated` winners (was `discovered` only, missing 425+ refined strategies).
- **Score display** — Dashboard live page uses `apex_potential_score` instead of `optimization_score` (fixes 70.6 vs 219.5 discrepancy for legacy winners).
- **live_enabled cleanup** — Disable endpoint clears `winners.live_enabled` flag (prevents stale button state in explorer).

### Added
- **Live executor deployed** — `ralph-live.service` (system-level, `sudo systemctl`) running with Tradovate demo.
- **Deploy scripts** — `deploy-api.sh` and `deploy-dashboard.sh` for quick service restarts after rsync.

## [4.0.3] - 2026-02-15 - Stale Refinement Cleanup

### Fixed
- **Orphaned in-progress refinement records** - Refinement workers killed by SIGKILL during engine restarts left winners stuck in `in_progress` forever (194 records accumulated over ~13 days). Added startup cleanup (resets all `in_progress` → `pending`) and periodic watchdog (every 30 min, resets records >4 hours old) to `coordinator.py`.

## [4.0.2] - 2026-02-15 - Per-Instrument Exploration Floor

### Added
- **Per-instrument exploration floor** - `select_instrument()` prioritizes instruments below `RALPH_MIN_TRIALS_PER_INSTRUMENT` (375) before falling back to uniform random. 7 new V4.0 instruments (ZC, ZS, ZW, ZM, ZL, MET, 6S) had ~42-44 runs vs 3,000-8,000+ for established instruments.
- **`_instrument_trial_cache`** - In-memory cache derived from existing pair cache at startup, incremented in `save_run()`. No new DB queries.
- **`RALPH_MIN_TRIALS_PER_INSTRUMENT`** config setting (default 375 = 25 per-pair × 15 strategies)

## [4.0.1] - 2026-02-15 - Deployment Bugfixes

### Fixed
- **Duplicate instruments** - 11 instrument pairs (e.g., `YM` + `YM.v.0`) merged. Canonical format: `.v.0` suffix. 38 active instruments.
- **Service file paths** - Nightly timers used `/home/ralph/` instead of `/home/administrator/`
- **structlog logging crashes** - 37 calls across 7 files converted from structlog-style to stdlib format
- **Contract symbol generation** - `get_front_month_symbol()` strips `.v.0` before generating Tradovate symbols

## [4.0.0] - 2026-02-14 - Live Trading + Performance Monitoring

### Added
- **Tradovate API client** (`engine/src/tradovate/`) - Auth, REST client, contracts, data, trading, WebSocket
- **Live trading engine** (`engine/src/live/`) - Executor, risk manager, session management
- **Scheduled jobs** (`engine/src/jobs/`) - Data refresh (23:00 UTC), winner re-evaluation (23:30 UTC)
- **Performance monitoring** (`engine/src/monitoring/`) - Degradation detection
- **Live dashboard** (`dashboard/src/app/live/`) - Overview, strategies, positions, accounts pages
- **13 new API endpoints** under `/api/live/*` and `/api/performance/*`
- **6 new database tables** - `winner_performance`, `sim_accounts`, `live_strategies`, `live_orders`, `live_positions`, `live_fills`
- **7 new instruments** - ZC, ZS, ZW, ZM, ZL, MET, 6S (38 total active)

## [3.15.0] - 2026-02-09 - Strategy Quality & Performance Sprint

### Added
- **Per-strategy slippage tiers** - `SLIPPAGE_TIERS` dict with `aggressive` (eta=0.02), `standard` (eta=0.05), `pessimistic` (eta=0.10). 5 scalping strategies set to `aggressive` to fix structural unprofitability
- **ATR expansion filters** - `atr_ratio_threshold` as Bayesian hyperparameter (0.8-1.5) for `orb`, `donchian`, `keltner`, `bb_squeeze`. ATR(14)/ATR(50) ratio filters false breakouts in ranging markets
- **O(n) indicator algorithms** - 6 functions in `numba_lib.py` optimized from O(n*w) to O(n): `std_numba`, `bollinger_bands_numba`, `stochastic_numba`, `donchian_channel_numba`, `rolling_high_numba`, `rolling_low_numba`
- **DB pair trial cache** - `_count_pair_trials()` bulk-loaded via GROUP BY at startup, incremented in-memory on `save_run()`
- **Dimension mismatch safety guard** in `bayesian.py` `load_state()` prevents crashes on schema changes

### Changed
- **VA strategy rewritten** - `va.py` completely rewritten from SMA+std (duplicate of `mr`) to session-resetting VWAP + ATR bands
- **Hierarchical Thompson Sampler** enabled via `RALPH_USE_HIERARCHICAL_BANDIT=true`
- **Exploration floor bumped** to 100 trials/pair (`RALPH_MIN_TRIALS_PER_PAIR=100`) to guarantee fresh runs after learning reset
- **Learning reset migration** - Bandit weights and optimizer states reset for 10 strategies (`grid_scalp`, `rsi_bounce`, `micro_scalp`, `bb_fade`, `vwap_bands`, `va`, `orb`, `donchian`, `keltner`, `bb_squeeze`)

### Documentation
- Full documentation audit and synchronization (49 files reviewed)

---

## [3.14.7] - 2026-02-07 - Dashboard Worker Count Fix

### Fixed
- **Dashboard sends `{}` to API** - `RefinementControl.tsx` was hardcoding old worker counts (`discovery_workers: 5` for stop, `2+2` for start), bypassing API defaults. Now sends empty body so API defaults apply.
- **Info text corrected** - "reduced to 2" changed to "reduced to 4" in refinement controls

### Changed
- `engine/src/config.py` - Default `ralph_workers` from 5 to 16
- `engine/src/coordinator.py` - Default `n_workers` from 5 to 16
- `scripts/ralph-engine.service` - `--workers 16`, `MemoryMax=20G`
- `engine/state/mode.json` - `discovery_workers` from 5 to 16

### Documentation
- Updated 30+ stale references across 10 files (worker counts, systemd commands)

---

## [3.14.6] - 2026-02-05 - Refinement Race Condition Fix

### Fixed
- **Atomic winner claiming** - Refinement workers now use `FOR UPDATE SKIP LOCKED` to claim unique winners
- **12 parallel refinements** - All 12 refinement workers process different winners simultaneously (was 3 due to race condition)

---

## [3.14.5] - 2026-02-04 - API Worker Count Fix

### Fixed
- **API default worker counts** - Corrected to 4 discovery + 12 refinement (was 2+2)
- **Stop refinement** - Now correctly restores 16 discovery workers (was 5)

---

## [3.14.4] - 2026-02-03 - Per-Pair Exploration Floor

### Changed
- **25 trials per strategy-instrument pair** before Thompson Sampling dominates
- Ensures every pair gets minimum exploration regardless of overall strategy performance

---

## [3.14.3] - 2026-02-03 - Bandit & Optimizer Fixes

### Fixed
- **Dimension mismatch errors** in Bayesian optimizer resolved
- **Bandit success criteria** aligned with actual winner criteria

---

## [3.14.0] - 2026-02-03 - Fractional Contract Sizing

### Added
- **`contract_size` as Bayesian hyperparameter** - Values: 0.1, 0.2, 0.5, 1.0, 2.0
- **Micro contract support** - 0.1 = 1 micro, 0.2 = 2 micros, etc.
- **Fee calculation** - `calculate_fee_for_contract_size()` handles different fee structures
- **Trade scaling** - `scale_trades_for_contract_size()` adjusts P&L and drawdown proportionally
- **Retrospective analysis** - Found 20 new diverse winners at fractional sizes from existing runs

### Changed
- `contract_size` column added to runs and winners tables
- Database migration: `scripts/migrate_v3-14_contract_size.sql`

---

## [3.13.0] - 2026-02-02 - Scalping Suite

### Added
5 new high-frequency strategies designed for Phase 2/3 consistency:

| Strategy | Type | Trades/Day | Description |
|----------|------|------------|-------------|
| `rsi_bounce` | mean_reversion | 20-40 | RSI extremes + ATR bands + rejection |
| `vwap_bands` | mean_reversion | 10-20 | VWAP deviation + RSI confirmation |
| `micro_scalp` | trend_following | 15-30 | EMA trend + RSI pullback |
| `bb_fade` | mean_reversion | 15-25 | Bollinger Band touch fade |
| `grid_scalp` | mean_reversion | 30-50+ | Range grid trading |

### Changed
- **Strategy count:** 10 → 15
- All new strategies use Numba-accelerated indicators
- Database: New strategy_types rows seeded

---

## [3.12.0] - 2026-02-01 - CRITICAL Timeframe Bug Fix

### 🚨 Critical Fix: All Strategies Now Respect base_timeframe

**The Bug:** All 9 strategies had `extract_df(data, "1m")` hardcoded, completely ignoring the `base_timeframe` parameter. V3.8's timeframe exploration feature was broken since release.

**Evidence:**
| Timeframe | Avg Trades (BEFORE) | Avg Trades (AFTER) | Ratio |
|-----------|---------------------|--------------------| ------|
| 1m | 4,512 | 13,311 | baseline |
| 5m | 6,526 (WRONG!) | 5,639 | 0.42x ✅ |
| 15m | 6,100 (WRONG!) | 3,111 | 0.23x ✅ |

Before: 5m and 15m had MORE trades than 1m (impossible - they were using 1m data!)
After: Trades properly decrease on longer timeframes.

### Fixed
All 9 strategy files in `engine/src/strategies/`:
- `mr.py`, `trend.py`, `orb.py`, `donchian.py`, `va.py`
- `keltner.py`, `bb_squeeze.py`, `stoch_pop.py`, `session_mom.py`

```python
# Before (BROKEN):
df = extract_df(data, "1m")

# After (FIXED):
base_tf = params.get("base_timeframe", "1m")
df = extract_df(data, base_tf)
```

### Impact
- Timeframe exploration now actually works
- Bayesian optimizer can discover optimal timeframes per strategy/instrument
- Expect to start seeing 5m and 15m winners

---

## [3.11.2] - 2026-02-01 - Profit Factor Threshold Fix

### Changed
- **Lowered `winner_min_profit_factor`** from 1.2 to 1.05

### Rationale
High-scoring strategies with excellent Apex phase pass rates (94% P1, 90% P2, 74% P3) were being blocked because their profit factor was only 1.10. For Apex trading, phase pass rates matter more than raw profit factor - a strategy that consistently passes evaluations is more valuable than one with high PF that fails phases.

---

## [3.11.1] - 2026-02-01 - Refinement Queue Fix

### Fixed
- **Orphaned in_progress items** - Refinement stop now resets stranded items to pending
- **Refinement start cleanup** - Resets stale in_progress items from previous crashes

### Changed
- **Balanced refinement queue** - Now takes top 4 from each phase (P1, P2, P3) instead of top 10 overall
- API version bumped to 3.11.1

### Files Changed
- `api/src/index.ts` - Added cleanup in start/stop refinement endpoints
- `engine/src/main.py` - Phase-balanced refinement queue selection

---

## [3.11.0] - 2026-02-01 - Exploration/Exploitation Rebalancing

### 🎯 Major Feature: Strategy Diversity Fix
Addresses 104/104 winners coming from a single strategy type (`mr`).

### Root Cause Analysis
| Issue | Effect |
|-------|--------|
| 1,000 independent arms | No information sharing across instruments |
| No exploration floor | Early lucky strategies dominate forever |
| EI acquisition function | Exploits known peaks, avoids exploration |
| Additive phase scoring | Phase 1 gaming viable |
| Binary success signal | 49% winner treated same as total failure |

### Added Exploration Stack
1. **Exploration Floor** - 200 trials minimum per strategy before TS dominates
2. **Epsilon-Greedy** - 15% random exploration breaks feedback loops
3. **UCB Acquisition** - κ=2.576 (99% CI) for Bayesian exploration
4. **Phase Gate** - P2/P3 must achieve 30% for full score
5. **Consistency Penalty** - Penalizes non-deployable strategies

### Configuration
```env
RALPH_EXPLORATION_EPSILON=0.15
RALPH_MIN_TRIALS_PER_STRATEGY=200
RALPH_PHASE_GATE_THRESHOLD=0.30
RALPH_CONSISTENCY_PENALTY_ENABLED=true
RALPH_USE_UCB_ACQUISITION=true
RALPH_UCB_KAPPA=2.576
```

### Files Changed
- `engine/src/config.py` - 6 new exploration settings
- `engine/src/learning/bandit.py` - Epsilon-greedy + HierarchicalThompsonSampler
- `engine/src/learning/bayesian.py` - UCB/LCB acquisition function
- `engine/src/core/apex.py` - Multiplicative phase gating
- `engine/src/main.py` - Exploration floor logic

---

## [3.10.2] - 2026-02-01 - Systemd Services

### Fixed
- **Dual systemd service conflict** - Disabled user-level engine service, using system-level only
- **API OOM kills** - Reduced workers from 6 to 5, leaving ~6GB free for API and system
- **Dashboard showing zeroes** - Root cause was API killed by OOM from memory pressure

### Changed
- Engine now runs via system-level systemd service (`/etc/systemd/system/ralph-engine.service`)
- API runs via user-level systemd service (`~/.config/systemd/user/ralph-api.service`)
- Worker count reduced from 6 to 5 (optimal for 11GB RAM)
- mode.json synced with systemd service config

### Documentation
- Updated INFRASTRUCTURE.md with complete systemd section
- Updated RUNBOOK.md Quick Reference to use systemctl commands
- Added systemd service conflict to KNOWN_ISSUES.md
- Updated all docs to reference 5 workers instead of 6

### Memory Profile
| Metric | Value |
|--------|-------|
| Workers | 5 |
| Memory per worker | ~1.2GB |
| Total engine memory | ~5.4GB |
| Available memory | ~6GB |

> **Note:** Memory profile above was for the original 11GB RAM server. After upgrade to 32GB RAM (V3.14.4+), workers run at 16 with ~0.5GB/worker (COW memory sharing from V3.10.1 preloading fix).

---

## [3.10.1] - 2026-02-01 - Preloading Fix

### Fixed
- **Preloading now works with multiprocessing** - Moved preload from worker init to coordinator main() BEFORE spawning workers
- Workers inherit pre-populated `DataLoader._global_cache` via fork's copy-on-write (COW) memory sharing
- No more OOM issues or multiprocessing conflicts from redundant loading

### Changed
- `coordinator.py` - Calls `DataLoader(preload=True)` before `WorkerCoordinator.start()`
- `main.py` - Workers use `preload=False` (cache already populated by coordinator)
- Updated docs to V3.10.1

### Expected Improvement
With preloading enabled, data access drops from ~300ms (parquet read) to ~1ms (in-memory).
Expected throughput increase: 2-3x over V3.10.0 baseline.

---

## [3.10.0] - 2026-02-01 - Triple Bottleneck Optimization

### ⚡ Major Performance Improvements
Addresses three remaining bottlenecks after V3.9 Numba JIT optimization.

| Optimization | Before | After | Improvement |
|--------------|--------|-------|-------------|
| Signal Generation | 300-500ms (pandas) | 30-50ms (Numba) | 10x faster |
| Apex Evaluation | 2-35s (all strategies) | <1s (losers) / 35s (winners) | 20-80x for losers |
| Data Preloading | N/A | Disabled* | *Multiprocessing conflict |

### Added
- **Numba Indicator Library** (`engine/src/indicators/numba_lib.py`) - JIT-compiled EMA, SMA, RSI, ATR, Stochastic, Bollinger, Donchian, Keltner, Z-Score, Momentum
- **Apex Early-Exit** (`engine/src/core/apex.py`) - `quick_phase1_check()` skips full eval for losing strategies
- **Data Preloading** (`engine/src/data/loader.py`) - Class-level cache with `preload=True` option (currently disabled)

### Changed
- All 10 strategies migrated to use Numba indicators with pandas fallback
- Reduced contract size options in Apex eval: `[0.5, 1.0, 2.0]` (was 5 options)
- `evaluate_strategy_for_apex_v310()` replaces previous Apex evaluation

### Known Issues
- **Preloading disabled:** Each worker tried to preload 26 instruments (~3GB each), causing OOM and multiprocessing conflicts. Uses on-demand parquet cache instead.

### Performance Results (Measured)
| Metric | Value |
|--------|-------|
| Fast runs (<1s) | 41% |
| Medium runs (1-10s) | 24% |
| Full Apex runs (>10s) | 35% |
| Average run time | ~15s |
| Runs/minute (6 workers) | ~14 |
| **Runs/hour (6 workers)** | **~864** |

### 📁 Files Changed
- `engine/src/indicators/numba_lib.py` (NEW)
- `engine/src/indicators/__init__.py` (NEW)
- `engine/src/core/apex.py` - Added v310 evaluation
- `engine/src/data/loader.py` - Class cache + preload
- `engine/src/main.py` - Uses v310 Apex eval
- All strategy files - Numba indicator integration

---

## [3.9.0] - 2026-02-01 - Numba JIT Optimization

### ⚡ Major Performance Improvements
40x faster backtests via Numba JIT compilation.

| Optimization | Before | After | Improvement |
|--------------|--------|-------|-------------|
| Backtest loop | ~4.6s (Python) | ~0.11s (Numba JIT) | 40x faster |
| Session close detection | 8000ms (TZ per-bar) | 26ms (pre-computed) | 300x faster |
| Apex simulation | Sequential | Batched Numba | 2x faster |

### Added
- **Numba JIT Backtest** (`engine/src/backtest/vectorized.py`) - `run_backtest_numba()` compiles core loop to native code
- **Pre-computed Session Close** - Flags stored in parquet cache as `is_session_close` column
- **Signal Pre-filtering** - When flat, jump directly to bars with signals (90-95% fewer iterations)
- **Batched Apex Simulation** (`engine/src/core/apex.py`) - `run_sim_batch_numba()` for all starting dates

### Changed
- Cache invalidation: Delete `engine/data/nt_exports/cache/*.parquet` to rebuild with new columns

### Performance Results
| Metric | V3.8.2 | V3.9.0 |
|--------|--------|--------|
| Backtest time | ~4.6s | ~0.11s |
| Full run (w/Apex) | ~80s | ~0.5s |
| Runs/minute (1 worker) | ~0.75 | ~117 |

### 📁 Files Changed
- `engine/src/backtest/vectorized.py` - Added Numba JIT function
- `engine/src/core/apex.py` - Batched Numba simulation
- `engine/src/data/loader.py` - Pre-computes `is_session_close` in parquet cache

---

## [3.8.2] - 2026-02-01 - Performance Optimization

### ⚡ Major Performance Improvements
Comprehensive optimization pass reducing average execution time by ~45%.

| Optimization | Before | After | Improvement |
|--------------|--------|-------|-------------|
| Data loading (parquet cache) | ~12s | ~0.3s | **40x faster** |
| Session close checks | O(n) per-bar | O(n) one-time | Vectorized |
| Memory usage | Reload per run | In-memory cache | Reduced I/O |

### Added
- **Parquet cache** in `engine/src/data/loader.py` - Converts NT exports to parquet on first load
- **In-memory data cache** - `DataLoader._data_cache` holds loaded data between runs
- **Vectorized TZ conversion** in `engine/src/backtest/vectorized.py` - Pre-computes session close flags

### Changed
- **Coordinator workers** - Increased from 5 to 6 workers (matching VPS cores)
- **systemd service** - Updated `scripts/ralph-engine.service` for 6 workers

### Performance Results
- Avg execution time: ~130s → ~80s per full run (including Apex evaluation)
- Throughput: ~2.6 runs/minute with 6 parallel workers
- Data loading: 40x faster after initial cache build

### 📁 Files Changed
- `engine/src/data/loader.py` - Parquet cache + in-memory caching
- `engine/src/backtest/vectorized.py` - Vectorized session close detection
- `scripts/ralph-engine.service` - 6 workers via systemd

---

## [3.8.1] - 2026-01-31 - Phase Weight Configuration

### ⚙️ Configurable Phase Prioritization
Most winning strategies perform well in Phase 1 but struggle in Phase 2/3. Added environment variables to prioritize specific phases during optimization.

```env
RALPH_PHASE1_WEIGHT=0.2   # Sprint (fast)
RALPH_PHASE2_WEIGHT=0.6   # PA Builder (prioritized)
RALPH_PHASE3_WEIGHT=0.2   # Income (sustainable)
```

### 🐛 Engine Bug Fixes
- **Fixed:** Strategy lookup using full name ("Opening Range Breakout") instead of ID ("orb")
- **Fixed:** Timeframe not preserved after `pop()` - optimizer.record() received None
- **Fixed:** 279 corrupted optimizer states with invalid `base_timeframe` values cleared
- **Added:** In-memory data caching in DataLoader to reduce disk I/O

### 🐛 Dashboard Fixes
- **Fixed:** NaN% and NaNd in leaderboard Pass Rate and Avg Days columns
- **Fixed:** P1/P2/P3 tabs now show filtered results correctly
- **Fixed:** Variants dropdown now loads all variants (was showing "No variants found")
- **Root Cause:** V3.8 migration replaced `category_leaderboard` view with simplified version missing phase columns

### 📁 Files Changed
- `engine/src/main.py` - Strategy ID lookup fix, timeframe validation/preservation
- `engine/src/data/loader.py` - Added `_data_cache` for in-memory caching
- `engine/src/config.py` - Added `RALPH_PHASE1/2/3_WEIGHT` env vars
- `api/src/index.ts` - Fixed variants endpoint to use `base_timeframe` column
- `scripts/migrate_v3-8-1_fix_category_view.sql` - Restored full category view

---

## [3.8.0] - 2026-01-31 - Timeframe Exploration

### 🎯 Major Feature: Timeframe as Bayesian Hyperparameter
The engine now automatically explores different base timeframes (1m, 5m, 15m) during strategy discovery, finding optimal timeframe-parameter combinations.

### Added
- **`base_timeframe` column** on runs and winners tables
- **`required_timeframes` array** for multi-timeframe strategies
- **Bayesian exploration** of timeframes per strategy-instrument pair
- **Dashboard visibility** - TF column in leaderboard, badges on explorer cards
- **Config control** - `RALPH_TIMEFRAME_EXPLORATION=true/false`

### Migration
```bash
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -f scripts/migrate_v3-8_timeframe.sql
```

---

## [3.7.0] - 2026-01-31 - Multi-Timeframe Support

### 🕐 Major Feature: On-the-fly Resampling
Single source of truth (1m bars) with runtime aggregation to higher timeframes.

### Added
- **DataLoader.get_multi_timeframe_data()** - Loads and resamples 1m→60m
- **BaseStrategy.required_timeframes** - Strategies declare needed timeframes
- **trend_mtf strategy** - EMA crossover with 15-minute trend confirmation
- **7 Timeframes** - 1m, 2m, 5m, 10m, 15m, 30m, 60m (all derived from 1m)

### Strategy Count
- **10 total strategies** (up from 9)

---

## [3.6.1] - 2026-01-28 - Category Leaderboard Fix

### 🐛 Bug Fixes
- Fixed category leaderboard showing zero scores
- Added phase-specific metrics to category view
- Fixed P1/P2/P3 tab filtering

---

## [3.6.0] - 2026-01-27 - Category Leaderboard

### 📊 Major Feature: Category Grouping
Strategies grouped by (type, instrument, timeframe) with aggregate statistics.

### Added
- **`category_leaderboard` view** - Grouped strategy categories
- **Category tabs** in dashboard - Combined, P1, P2, P3 views
- **Expand/collapse** - View all variants within a category
- **Confidence tiers** - Emerging, Validated, Confident, Converged

---

## [3.5.1] - 2026-01-25 - Winner Qualification

### 🎯 Stricter Winner Criteria
- Minimum `profit_factor >= 1.2`
- Minimum `trades_per_day >= 0.5`
- Ensures winners are tradeable, not just profitable

---

## [3.5.0] - 2026-01-25 - Full Spectrum

### 🌐 Major Expansion
- **9 strategies** (added keltner, bb_squeeze, stoch_pop, session_mom)
- **5 instrument families** (Indices, Metals, Energy, Currencies, Rates)
- **25 total instruments**
- **Family-aware Thompson Sampling** - Better exploration across families

---

## [3.4.3] - 2026-01-24 - Parallel Workers

### ⚡ Performance
- **5 parallel workers** by default
- **~30 backtests/second** (up from ~4)
- **Tiered evaluation** - Quick filter → Robust filter → Full Apex

### Added
- `RALPH_WORKERS` env var
- Coordinator mode for worker management
- Parameter schema validation

---

## [3.4.2] - 2026-01-24 - Learning Analytics

### 📈 Dashboard Improvements
- Score distribution histogram
- Learning progress charts
- Bandit weight visualizations

---

## [3.4.1] - 2026-01-24 - Refinement System

### 🔄 Winner Refinement
- Refinement queue for promising strategies
- Parameter sensitivity analysis
- Refined strategies marked with status

---

## [3.4.0] - 2026-01-24 - Continuous Scoring

### 🎯 Apex Scoring System
- **Phase scoring functions** - Phase 1/2/3 individual scores (0-100)
- **apex_potential_score** - Weighted combination (0-300)
- **PhaseWeights** dataclass for prioritization
- **DSR confidence integration**

---

## [3.3.0] - 2026-01-23 - Robustness Upgrade

### 🧠 Major Architecture Upgrade: Robustness First
Shifted engine philosophy from "Peak Optimization" (Curve Fitting) to "Robustness First" learning.

### 🛡️ The 4 Pillars of Robustness
1. **Global Deflated Sharpe Ratio (DSR)** - Global trial counter
2. **Plateau Selection** - Noise injection (+5%, -5% parameter tests)
3. **Volatility-Adjusted Slippage** - Slippage = Eta * Volatility
4. **Online Regime Detection** - WelfordScaler + MiniBatchKMeans

### 💾 Database Changes
- New Table: `global_stats`
- Purged previous data for V3.3 clean start

---

## [3.2.4] - 2026-01-23 - Real Data & Identity

### 🚀 Phase 4: Real Backtest Data
- **DataBento Integration** - Real 1-minute historical bars
- **Vectorized Backtester** - High-performance NumPy engine
- **Superhero Naming** - Deterministic names based on parameters

---

## [3.2.0] - 2026-01-23 - Stability & Export

### 🛡️ Infrastructure Upgrade
- Systemd services for production stability
- Trade CSV export
- Apex phase logic fixes

---

## [3.1.0] - 2026-01-22 - Apex Integration

### 🎯 Major Feature: Apex Trader Funding Integration
- **ApexPhaseSimulator** - Simulates Phase 1, 2, 3 rules
- **Numba JIT** optimized Monte Carlo simulation
- **11 new columns** in runs table
- **4 new database views**

---

## [3.0.0] - 2026-01-21 - Initial Release

### Added
- Self-learning strategy discovery engine
- Thompson Sampling for strategy selection
- Bayesian Optimization for parameter search
- Regime detection (4 regimes)
- Deflated Sharpe Ratio validation
- PostgreSQL database
- Hono REST API
- Next.js dashboard

---

**Current Version:** 5.0.0
**Status:** Live & Operational
**Date:** 2026-03-12
