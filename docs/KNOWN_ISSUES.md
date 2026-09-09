# Ralph Trades V5.0 - Known Issues

This document tracks known issues, their root causes, and fixes. Reference this before debugging to avoid re-discovering solved problems.

> **V5 Note (2026-03-12):** V5.0 reset all learning data. Legacy winners are archived (`status = 'archived'`). Stats and leaderboard queries filter to `run_timestamp >= '2026-03-12 17:26:00'`. Score fields changed: `optimization_score` is now the primary V5 composite (0-100), not the old pre-refinement discovery score. See AGENTS.md V5 section for full field mapping.

---

## Open Issues

### /api/stats* Slow Queries — Grows With Table Size (2026-04-16, 2026-04-20)

**Status:** MITIGATED — `/api/stats` and `/api/stats/enhanced` both deployed with 60s cache + single-pass query. Long-term: materialized view. Other endpoints (`/api/learning/score-distribution`, `/api/refinement/stats`) still show the same symptoms and will need the same fix.

**Symptom:** Dashboard Overview shows Total Runs = 396,139 (all-time instead of V5.1), "+0 today", all phase rates N/A, "No winners yet". API returns 000 (connection reset) after 10s. Logs show `PostgresError: canceling statement due to statement timeout`.

**Root Cause:** The `runs` table is 46GB and growing. `api/src/db.ts` sets `statement_timeout: 10000`. Endpoints were firing 6–11 independent sub-queries, each doing a full-index scan of the post-V5-reset runs. Under engine load (12 coordinator workers hammering the same DB), the cumulative time exceeded the 10s timeout. Worse, the `/api/stats/enhanced` catch block hard-coded `0 as runs_today` and empty `top_performers: []` — so the dashboard silently displayed fallback lies for days.

**Fix applied (2026-04-16, `/api/stats` at `api/src/index.ts:28`):**
- Combined 6 sub-queries into a single-pass aggregation using `FILTER` clauses
- Added 60-second in-memory cache (`_statsCache`) — dashboard polls every 30-60s so cache hit rate ~95%+
- Cold query ~4s (was 12s+), cached 0.2s

**Fix applied (2026-04-20, `/api/stats/enhanced` at `api/src/index.ts:1863`):**
- Folded 11 sub-queries (9 stats + 2 improvement) into 1 single-pass scan. `avg_all_time` and `avg_score` were computing the same thing; reused via `FILTER`. `PERCENTILE_CONT(0.5) WITHIN GROUP (...) FILTER (WHERE ...)` works in PG 10+.
- Added separate 60s cache (`_enhancedStatsCache`)
- Rewrote the error fallback to run the same honest single-pass query instead of hard-coding `runs_today: 0`
- Cold 6.4s, cached 0.13s

**Long-term fix needed:** As `runs` grows past 1M rows, even a single-pass query will slow down. Add a materialized view refreshed every 5 minutes:
```sql
CREATE MATERIALIZED VIEW runs_stats_cache AS
  SELECT COUNT(*) as total_runs, MAX(phase1_score) FILTER (...) ... 
  FROM runs WHERE run_timestamp >= '2026-03-15 13:46:00';
CREATE UNIQUE INDEX ON runs_stats_cache (total_runs);  -- allows CONCURRENT refresh
-- Refresh via cron: SELECT refresh_materialized_view_concurrently('runs_stats_cache');
```

**Anti-pattern to avoid in future endpoints:** error-path fallbacks that return fake values (`0 as runs_today`, empty arrays). If the complex query fails, run a simpler HONEST query — never silently substitute a lie the dashboard can't distinguish from real data.

---

### Tradovate Demo Has No API Market Data (V4.0.5)

**Status:** KNOWN LIMITATION — fix in progress (see [IBKR_DATA_INTEGRATION.md](IBKR_DATA_INTEGRATION.md))

**Symptom:** Live executor connects to Tradovate WebSocket MD but gets `"Symbol is inaccessible"` / `"UnknownSymbol"` for all instruments including ES, NQ, PL. REST `md/getchart` returns `"OperationNotSupported"`.

**Root Cause:** Tradovate's API market data requires a CME ILS sub-vendor license (~$290-500/month) that is NOT included with a standard demo or live brokerage account. This affects ALL symbols, not just exotic ones like PL.

**Fix:** Replace Tradovate WebSocket MD with IBKR API (`ib_async`). IBKR provides real-time CME futures data for ~$10/month with a live account. See [IBKR_DATA_INTEGRATION.md](IBKR_DATA_INTEGRATION.md) for the full implementation plan. Waiting on CME data subscription activation.

> **V4.1 Update (2026-03-31):** The `live-trading-check.sh` health check script now detects "Market data unavailable" rejection patterns in executor logs and sends Telegram alerts. Runs every 30 min during market hours. Does not fix the underlying Tradovate limitation but provides faster awareness of data issues.

---

### Executor Event Loop Freeze (V4.1.1 → V4.1.4)

**Status:** FIXED (2026-04-08) — Independent watchdog with auto-restart

**Symptom:** Executor process alive but no log output for hours. Heartbeat stops, no signals generated, no fills detected. Process continues using CPU (ib_async background tasks) but the main trading loop is frozen.

**Root Cause:** The asyncio event loop shared between ib_async (IBKR market data) and the main executor loop can deadlock, particularly around the IBKR daily restart (5 AM ET / 09:00 UTC) or maintenance window (11:45 PM - 12:15 AM ET). The V4.1.1 heartbeat fix was insufficient because **the heartbeat ran inside the main loop** — when the loop froze, the heartbeat froze too.

**2026-04-08 Incident:** Executor froze at 02:11 UTC. Process alive (PID visible, using CPU) but zero log output for 10+ hours. No trades missed because all strategies default to RTH (09:30-16:00 ET) and the freeze occurred outside trading hours.

**Fix (V4.1.4):** Heartbeat moved to independent `_watchdog_loop()` asyncio task. The watchdog:
1. Logs `executor_heartbeat: strategies=N loop_age=Xs` every 30s (regardless of main loop state)
2. Touches IBKR bar buffers to keep event loop responsive
3. If main loop hasn't iterated in 5 minutes: sends SIGKILL → systemd restarts in 30s

**Maximum downtime:** 5 min (detection) + 30s (restart) = ~5.5 min, vs unbounded previously.

**How to verify:** Check `loop_age` in heartbeat logs. Normal: 1-2s. >30s: main loop lagging. >300s: watchdog triggers auto-restart.

---

### Failure Pause Mechanism Not Working (V4.1)

**Status:** FIXED (2026-03-31)

**Symptom:** When CrossTrade webhook orders were rejected (e.g., "Market data unavailable"), the executor's failure pause counter never incremented. Strategies continued spamming rejected webhooks indefinitely instead of entering the 30-minute cooldown pause after 3 consecutive failures.

**Root Cause:** `_record_order()` at `executor.py:527` was called BEFORE the `_consecutive_failures` counter increment. If `_record_order()` threw a DB exception, the counter never incremented and the 30-min pause never activated.

**Impact:** Strategy 9 (Trend MTF YM) spammed 28 rejected webhooks. Strategy 7 (Grid Scalp NG) spammed 77 rejected webhooks. Each rejection hit CrossTrade's webhook endpoint unnecessarily.

**Fix:** Moved failure counter increment before `_record_order()` call and wrapped `_record_order()` in try/except so DB failures cannot prevent the pause mechanism from activating. Fixed in `executor.py`, deployed 2026-03-31.

**Key Learning:** Side-effect ordering matters. Safety mechanisms (failure counters, circuit breakers) must execute BEFORE any I/O that could fail. If the safety check depends on a DB write succeeding first, a DB error silently disables the safety mechanism.

---

### NinjaTrader Sim Data Subscription Drops (V4.1)

**Status:** MITIGATED (V4.1.2, 2026-04-06) — Market Analyzer + Telegram alerts + gradual recovery

**Symptom:** Orders rejected with `"Market data unavailable for '{INSTRUMENT}'"` for instruments that previously worked. Executor retries indefinitely (prior to failure pause fix above).

**Root Cause:** NinjaTrader sim accounts require an open chart or Market Analyzer per instrument to activate the data feed. When charts are closed or NinjaTrader restarts, data subscriptions drop silently with no notification to the API or executor.

**Affected Instruments (2026-03-31 incident):** NG MAY26, YM JUN26, MYM JUN26. All strategies except ES (which had an active chart) were affected. NG was most severely affected — 100+ rejections on 03-30, 8 rejections on 04-03.

**Fix (V4.1.2):**
1. **NinjaTrader Market Analyzer** added for NG MAY26 — maintains persistent data subscription without needing a full chart window
2. **Telegram rejection alert** at 10+ rejections per strategy per day — early warning of subscription drops
3. **Gradual recovery** after 30-min failure pause — 60s extra cooldown before resuming, prevents rapid-fire rejection cascades when data comes back intermittently
4. **Rejection logs now include instrument name** (previously only strategy_id)

**Detection:** The `live-trading-check.sh` health check script (V4.1) scans executor logs for "Market data unavailable" patterns. V4.1.2 adds in-executor Telegram alerts at 10+ daily rejections for faster awareness.

**Key Learning:** Sim environments have infrastructure dependencies that production may not. NinjaTrader's on-demand data loading is a sim-specific behavior — live accounts with active data subscriptions do not have this issue. Market Analyzer is more reliable than individual charts for maintaining subscriptions.

---

### `possibly_external` Misclassifies Ralph Bracket Exits When Bracket IDs Not Saved (V4.1.23)

**Status:** Fixed in V4.1.31 (issue #166) — `_try_save_bracket_order_ids` now retries up to 3 attempts with 500ms delay; final failure logs at WARNING for traceability.

**Symptom:** A Ralph SL or TP fill arrives via the NT webhook on a sim_account, passes the grace window without matching any `live_orders` or `live_positions`, and is logged as `possibly_external_fill` (INFO) instead of `orphan_fill` (WARNING). The fill is excluded from the orphan alert threshold, so the fill-miss goes undetected.

**Root Cause:** The `possibly_external` heuristic in `reconciler.py` checks whether the fill's `nt_executions.order_id` matches any `live_positions.stop_order_id` or `take_profit_order_id` on the account. If it doesn't match, the fill is assumed to be from an external NT strategy. But `_try_save_bracket_order_ids` in the executor is best-effort and fails silently when:
- The CrossTrade REST `/orders` query fails or returns no matching Working orders
- The bracket was placed without the executor being able to query CT orders (e.g., fast-entry/fast-SL in under 1s)

When `stop_order_id`/`take_profit_order_id` stay NULL, Ralph's own SL/TP fills carry a valid NT order_id that matches nothing in `live_positions` → `is_possibly_external_fill` returns True → silently suppressed.

**Conservative fallback prevents the worst case:** Fills with NULL `order_id` in `nt_executions` still follow the legacy orphan path. The false-positive risk only applies to fills where (a) `nt_executions.order_id` is populated AND (b) the corresponding `live_positions` bracket IDs weren't saved. In practice this is rare — the CT `/orders` query succeeds most of the time.

**Mitigation:** Check `bracket_ids_not_found` debug logs after any session with orphan alerts. If a strategy shows `bracket_ids_not_found` AND the same session has `possibly_external_fill` on a matching account/instrument, the "external" fill is likely a Ralph SL. Manual reconcile: `UPDATE nt_executions SET matched_position_id = <id> WHERE id = <exec_id>`.

**Long-term fix:** Make `_try_save_bracket_order_ids` retry-aware — 3 attempts with 500ms delay. Or promote the debug log to WARNING so bracket ID save failures are always visible on Telegram, making any downstream `possibly_external` classification traceable.

---

## Fixed Issues

### Bar Export Tight Loop on Pre-Session Restart (V4.1.18 — issue #96)

**Status:** FIXED (2026-04-29, commit 803a77b)

**Symptom:** Executor restarted at ~8:51 ET. From 13:02–13:08 UTC logs showed `daily_bar_export_gap_detected` + `ibkr_fetch_gap_bars_empty` + `daily_bar_export_short` repeating every ~100ms for NQ and MES simultaneously. Watchdog killed PID 1171023 after ~6 minutes.

**Root Cause:** `_export_daily_bars_per_instrument` used `not s.session.is_active()` as the export gate. Pre-session, strategies are not active → gate passed. The function compared today's overnight bars (last_bar 08:01 UTC) against today's future session end (20:00 UTC) → detected a 719-minute "gap" → called `fetch_gap_bars` → IBKR returned empty → wrote parquet with stale bars. If bars were None/empty for any instrument, `_bars_exported_today` was never set → instrument retried every tick → tight loop. Secondary effect: the pre-session run burned the `_bars_exported_today` slot, causing the real post-session export to be skipped.

**Fix (`engine/src/live/executor.py`):**
- **Pre-session guard**: Before attempting export, compute `session_end_utc` and skip if `datetime.utcnow() < session_end_utc`. Export only runs after the session has actually ended.
- **No-bars tight loop fix**: In the `bars is None or bars.empty` branch, set `_bars_exported_today[instrument_id] = today_iso` before `continue`. Logs `daily_bar_export_no_bars` warning.

---

### Silent NT Order Rejections — No Telegram, No Periodic Reconcile (V4.1.18 — issue #102)

**Status:** FIXED (2026-04-29, commit 803a77b)

**Symptom:** When NinjaTrader rejects an order downstream (after CrossTrade returns `{"success": true}`), Ralph had no visibility. Entry-order rejection alert only fired at 10+ rejections/day. No periodic position reconciliation during session hours — reconcile only ran at startup and after hot-reload.

**Root Cause:** Three gaps: (1) rejection Telegram threshold was 10+/day instead of immediate, (2) `_reconcile_positions` only ran at startup — not periodically during session, (3) no Telegram alert on position mismatch during reconcile.

**Fix (`engine/src/live/executor.py`):**
- **Immediate rejection alert**: `daily_count == 1` now triggers Telegram (was `== 10`). First rejection fires immediately.
- **Periodic reconcile**: Main loop calls `_reconcile_positions()` every 300 s while `any(s.session.is_active())` — covers silent exit/flatten rejections and account-level locks. `_last_reconcile_check` initialized to `monotonic()` after startup reconcile so 5 min elapses before first periodic call.
- **`_notify_reconcile_mismatch()`**: New Telegram alert when DB and NT positions disagree — includes strategy, account, instrument, db_pos, nt_pos. Deduped per strategy via `_last_mismatch_alert_sent` (300 s cooldown) to prevent flood. Dedup clears when positions resync.

---

### Compound Outage: ExecStartPre Self-Kill + CrossTrade CLOSE-WAIT + IBKR Exit Fallback (V4.1.14)

**Status:** FIXED (2026-04-17)

**Symptom:** Multiple seemingly-unrelated failures on the same Friday:
1. Alpha Monk strategy 56 (donchian CL) leaderboard showed $5,170 P&L on its first trade; actual NT copytrader fill was ~$500
2. Live executor stopped firing new orders at 14:49 ET (~71 min before close); no Telegram alerts after that point
3. 14 "ORPHANED POSITION" Telegram alerts fired at session close; manual NT flatten required
4. Weekend refresh at 22:00 UTC failed with exit 143 (SIGTERM) → tried to restart ralph-engine → engine entered 83+ restart crash loop

**Root Causes (five independent bugs):**

1. **`pkill -f "src.coordinator"` in ExecStartPre bash wrapper** — the bash process's own `/proc/PID/cmdline` contained the literal string `src.coordinator`, so `pkill -f` matched and SIGTERM'd its own parent. Every start retry killed itself.
2. **CrossTrade HTTPS socket in CLOSE-WAIT for hours** — httpx pool kept dead keepalive connection after silent Cloudflare-side close. All subsequent order/flatten API calls hung or failed.
3. **`StandardOutput=append:/path` in `ralph-live.service` left stdout FD orphaned** — an external file replacement at ~12:07 UTC Apr 17 meant Python kept writing to a deleted inode for 16+ hours. Zero log visibility when the CrossTrade issue manifested.
4. **`_compute_bracket_exit_price` trusted IBKR fallback even when IBKR was clearly wrong** — IBKR 1m close returned 80.2 for CL when market was 83.27 (stale/bad bar). 50-tick sanity check rejected the correct computed TP (82.535) because |82.535 - 80.2| > 0.5, so the bogus IBKR value was stored → phantom $5,170 P&L.
5. **Weekend refresh `TimeoutStartSec=21600` (6h) fired mid-refresh** at exactly 04:00 UTC, SIGTERM'd the script.

**Fixes:**
- `scripts/cleanup-stray-coordinators.sh` — new script, invoked by path; pattern never appears in shell argv. `ralph-engine.service` ExecStartPre updated to call it.
- `engine/src/crosstrade/client.py` — `httpx.Limits(keepalive_expiry=30)` + `_recycle_client()` on any `ConnectError/ReadTimeout/RemoteProtocolError/ReadError/WriteError`. Dead sockets flushed from pool on first failure.
- `/etc/systemd/system/ralph-live.service` — `StandardOutput=journal` + `StandardError=journal`. Logs via `journalctl -u ralph-live`.
- `engine/src/live/executor.py:_compute_bracket_exit_price` — additional sanity check: if `|ibkr_close - entry| > max(tp_ticks, sl_ticks) × 10 ticks`, reject IBKR fallback and use computed bracket exit.
- `~/.config/systemd/user/ralph-weekend-refresh.service` — `TimeoutStartSec=43200` (12h). Internal bash `timeout` values raised: backfill 14400 → 21600 (6h), bulk refresh 18000 → 36000 (10h).
- Position 681 `realized_pnl` manually corrected from 5170.0 → 500.0; strategy 56 `total_pnl` adjusted accordingly.

---

### Global Position Limit Blocking All Signals (V4.1.5)

**Status:** FIXED (2026-04-08)

**Symptom:** Executor process healthy (heartbeat every 30s, main loop cycling normally), but zero signals generated for 5+ hours. No errors in logs. IBKR connected, bars loaded, all 32 flat strategies evaluated but none produced trades.

**Root Cause:** `RALPH_LIVE_MAX_GLOBAL_POSITIONS=10` in `.env`. The risk manager's global position limit counts total contracts across ALL strategies (not just strategy count). With 7 strategies holding positions of qty=1-2, total was 11 contracts — exceeding the limit of 10. This blocked ALL 39 strategies from trading, not just the ones with positions. The risk check returned `"global_position_limit"` silently with no log message.

**Why it took so long to diagnose:** The executor had zero observability into why signals weren't generated. Every gate (session, risk, pause, cooldown) silently continued to the next strategy with no logging. The only log output was for successful signals and explicit errors. With 0 signals and 0 errors, the pipeline appeared healthy.

**Fix:**
1. Increased `RALPH_LIVE_MAX_GLOBAL_POSITIONS` to 200 in VPS `.env` — allows scaling to 100+ strategies without hitting this limit again.
2. Added `signal_pipeline` debug log every 5 minutes showing gate breakdown: `total=39 session_blocked=0 risk_blocked=7 checked=32 no_signal=30 signal_found=2`. This makes ANY future blocking gate immediately visible.

**Prevention:** The `signal_pipeline` log now runs permanently. If all strategies show `risk_blocked=N` or `session_blocked=N`, the cause is immediately identifiable without code changes or restarts.

---

### Session Flatten Race Condition — Positions Orphaned (V4.1.6)

**Status:** FIXED (2026-04-08)

**Symptom:** Strategies with higher IDs (45, 46, 48) retained open positions overnight despite session flatten running at 15:59 ET. Dashboard showed 3 Long positions on SimRalph-18/19 that should have been closed at session end.

**Root Cause:** The session flatten window is exactly 1 minute (15:59-16:00 ET). Each flatten takes ~3 seconds (webhook + 3s wait + verification). The flatten loop iterates strategies sequentially, re-evaluating `is_active()` and `should_flatten()` against wall clock for each one. With 14 strategies needing flattening (47 seconds total), later strategies were reached after 16:00 ET — both checks returned False due to strict `< end_time` comparison, silently skipping them.

**Fix:**
1. **Snapshot before loop** — `_strategies_to_flatten` set built once using current time, before iterating. The flatten decision is decoupled from wall clock during execution. Logs `session_flatten_snapshot: strategies=[...]`.
2. **Post-session sweep** — After the main strategy loop, any strategy with `!is_active() && current_position != 0` gets flattened with full verification (3 retries, Telegram alert on failure). Logs `post_session_sweep_flattening`. This catches positions entered during the flatten loop or any other edge case.

**Prevention:** Fully automatic. Both layers are always-on with no configuration needed.

---

### IBKR keepUpToDate Bar Subscription Silently Dies (V4.1.5)

**Status:** FIXED (2026-04-08) — Auto-detection + resubscribe

**Symptom:** Executor loads fresh bars on startup, generates signals initially, then stops generating any new signals. IBKR Gateway is healthy (fresh bars available via new connections), but the executor's in-memory bar buffer stops updating. The `keepUpToDate=True` subscription silently stops delivering callbacks.

**Root Cause:** The ib_async `keepUpToDate` subscription on `reqHistoricalDataAsync` can silently die without disconnecting the main IB connection. The `_on_bar_update` callback stops being called, but `isConnected()` still returns True. The executor has no mechanism to detect stale bars — it just keeps running strategies on the same static data, which produces no new entry signals.

**Fix:**
1. `IBKRFeed` tracks `_last_bar_update` per instrument (monotonic timestamp) — updated on every `_on_bar_update` callback and initial bar load.
2. Watchdog checks `get_stale_instruments(max_age_seconds=300)` every 30s — instruments with no bar update in 5 minutes are flagged.
3. Stale instruments automatically resubscribed via `resubscribe_instrument()` — cancels old subscription, creates fresh `reqHistoricalDataAsync` with new `keepUpToDate`.
4. Logs `ibkr_stale_bars_detected: instruments=X — resubscribing` when triggered.

**Prevention:** Fully automatic — no operator intervention needed. The staleness threshold of 5 minutes is conservative (bars should update every ~5 seconds during market hours).

---

### Exit Price Inaccuracy + NG Strategy Misconfiguration (V4.1.2)

**Status:** FIXED (2026-04-06)

**Symptom:** Trade P&L values didn't match expected TP/SL levels. MES trades showed +$1,546 profit where TP should have capped at +$100. YM trades off by 5-15 ticks. NG positions sat for 6+ hours with trivial P&L despite having bracket TP/SL.

**Root Cause (Exit Prices):** CrossTrade `/executions` endpoint returns 404 — no actual fill prices available. When bracket TP/SL fired on NinjaTrader, executor detected "position gone" and recorded IBKR bar close at time of detection (10s polling), not the actual fill price. For fast-moving instruments this caused 2-15 tick errors per trade.

**Root Cause (NG):** Strategy 7 (Ultra Giant, grid_scalp on NG) had TP=211 ticks ($2,110) and SL=55 ticks ($550) — 20x outside the grid_scalp parameter schema bounds (max TP=10, SL=12). Brackets effectively never fired. Positions were session-close-flattened at random prices. Zero in-bound grid_scalp NG winners existed in DB.

**Fix:**
1. **Computed exit prices** — When position disappears, compute exit from `entry ± (tp/sl_ticks × tick_size)`. Use IBKR bar direction to determine TP vs SL hit. Sanity check: if >20 ticks from IBKR close, fall back to IBKR (indicates session flatten). Logs both prices for auditing.
2. **Fill check interval 10s → 5s** — Reduces time gap between actual fill and detection.
3. **Session flatten verification** — After flatten command, verify position actually closed on CrossTrade (3 retries, Telegram alert on failure). Previously fire-and-forget, which caused an orphaned NG position.
4. **NG strategy swap** — Strategy 7 disabled. Strategy 10 (trend_mtf NG, TP=51/SL=12, 5m base, score=85.14, 92% pass rate) enabled on SimRalph-2.

**Key Learning:** When actual fill prices aren't available from the broker API, bracket levels can be computed from known TP/SL parameters. The exit price is deterministic — NinjaTrader fills at exact tick levels. Only ambiguity is TP vs SL, which IBKR bar direction resolves. Also: winners with parameters far outside schema bounds should be flagged during promotion to live — they may not behave as the strategy type intends.

---

### Optimizer State Pickle Bloat — 6 GB Table, Workers Shed (V5.1.4)

**Status:** FIXED (2026-04-07)

**Symptom:** Engine memory at 15.3 GB with only 6 workers (memory-aware scaling shed from 12). `optimizer_save_failed` errors for pickles exceeding PostgreSQL's 1 GB allocation limit. `optimizer_state` table grew to 5,982 MB (972 rows, largest pickle 252 MB at 363 observations).

**Root Cause:** scikit-optimize's Gaussian Process stores all tested points (`Xi`) and scores (`yi`). The GP kernel matrix is O(n²) — at 363 observations the kernel alone is 132K entries. With `MAX_OBSERVATIONS=500`, mature optimizers would reach 700 MB+ per pickle. No pruning mechanism existed.

**Fix:**
1. **Observation window pruning** — `_prune_optimizer()` in `BayesianParamOptimizer.save_state()` keeps best 20% by score + most recent 80% up to `PRUNE_THRESHOLD=100` total points. Rebuilds a fresh `skopt.Optimizer` with pruned data on every checkpoint.
2. **MAX_OBSERVATIONS reduced 500→200** — GP doesn't benefit meaningfully beyond 150 for 5-12 dimension parameter spaces. Exhaustion kicks in sooner, forcing exploration of other combos.
3. **One-time migration** (`scripts/prune_optimizer_states.py`) — Pruned all 73 bloated rows in production. `VACUUM FULL` reclaimed disk space.

**Result:** Table 5,982 MB → 496 MB (92% reduction). Average pickle 6 MB → 771 KB. Engine RSS 15.3 GB → 6.8 GB. Workers auto-scaled back to full capacity.

**Key Learning:** When persisting ML model state, always bound the serialized size. GP models grow quadratically — even a "reasonable" cap of 500 observations produces 250K-entry kernel matrices. The pruning approach (keep best + recent, rebuild fresh) is safe because GP suggestions are dominated by nearby points in the search space.

---

### OOM Kill Death Loop — No Closed-Loop Resource Management (V5.1.3)

**Status:** FIXED (2026-04-05)

**Symptom:** Engine enters OOM kill death loop — 159 OOM kills in 3 hours, restarting every ~60 seconds. PA mode produces 0 runs/hour (killed before completion). Eval mode trickles through because eval runs complete in <60s. Exploration diversity collapsed to 87% vwap_bands/NG.v.0.

**Root Cause:** No closed-loop resource management. 16 workers × ~2 GB each exceeded 20 GB MemoryMax cgroup limit. Contributing: V5.1.3 migration unfroze all previously-exhausted optimizers at once, causing all workers to actively compute simultaneously instead of quickly skipping exhausted pairs.

**Fix (3 automated maintenance systems in coordinator):**
1. **Memory-aware worker scaling**: Reads cgroup `memory.current` every 60s (NOT VmRSS sums — those double-count COW shared pages). Sheds workers above 80% of budget, adds below 60% sustained.
2. **Optimizer state cleanup**: Deletes `observation_count=0` rows on startup (all) and every 10 min (>1 hour old).
3. **Batched unfreezing**: Limits exhaustion→cooldown migration to 50 per process restart via class-level counter.

Also: MemoryMax 20G→28G, workers 16→12 (5 eval + 7 PA), spawn delay 0.5s→3s.

**Key Learning:** The engine had no feedback loop — it consumed resources without measuring or reacting. Every manual cleanup Jonathan performed was acting as the missing feedback loop. The fix models this as a closed-loop control system with high/low watermarks, not a one-time patch. When monitoring memory in forked worker pools, use cgroup `memory.current` (what the OOM killer uses), never per-process VmRSS sums.

---

### Post-Restart Optimizer Deadlock (V5.1.2)

**Status:** FIXED (2026-04-02)

**Symptom:** After engine restart, all discovery workers (eval and PA) produce near-zero runs despite 17 processes at 80%+ CPU. Logs show continuous `bayesian_loaded` messages but no `run_completed`. Workers cycle rapidly but never run backtests.

**Root Cause:** Optimizer states are saved to DB periodically (on shutdown or save interval), but runs continue between saves. After restart, the loaded optimizer re-suggests points that were already tested after the last save. The duplicate check catches them, but the optimizer isn't told — so it suggests the same point forever, creating an infinite loop.

**Contributing factors:**
1. 7 instruments (ZS, ZL, ZW, ZC, ZM, MET, 6S) were `active=true` in DB despite no data. Workers wasted cycles on `data_not_found` instead of productive work. Fixed: set `active=false`.
2. Health check `Active workers` metric used `COUNT(DISTINCT worker_id)` but all workers write `worker_id=0`, causing a false "WORKER IMBALANCE" alert. Fixed: use process count instead.

**Fix:** When `check_duplicate()` finds a duplicate, it now returns the existing run's `optimization_score` instead of just `True`. The caller feeds this score back to the optimizer via `record()`, advancing it past the stale point to suggest new params. Key: query only `Run.optimization_score` column (not the full ORM object) to avoid SQLAlchemy `DetachedInstanceError` outside the session context.

**Key Learning:** Optimizer state persistence creates a hidden coupling between save frequency and restart recovery time. Any system with "suggest → check → record" loops must handle the case where the suggestion source is stale. The general pattern: on duplicate detection, reconcile the existing result back into the suggestion source.

---

### Live Executor TP/SL, MTF, and Position Stacking (V4.0.6)

**Status:** FIXED (2026-03-24)

**Symptom:** Golden Eagle strategy (trend_mtf, ES) lost $12,562 in one day of live trading despite a backtested Sharpe of 9.12. TP/SL exits were at 4x the expected price distance. Strategy fired 2x more signals than backtested. Positions stacked to 10 contracts.

**Root Causes (3 bugs):**

1. **TP/SL units mismatch** — `TradovateTrader.place_bracket()` passed raw tick counts to Tradovate's bracket API, but `profitTarget`/`stopLoss` expect POINTS. For ES/MES (tick_size=0.25), tp_ticks=16 was interpreted as 16 points (should be 16×0.25=4.0 points). Same for SL: 39 points instead of 9.75.

2. **Missing 15m HTF filter** — `generate_signal()` passed a single 1m DataFrame to strategies, but `trend_mtf` expects `{"1m": df, "15m": df_15m}` dict. Without the dict, `trend_mtf.py` falls into its fallback path where `df_15m = pd.DataFrame()` (empty), completely disabling the 15m trend confirmation filter.

3. **No flat-position gate** — The backtester only enters when `position == 0`. The executor had no equivalent check, so every new signal placed an additional bracket order regardless of existing position. Combined with degenerate EMA params (fast=18, slow=16), this stacked positions rapidly.

**Fix:**
- `trading.py`: Renamed params to `take_profit_points`/`stop_loss_points` (float), documented that Tradovate expects points
- `executor.py`: Added `tick_size` to LiveStrategy, converts `tp_ticks * tick_size` before calling Tradovate
- `executor.py`: Checks `module.required_timeframes`, resamples 1m bars to higher timeframes when needed
- `executor.py`: Added `if strategy.current_position != 0: return None` gate

**Key Learning:** "Faithful execution" requires verifying that EVERY step of the live pipeline matches the backtester: signal generation (same data format), entry gating (same position rules), and order placement (same price distances). Any mismatch silently creates a different strategy than what was tested.

---

### Stale live_enabled Flag on Strategy Disable (V4.0.4)

**Status:** FIXED (2026-02-16)

**Symptom:** After disabling a live strategy, the explorer page still showed "Add to Live" as if the strategy wasn't live-eligible, or the live strategies page showed wrong button state.

**Root Cause:** The disable endpoint (`POST /api/live/strategies/:id/disable`) only set `live_strategies.is_enabled = FALSE` but didn't clear `winners.live_enabled`. The explorer page reads `winners.live_enabled` to determine button state.

**Fix:** Added `UPDATE winners SET live_enabled = FALSE WHERE id = ${ls[0].winner_id}` to the disable endpoint in `api/src/index.ts`.

---

### Score Discrepancy Between Live Page and Explorer (V4.0.4)

**Status:** FIXED (2026-02-16)

**Symptom:** Live strategies page showed score 70.6 for a strategy that showed 219.5 on the explorer page.

**Root Cause:** The live strategies page displayed `r.optimization_score` (the pre-refinement discovery-time score from the `runs` table) instead of `w.apex_potential_score` (the correct refined score from the `winners` table). For refined winners, these values differ significantly.

**Fix:** Updated `dashboard/src/app/live/strategies/page.tsx` to use `(w.apex_potential_score ?? w.optimization_score)?.toFixed(1)`, preferring the winner's Apex score.

**Key Learning:** Always prefer `w.apex_potential_score` over `r.optimization_score` for display. The optimization_score is a snapshot from discovery time; apex_potential_score is the authoritative score after refinement.

---

### Available Winners Excluded Validated Strategies (V4.0.4)

**Status:** FIXED (2026-02-16)

**Symptom:** Only ~1,767 winners appeared on the live strategies page. 425 validated (refined) winners were missing, including high-scoring strategies like PL Neon Tiger (219.5).

**Root Cause:** The `GET /api/live/winners-available` endpoint filtered `WHERE w.status = 'discovered'`, excluding winners that had been refined to `status = 'validated'`. Both statuses represent viable, tradeable strategies.

**Fix:** Changed filter to `WHERE w.status IN ('discovered', 'validated')` in `api/src/index.ts`.

**Key Learning:** Winner `status` values: `discovered` (initial), `validated` (refined/tested) — both are viable for live trading. Only `disqualified` and `invalid_contract_size` should be excluded.

---

### Orphaned In-Progress Refinement Records (V4.0.3)

**Status:** FIXED (2026-02-15)

**Symptom:** Robustness Validation dashboard showed 194 "In Progress" but only 14 refinement workers active. Progress bar stuck at 0.0%.

**Root Cause:** When refinement workers are killed externally (engine restart via SIGKILL, OOM, process crash), the `except` block in `run_refinement_loop()` never executes, leaving the winner's `refinement_status` stuck as `in_progress` forever. The `robustness_queued_at` timestamp was also never set, making staleness undetectable. Over multiple restarts (~13 days), 194 records accumulated.

Cleanup logic existed in the API layer (`/api/refinement/start` and `/api/refinement/stop` endpoints, added in V3.11.1) but only triggered on manual mode toggle — not automatically.

**Fix:** Added two cleanup mechanisms to `coordinator.py`:
1. **Startup cleanup**: Resets ALL `in_progress` → `pending` when coordinator starts (all are guaranteed orphans)
2. **Periodic watchdog** (every 30 min): Resets records stuck `in_progress` for >4 hours (catches mid-run worker crashes)

**Key Learning:** Any state machine with external process ownership needs a timeout/cleanup mechanism. The atomic `FOR UPDATE SKIP LOCKED` claim pattern (V3.14.6) prevents race conditions but doesn't handle process death. Pair it with a staleness watchdog.

**Verification:**
```sql
-- In-progress count should match active refinement workers (not accumulate)
SELECT refinement_status, COUNT(*) FROM winners GROUP BY refinement_status;
```

---

### New Instruments Starved of Runs (V4.0.2)

**Status:** FIXED (2026-02-15)

**Symptom:** 7 new V4.0 instruments (ZC, ZS, ZW, ZM, ZL, MET, 6S) had only ~42-44 total runs while established instruments had 3,000-8,000+.

**Root Cause:** `select_instrument()` used `random.choice()` across all 38 active instruments (~2.6% each). No mechanism existed to prioritize underexplored instruments, unlike `_select_strategy_with_exploration_floor` which already handled strategy-level exploration.

**Fix:** Added per-instrument exploration floor in `select_instrument()`:
- `_instrument_trial_cache` tracks total runs per instrument (derived from existing pair cache, no new DB queries)
- Instruments below `RALPH_MIN_TRIALS_PER_INSTRUMENT` (default 375) are randomly selected from the underexplored pool
- Once all instruments reach 375 runs, selection reverts to uniform random

**Key Learning:** When adding new instruments to the system, the exploration floor automatically handles catchup. The bandit's `select_instrument()` can't use Thompson Sampling directly because it requires `strategy_type_id` and `regime_id` which aren't available until after instrument selection.

---

### Duplicate Instruments in Thompson Sampler (V4.0.1)

**Status:** FIXED (2026-02-15)

**Symptom:** Thompson Sampler heatmap showed duplicate columns for YM, SIL, MNG, MYM, HG, RTY, 6C, M2K, 6A, 6J, M6E — each appearing twice.

**Root Cause:** V4.0 migration (`migrate_v4-0_all.sql`) inserted instruments with short IDs (`YM`, `SIL`) while V3.x instruments used `.v.0` suffixed IDs (`YM.v.0`, `SIL.v.0`). The `ON CONFLICT (id)` clause didn't trigger because `'YM' != 'YM.v.0'`, creating 11 duplicate pairs. Both IDs accumulated bandit_weights separately, and the dashboard's `inst.replace('.v.0', '')` made both render as the same symbol.

**Fix:** Migration script `scripts/migrate_fix_duplicate_instruments.sql`:
- Copied `tradovate_symbol` from short IDs to `.v.0` counterparts
- Migrated 3,578 runs and 36 winners from short IDs to `.v.0` IDs
- Merged 165 bandit_weights entries (combined alpha/beta/trials/wins)
- Deleted 165 optimizer_state entries and 11 short ID instruments

**Key Learning:** When writing INSERT/UPSERT migrations, always check existing ID formats in the DB first. The `ON CONFLICT` clause only works on exact matches.

---

### Data Refresh Service Path Mismatch (V4.0.1)

**Status:** FIXED (2026-02-15)

**Symptom:** `ralph-data-refresh.timer` and `ralph-winner-reeval.timer` fired nightly but immediately failed with exit code 203/EXEC.

**Root Cause:** Service files in `scripts/` referenced `/home/ralph/` but the VPS home directory is `/home/administrator/`. The Python venv path didn't exist at `/home/ralph/live/ralph-trades-v3/engine/.venv/bin/python`.

**Fix:** Updated both service files to use `/home/administrator/` paths. Deployed to `~/.config/systemd/user/` and reloaded systemd.

**Verification:**
```bash
# Check timer status
systemctl --user list-timers

# Manual trigger
systemctl --user start ralph-data-refresh.service
journalctl --user -u ralph-data-refresh.service --since '5 min ago' --no-pager | tail -10
```

---

### structlog-Style Logging Crashes in V4.0 Modules (V4.0.1)

**Status:** FIXED (2026-02-15)

**Symptom:** Data refresh and all Tradovate API calls failed with `TypeError: Logger._log() got an unexpected keyword argument`.

**Root Cause:** 37 logging calls across 7 files used structlog-style keyword arguments (`log.info("msg", key=val)`) but imported stdlib `logging` which doesn't support this syntax. Affected files: `tradovate/data.py`, `tradovate/auth.py`, `tradovate/client.py`, `tradovate/websocket.py`, `tradovate/trading.py`, `live/executor.py`, `live/risk.py`, and `jobs/data_refresh.py`, `jobs/winner_reeval.py`.

**Fix:** Converted all 37 calls to stdlib format: `log.info("msg: key=%s", val)`.

**Key Learning:** When writing new Python modules, check what logging library is imported. structlog uses `log.info("event", key=val)`, stdlib uses `log.info("msg %s", val)`. These are NOT interchangeable.

---

### .v.0 Suffix Breaking Tradovate Contract Symbols (V4.0.1)

**Status:** FIXED (2026-02-15)

**Symptom:** Data refresh fetched 0 bars for `.v.0` instruments because Tradovate API received invalid symbols like `RTY.v.0H6` instead of `RTYH6`.

**Root Cause:** `get_front_month_symbol()` in `tradovate/contracts.py` naively appended month code to the base symbol including the `.v.0` suffix.

**Fix:** Added `.replace('.v.0', '')` strip at the top of `get_front_month_symbol()`.

---

### rsync Overwrites VPS .env Credentials (V4.0)

**Status:** FIXED (2026-02-14)

**Symptom:** After rsync deploy, Tradovate credentials on VPS reverted to stale local values.

**Root Cause:** `.env` was not excluded from rsync. Local `.env` had old API key (CID 9934) while VPS had updated key (CID 9935).

**Fix:** Always exclude `.env` from rsync: `--exclude '.env'`. Updated deployment checklist in RUNBOOK.md.

---

### Tradovate Account ID Type Mismatch (V4.0)

**Status:** FIXED (2026-02-14)

**Symptom:** Adding SIM account via dashboard returned 400 error.

**Root Cause:** `sim_accounts.tradovate_account_id` was `INTEGER` but Tradovate demo accounts use string IDs like "DEMO6688205". `parseInt("DEMO6688205")` → `NaN`.

**Fix:** Changed column to `VARCHAR(30)`, removed `parseInt()` from dashboard, updated TypeScript types.

---

### Available Winners Limited to 50 (V4.0)

**Status:** FIXED (2026-02-14)

**Symptom:** Strategy Management page showed only ~50 winners instead of 2,192+.

**Root Cause:** Dev placeholder `winners.slice(0, 50)` in `dashboard/src/app/live/strategies/page.tsx` line 244.

**Fix:** Removed hardcoded limit, added search filter and pagination (25 per page).

---

### Dashboard Not Rebuilt After Deploy (V4.0)

**Status:** FIXED (2026-02-14)

**Symptom:** After code sync, dashboard still showed V3.14 nav, no "Live" link visible.

**Root Cause:** Deployment only restarted the engine. Dashboard requires `bun run build` + service restart. API also needed restart for new endpoints.

**Fix:** Updated deployment checklist to include all three services.

---

### Zombie Processes Causing 10x Throughput Drop (V3.15.3 / re-occurred 2026-04-16)

**Status:** FIXED with structural prevention (2026-04-16)

**Symptom:**
- Dashboard loads slowly (8+ second API timeouts, ECONNRESET errors in Next.js logs)
- Load average 20+ on a 16-core machine
- Multiple coordinator processes with **different start dates** (not the same session)
- No errors in logs, engine appears to be running

**Root Cause:**
Coordinator processes started outside systemd's cgroup tracking (via `nohup`, `restart_all.sh`, or `&&`-chained restarts where stop timed out) are invisible to subsequent `systemctl stop` — they survive and stack on every restart.

**Disambiguation — coordinator vs workers:**
`ps aux | grep src.coordinator | wc -l` always shows N+1 (1 coordinator + N workers with same cmdline via fork). Check PPIDs to distinguish:
```bash
# PPID=systemd = coordinator; PPID=coordinator_PID = worker. All same PPID = healthy.
ssh ralph-discovery "ps -o pid,ppid,cmd \$(pgrep -f src.coordinator | tr '\n' ' ') 2>/dev/null"
```

**Diagnosis:**
```bash
# Multiple different start dates = zombie coordinators (each has its own workers)
ssh ralph-discovery "ps aux | grep 'src.coordinator' | grep -v grep | awk '{print \$9, \$2}'"

# API timing — live/strategies > 2s indicates DB contention from zombie workers
ssh ralph-live "time curl -s -o /dev/null -w '%{http_code} %{time_total}s' http://localhost:4000/api/live/strategies"
```

**Fix:**
```bash
# Kill all stray coordinators (NEVER use && on engine stop — it can timeout silently)
ssh ralph-discovery 'pkill -u root -f "src.coordinator"'
# Wait, then restart cleanly (ExecStartPre in service file handles any remaining strays)
ssh ralph-discovery 'systemctl --user start ralph-engine'
# Verify: 1 coordinator + 12 workers, all with same PPID
ssh ralph-discovery "ps -o pid,ppid \$(pgrep -f src.coordinator | tr '\n' ' ') 2>/dev/null"
```

**Prevention (structural — in place since 2026-04-16):**
- `ExecStartPre` in `ralph-engine.service` pkills any escaped coordinators before starting
- `KillMode=control-group` + `TimeoutStopSec=300` (raised from 120, #1809 — see GOTCHAS #5) ensures systemd kills all cgroup members on stop
- `ibkr_backfill.py restart_engine()` uses pgrep wait loop instead of `sleep(3)`
- `restart_all.sh` now pkills coordinators before starting
- `systemctl --user restart ralph-engine` is safe — ExecStartPre covers any escaped processes

---

### Stale DB Parameter Schema - 9/15 Strategies Silently Broken (V3.15.3)

**Status:** FIXED in V3.15.3 (2026-02-09)

**Symptom:**
- `keltner`, `bb_squeeze`, `stoch_pop`, `session_mom` produce **zero** completed runs
- `va`, `mr`, `orb`, `donchian` run but never explore ATR/RSI parameters added in V3.15
- `trend_mtf` missing from DB entirely (never inserted)
- No errors logged anywhere -- completely silent failure

**Root Cause:**
The `strategy_types.parameter_schema` in PostgreSQL was stale for 9 of 15 strategies. The Bayesian optimizer builds its search space from the **DB schema**, not from the Python `parameter_schema`. When Python code changed (V3.15 added ATR filters, rewrote VA, etc.), nobody updated the DB.

For keltner, the DB had `{atr_mult, atr_period}` (2 params) while Python had 7 params. The optimizer suggested 2-param combos, which rapidly exhausted the duplicate checker's hash space (only ~900 unique combos vs 4,635 historical runs). Every suggestion matched an existing hash, so `continue` silently skipped all runs.

**Impact by severity:**

| Strategy | DB Params | Python Params | Impact |
|----------|-----------|---------------|--------|
| keltner | 2 (wrong names) | 7 | BROKEN - 0 runs |
| bb_squeeze | 2 (wrong names) | 7 | BROKEN - 0 runs |
| stoch_pop | 2 (wrong names) | 7 | BROKEN - 0 runs |
| session_mom | 2 (wrong names) | 6 | BROKEN - 0 runs |
| va | 4 (SMA params) | 8 (VWAP) | BROKEN - wrong strategy |
| mr | 5 (tp/sl 0-3000) | 7 | DEGRADED - absurd ranges |
| orb | 3 | 4 | DEGRADED - no ATR filter |
| donchian | 3 | 4 | DEGRADED - no ATR filter |
| trend_mtf | missing | 5 | MISSING |

**Fix (V3.15.3):**
Migration script `scripts/migrate_v3-15-3_schema_sync.sql`:
- UPDATE 8 strategy schemas to match Python code
- INSERT trend_mtf (was never added to DB)
- DELETE 40 stale optimizer_state rows (dimension mismatch)
- DELETE stale space_exhaustion rows

**Key Learning:**
The Bayesian optimizer's search space comes from the DB, not Python code. **Any change to a strategy's `parameter_schema` in Python MUST be accompanied by a matching UPDATE to the DB.** Also delete the strategy's optimizer_state rows (dimension mismatch will cause errors or silent wrong behavior).

See `docs/EXTENDING.md` Step 3 for the updated procedure with sync warnings.

**Verification:**
```sql
-- Compare param counts: should match Python code
SELECT id, jsonb_object_keys(parameter_schema) as params
FROM strategy_types ORDER BY id;

-- Check all strategies producing runs
SELECT strategy_type_id, count(*) FROM runs
WHERE run_timestamp > NOW() - INTERVAL '30 minutes'
GROUP BY 1 ORDER BY 2 DESC;
```

---

### Refinement Worker Race Condition (V3.14.6)

**Status:** FIXED in V3.14.6 (2026-02-05)

**Symptom:**
- Dashboard shows "4 Discovery + 12 Refinement" workers but only 3 items in_progress
- Refinement throughput is ~25% of expected (3 winners refined instead of 12)
- CPU at 90%+ but most workers spinning on same winners

**Root Cause:**
All 12 refinement workers fetched the same batch of pending winners, then all tried to work on winner #1, winner #2, winner #3, etc. Only 3 actually got unique winners before the update to `in_progress` happened.

```python
# OLD (broken) - run_refinement_loop() lines 1917-2012
pending_winners = db.query(Winner).filter(refinement_status == 'pending').limit(12).all()
for winner in pending_winners:
    db.update({refinement_status: 'in_progress'})  # Too late! Others grabbed same batch
```

**Fix (V3.14.6):**
Used atomic row-level locking with `FOR UPDATE SKIP LOCKED`:

```python
# NEW - Atomic claim, one winner at a time
claim_query = text("""
    WITH candidate AS (
        SELECT id FROM winners
        WHERE refinement_status = 'pending'
        ORDER BY apex_phase DESC, apex_potential_score DESC
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    )
    UPDATE winners w
    SET refinement_status = 'in_progress'
    FROM candidate c
    WHERE w.id = c.id
    RETURNING w.*
""")
```

Each worker now atomically claims a unique winner. `SKIP LOCKED` ensures workers don't block waiting for locked rows - they skip to the next available winner.

**Verification:**
```bash
# Check in_progress count matches refinement workers (should be 12)
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"SELECT refinement_status, COUNT(*) FROM winners GROUP BY refinement_status;\""
```

**Key Learning:**
When multiple workers consume from a shared queue, use database row-level locking (`FOR UPDATE SKIP LOCKED`) to prevent race conditions. Simple SELECT + UPDATE patterns fail under concurrent access.

---

### API Worker Count Defaults Out of Sync (V3.14.5)

**Status:** FIXED in V3.14.5/V3.14.7 (2026-02-07)

**Symptom:**
- Dashboard "Start Refinement" button starts only 2+2 workers instead of expected 4+12
- Dashboard "Stop Refinement" button reverts to 5 workers instead of 16
- `mode.json` shows stale worker counts despite systemd being configured correctly

**Root Cause:**
The dashboard component (`RefinementControl.tsx`) hardcoded old worker counts that overrode the API's correct defaults. The API endpoints had been fixed in V3.14.5, but the dashboard still sent explicit values:
```typescript
// OLD (wrong) - dashboard sent these, bypassing API defaults
startRefinement({ discovery_workers: 2, refinement_workers: 2 })
stopRefinement({ discovery_workers: 5 })
```

**Fix (V3.14.5 API + V3.14.7 Dashboard):**
- V3.14.5: Updated API defaults to `discovery: 4, refinement: 12` (start) and `discovery: 16` (stop)
- V3.14.7: Dashboard now sends `{}` (empty), letting API defaults apply
- Updated `config.py` default from 5 to 16, `coordinator.py` default from 5 to 16
- Updated `scripts/ralph-engine.service` from `--workers 5` to `--workers 16`

**Prevention:**
When changing total worker count, update ALL of:
1. Systemd service file (`~/.config/systemd/user/ralph-engine.service`)
2. API defaults in `api/src/index.ts`
3. Dashboard should NOT hardcode counts (send `{}` to use API defaults)

See RUNBOOK.md "Mode Configuration" section for the sync checklist.

---

### Optimizer Dimension Mismatch After Parameter Schema Changes (V3.14.3)

**Status:** FIXED in V3.14.3 (2026-02-03)

**Symptom:**
- ~50% of runs fail with "Dimensions of point ... and space ... do not match"
- `loop_error` entries in engine logs
- Bandit weights table stays at 0 rows (no learning happening)

**Root Cause:**
When parameter schemas change (V3.8 added `base_timeframe`, V3.14 added `contract_size`), the pickled optimizer states in `optimizer_state` table contain stale scikit-optimize models with incompatible parameter space dimensions.

**Fix:**
```bash
# Stop engine, clear stale optimizer states, restart
ssh ralph-discovery "systemctl --user stop ralph-engine"
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c 'TRUNCATE optimizer_state;'"
ssh ralph-discovery "systemctl --user start ralph-engine"
```

**Prevention:**
After ANY changes to strategy parameter schemas, you MUST:
1. Truncate `optimizer_state` table
2. Restart engine

**Verification:**
```bash
# Check for dimension errors (should be 0)
ssh ralph-discovery "journalctl --user -u ralph-engine --since '5 minutes ago' | grep -i 'dimension' | wc -l"

# Check optimizer states loaded (should be 0 right after truncate)
ssh ralph-discovery "journalctl --user -u ralph-engine --since '2 minutes ago' | grep 'loaded_optimizer_states'"
```

---

### Understanding Thompson Sampler vs Winners Table (V3.14.4 - NEW)

**Status:** BY DESIGN - Documented for clarity

**Symptom:**
- Dashboard shows 9 strategies with winners in the Winners table
- Thompson Sampler heatmap only shows 3 strategies with non-zero weights
- User confusion: "Why don't all my winners show up in the heatmap?"

**Explanation:**
The Thompson Sampler (`bandit_weights` table) and Winners table track **different things**:

| Table | Tracks | Purpose |
|-------|--------|---------|
| `winners` | All-time winning strategies | Historical record |
| `bandit_weights` | Wins since last reset | Future strategy selection |

When the bandit is reset (via `TRUNCATE bandit_weights`), the Thompson Sampler starts fresh with uniform priors. Historical winners don't affect future selection because:

1. Old winners may have been found with biased exploration
2. A clean slate allows fair evaluation of all strategies
3. The learning algorithm needs fresh data to adapt to any code changes

**When Bandits Get Reset:**
- After fixing bandit success criteria (V3.14.3)
- After exploration/exploitation rebalancing changes (V3.11)
- When strategy parameter schemas change significantly
- Manual reset via `TRUNCATE bandit_weights`

**Checking Reset History:**
```sql
-- Find when bandit was last reset (first entry after truncate)
SELECT MIN(last_updated) as reset_time FROM bandit_weights;

-- Compare winners before/after
SELECT 
    CASE WHEN created_at > (SELECT MIN(last_updated) FROM bandit_weights)
         THEN 'After reset' ELSE 'Before reset' END as period,
    strategy_type_id, COUNT(*) as winners
FROM winners
GROUP BY 1, 2 ORDER BY 1, 3 DESC;
```

**This is Normal:** After a reset, the heatmap will be mostly 0% until new winners are discovered. This typically takes a few hours of running.

---

### Bandit Success Criteria Mismatch (V3.14.3)

**Status:** FIXED in V3.14.3 (2026-02-03)

**Symptom:**
- `mr` strategy gets 75%+ of all runs despite V3.11 exploration features
- Bandit weights show 104 wins for `mr`, 0-1 for all others
- After 32k+ runs, strategy distribution still heavily skewed

**Root Cause:**
Thompson Sampling bandit used **AND** logic for success:
```python
# OLD (wrong) - main.py line 1751
bandit_success = p1_viable and (p2_viable or p3_viable)
# Where: p1_viable = pr >= 0.50, p2/p3_viable = pr >= 0.40
```

But winner viability (V3.14.2) uses **OR** logic:
```python
# Winner criteria
is_apex_viable = p1_viable or p2_viable or p3_viable
# Where: p1_viable = pr >= 0.70, p2/p3_viable = pr >= 0.30
```

Only `mr` consistently hit BOTH criteria, so it accumulated wins while others stayed at 0.

**Fix:**
Aligned bandit success with winner viability (OR logic, same thresholds):
```python
# NEW (correct)
p1_viable = p1_pr >= 0.70
p2_viable = p2_pr >= 0.30
p3_viable = p3_pr >= 0.30
bandit_success = p1_viable or p2_viable or p3_viable
```

After code fix, reset bandit weights:
```bash
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c 'TRUNCATE bandit_weights;'"
```

**Monitoring:**
```sql
-- Check strategy distribution in bandit (should be more even)
SELECT strategy_type_id, SUM(total_wins) as wins, SUM(total_trials) as trials,
       ROUND(100.0 * SUM(total_wins) / NULLIF(SUM(total_trials), 0), 1) as win_pct
FROM bandit_weights
GROUP BY strategy_type_id ORDER BY trials DESC;
```

---

### Phase 2/3 Winners Too Rare - Strategies Not Consistency-Compliant (V3.13.0)

**Status:** ADDRESSED in V3.13.0 (2026-02-01)

**Symptom:**
- Of 49 runs that passed basic filters in 24 hours, only 1 had P2 ≥ 40%
- 83/105 winners came from `mr` on `SIL.v.0` - extreme concentration
- Breakout strategies structurally cannot pass 30% consistency rule (single big day dominates)

**Root Cause:**
The 30% consistency rule in Apex Phases 2/3 requires no single day to exceed 30% of total profits. Breakout strategies (7 of 9 original strategies) produce large sporadic wins that violate this rule.

**Fix (V3.13.0):**
1. Lowered P2/P3 viability threshold from 40% to 30%
2. Added 5 high-frequency "grinder" strategies with small targets:
   - `rsi_bounce` (20-40 trades/day)
   - `vwap_bands` (10-20 trades/day)
   - `micro_scalp` (15-30 trades/day)
   - `bb_fade` (15-25 trades/day)
   - `grid_scalp` (30-50+ trades/day)

**Monitoring:**
```sql
-- Check new strategy performance
SELECT strategy_type_id, COUNT(*) as runs,
       ROUND(AVG(apex_phase2_pr90)::numeric, 2) as avg_p2,
       ROUND(AVG(apex_phase3_pr365)::numeric, 2) as avg_p3
FROM runs 
WHERE strategy_type_id IN ('rsi_bounce', 'vwap_bands', 'micro_scalp', 'bb_fade', 'grid_scalp')
  AND run_timestamp > NOW() - INTERVAL '24 hours'
GROUP BY strategy_type_id;
```

---

### Timeframe Exploration Broken - All Strategies Hardcoded to 1m (V3.12.0)

**Status:** FIXED in V3.12.0 (2026-02-01)

**Symptom:**
- All winners are 1m timeframe despite V3.8 timeframe exploration being "enabled"
- 5m and 15m runs have MORE trades than 1m (impossible!)
- Bayesian optimizer's timeframe suggestions have no effect

**Evidence Before Fix:**
| Timeframe | Avg Trades | Expected |
|-----------|------------|----------|
| 5m | 6,526 | ~900 |
| 15m | 6,100 | ~300 |
| 1m | 4,512 | 4,500 |

5m/15m trades were HIGHER than 1m - the strategies were ignoring the timeframe!

**Root Cause:**
All 9 strategies had `extract_df(data, "1m")` HARDCODED. The `base_timeframe` parameter from the optimizer was completely ignored.

```python
# BROKEN - all strategies had this:
df = extract_df(data, "1m")  # Ignores params["base_timeframe"]
```

**Fix (V3.12.0):**
Updated all 9 strategy files to read timeframe from params:
```python
base_tf = params.get("base_timeframe", "1m")
df = extract_df(data, base_tf)
```

**Verification After Fix:**
| Timeframe | Avg Trades | Ratio to 1m |
|-----------|------------|-------------|
| 1m | 13,311 | 1.0x |
| 5m | 5,639 | 0.42x ✅ |
| 15m | 3,111 | 0.23x ✅ |

**Monitoring:**
```sql
-- Check for 5m/15m winners (should start appearing now)
SELECT base_timeframe, COUNT(*) as winners
FROM winners
WHERE created_at > '2026-02-02'
GROUP BY base_timeframe;

-- Check trade count by timeframe (should decrease)
SELECT parameters->>'base_timeframe' as tf, 
       ROUND(AVG(total_trades)) as avg_trades
FROM runs 
WHERE run_timestamp > NOW() - INTERVAL '2 hours'
GROUP BY 1 ORDER BY avg_trades DESC;
```

---

### Profit Factor Threshold Too Restrictive (V3.11.2)

**Status:** FIXED in V3.11.2 (2026-02-01)

**Symptom:**
- High-scoring strategies with excellent Apex phase pass rates (94% P1, 90% P2, 74% P3) not being saved as winners
- Runs show `failure_reason = 'Low PF: 1.10 (min 1.2)'`
- Total winners stuck at 104 despite 19k+ runs

**Root Cause:**
The `winner_min_profit_factor = 1.2` filter was too restrictive. For Apex trading, phase pass rates are more predictive of success than raw profit factor. A strategy with PF=1.10 but 90%+ phase pass rates is actually excellent.

**Fix (V3.11.2):**
- Lowered `winner_min_profit_factor` from 1.2 to 1.05 in `engine/src/config.py`
- Created backfill migration `scripts/migrate_v3-11-2_backfill_winners.sql` to promote qualifying runs from history

**Monitoring:**
```sql
-- Check for runs blocked by PF filter
SELECT failure_reason, COUNT(*) 
FROM runs 
WHERE failure_reason LIKE '%Low PF%'
GROUP BY failure_reason 
ORDER BY COUNT(*) DESC;

-- Check if high-scoring runs are passing
SELECT strategy_type_id, instrument_id, 
       ROUND(apex_potential_score::numeric, 1) as score,
       ROUND(profit_factor::numeric, 2) as pf,
       failure_reason
FROM runs 
WHERE apex_potential_score > 100
ORDER BY apex_potential_score DESC LIMIT 10;
```

**Key Learning:**
Config changes require full engine restart. Workers cache settings at startup. Use:
```bash
pkill -9 -f 'src.coordinator' && sleep 2 && \
cd ~/live/ralph-trades-v3/engine && \
nohup .venv/bin/python -m src.coordinator --workers 16 > engine.log 2>&1 &
```

---

## Current Open Issues

### 1. Exploration Floor Not Triggering (V3.15 Observation)

**Status:** EXPECTED BEHAVIOR - Monitoring

**Symptom:**
- `pair_exploration_selected` log messages never appear despite `RALPH_MIN_TRIALS_PER_PAIR=100`
- Thompson Sampling handles strategy distribution uniformly regardless

**Root Cause:**
Old runs from pre-V3.15 inflate the pair trial counts above the 100-trial threshold. The exploration floor only activates when a strategy-instrument pair has *fewer* than 100 total historical runs, but most pairs already exceed this from months of prior operation.

**Impact:** None -- the hierarchical Thompson Sampler with epsilon-greedy exploration (15%) and UCB acquisition is distributing runs across all 14 strategy types effectively. All strategy types getting runs with reasonable distribution.

**Resolution:** No action needed. The exploration floor will matter for newly added strategies or instruments that start from zero.

---

### 2. Currency Futures 100% No-Trades Rate

**Status:** WORKAROUND (disabled instruments)

**Symptom:**
6E, 6J, 6A, M6E instruments have 100% "No trades generated" failure rate.

**Root Cause:**
tp_ticks/sl_ticks ranges (4-200, 4-100) are calibrated for index futures tick sizes. Currency futures have very different tick dynamics:
- ES: tick_size = 0.25, so 200 ticks = 50 points
- 6E: tick_size = 0.00005, so 200 ticks = 0.01 (10 pips)

200 ticks on 6E is too small for any meaningful TP target.

**Workaround:**
Originally disabled: `UPDATE instruments SET active = false WHERE id IN ('6E.v.0', '6J.v.0', '6A.v.0', 'M6E.v.0');`

**Note (V4.0.1):** The duplicate instruments fix re-activated `6A.v.0`, `6C.v.0`, `6J.v.0`, `M6E.v.0` as part of dedup merge. `6B` and `6S` (new V4.0 instruments) are also active. These may still produce 100% no-trades. Monitor and disable if needed.

**Proper Fix (TODO):**
Implement instrument-specific parameter ranges or convert to points instead of ticks.

---

### 3. High No-Trades Rate on Certain Combos

**Status:** MONITORING

**Symptom:**
- donchian + ZN: ~90% no-trades
- va + ZB/CL: ~60-70% no-trades

**Root Cause:**
Different instruments have different volatility patterns. Parameter ranges that work for ES/NQ don't work for bonds/commodities.

**Potential Fixes:**
1. Disable problematic instruments
2. Create instrument-family-specific parameter ranges
3. Let Bayesian optimizer learn (it will naturally avoid these)

---

### 4. No-Trades Rate Above 20% Target

**Status:** ACCEPTABLE (29%)

**Symptom:**
Overall no-trades rate is 29%, above the 20% target.

**Root Cause:**
Combination of:
- donchian strategy (56% no-trades)
- va strategy on non-index instruments (47% no-trades)

**Mitigation:**
Winners per hour (1,180) exceeds target (36) by 32x, so this is acceptable. The Bayesian optimizer will learn to avoid unproductive parameter regions over time.

---

## Debugging Checklist

When something goes wrong, check in order:

1. **Are workers running?**
   ```bash
   ps aux | grep coordinator | grep -v grep
   ```

2. **Any errors in logs?**
   ```bash
   tail -100 /tmp/ralph-coordinator.log | grep -iE 'error|exception|fail'
   ```

3. **Is the database accessible?**
   ```bash
   PGPASSWORD='ralph' psql -h 127.0.0.1 -U ralph -d ralph -c "SELECT 1;"
   ```

4. **Are runs being saved?**
   ```bash
   PGPASSWORD='ralph' psql -h 127.0.0.1 -U ralph -d ralph -c \
     "SELECT COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '1 minute';"
   ```

5. **What's the failure distribution?**
   ```bash
   PGPASSWORD='ralph' psql -h 127.0.0.1 -U ralph -d ralph -c \
     "SELECT failure_reason, COUNT(*) FROM runs 
      WHERE run_timestamp > NOW() - INTERVAL '5 minutes' 
      GROUP BY 1 ORDER BY 2 DESC;"
   ```

6. **Did you restart after DB changes?**
   Workers cache instruments and schemas. Always restart after changes.

---

## Reporting New Issues

When documenting a new issue, include:

1. **Symptom:** What you observed
2. **Root Cause:** Why it happened
3. **Fix:** How to resolve it
4. **Prevention:** How to avoid in future

Add to this document and commit.

---

## When Fixing Bugs

**IMPORTANT:** When you fix a bug, immediately:

1. Add it to the **Fixed Issues** section above (most recent first)
2. Update `CHANGELOG.md` with the fix
3. Bump version in `docs/INDEX.md` and `AGENTS.md` if doing a release
4. Commit both docs and code changes together

---

## Historical Fix Log (Moved from CLAUDE.md 2026-04-15)

These fixes are baked into the codebase. Kept here for root-cause archaeology.

### Failure Pause Counter Not Incrementing (V4.1 — FIXED 2026-03-31)

**Symptom:** Executor's failure pause (3 consecutive rejections → 30 min cooldown) never triggered. Strategies spammed rejected webhooks indefinitely.

**Root Cause:** `_record_order()` was called before `_consecutive_failures` counter increment. If `_record_order()` threw, the counter never incremented.

**Fix:** Counter increment moved before `_record_order()`, which is now wrapped in `try/except`.

---

### Post-Restart Optimizer Duplicate Loop (V5.1.2 — FIXED)

**Symptom:** After engine restart, workers spun at 80% CPU producing zero new runs. All Bayesian suggestions were immediately flagged as duplicates.

**Root Cause:** Optimizer states loaded from DB lagged behind actual run history. `check_duplicate()` found every suggestion already tested — infinite loop.

**Fix:** `check_duplicate()` now returns the existing run's `optimization_score` and feeds it back to the optimizer via `record()`, advancing past stale saved state. Uses `db.query(Run.optimization_score)` (column-only) to avoid SQLAlchemy `DetachedInstanceError`.

---

### NG Strategy Swap (V4.1.2 — DONE)

**What happened:** Strategy 7 (Ultra Giant, grid_scalp NG, TP=211/SL=55) had TP/SL 20× outside schema bounds — bracket orders never fired. Disabled and replaced with Strategy 10 (trend_mtf NG, TP=51/SL=12, 5m base, score=85.14, 92% pass rate).

---

### Backtester Signal/Data Misalignment (V5.1.4 — FIXED 2026-04-07)

**Symptom:** Single-TF strategies with `base_timeframe != "1m"` had garbage scores. Signals generated on base_tf index (e.g., 15m → N/15 entries) but backtester simulated on 1m bars (N entries) — signal index 10 mapped to 1m bar #10 instead of 15m bar #10.

**Fix:** `run_backtest()` calls `signals.reindex(df.index, fill_value=False)` after `generate_signals()` when lengths don't match. MTF strategies unaffected.

**Cleanup:** 1,064 invalid winners archived, 714 `optimizer_state` rows purged for the 14 affected strategy types.

---

### Session Flatten Exit Pricing Bugs (V4.1.3 — FIXED)

Three bugs caused $5,089 in phantom losses on 2026-04-07:
1. Session flatten used `live_instrument_id` for IBKR bars (empty for MES → orphaned DB position). **Fix:** Split into `ct_instrument`/`instrument_id`.
2. IBKR bars fetched BEFORE flatten (stale data). **Fix:** Moved bar fetch after flatten+verification.
3. `_check_fills` could race session flatten and use TP/SL computation (wrong for market-order flattens). **Fix:** Added `_flatten_pending` guard set.

---

### IBKR Backfill Silent Failure (V4.1.9 — FIXED)

**Symptom:** `scripts/ibkr_backfill.py` had always failed silently since creation. Historical data ended at 2026-01-29 for 10+ weeks.

**Root Causes:** (1) 60s timeout too short for large requests. (2) Single request for 365 days exceeds IBKR per-request limits.

**Fix:** Chunks into 20-day windows with 300s timeout each, resolves ContFuture to concrete Future for endDateTime pagination. Cache path: `engine/data/nt_exports/cache/{SYMBOL}_stitched.parquet`.

---

### Historical Data Stale Since Jan 29 (FIXED 2026-04-10)

All NinjaTrader CSV exports and parquet cache ended at 2026-01-29. IBKR backfill cron ran weekly but always failed (see bug above). All 357,035 engine runs and 2,868 winners were optimized against stale data. Live execution was unaffected (uses IBKR streaming bars). Run `scripts/revalidate_winners.py --archive --live` after backfill to identify stale winners.

---

### `tradovate_account_id` is `str`, Not `int` (V4.1.11 — FIXED)

**Symptom:** Adding Tradeify sim account with string ID `TDFYSL50386091176` caused `int()` cast to crash at strategy loading — silently blocked 28 of 34 strategies from loading.

**Fix:** `LiveStrategy.tradovate_account_id` changed from `int` to `str` throughout. Field is now `str` — no code changes needed for future string IDs.

---

### Daily Bar Export Date Filter Bug (V4.1.12 — FIXED)

**Symptom:** Daily IBKR bar export dropped bars when IBKR bar index timezone didn't match UTC, leaving partial files.

**Fix:** Removed date filter (`bars.index.date == today_utc`). Now exports full 2000-bar buffer. Analysis tools handle date filtering downstream.

This prevents knowledge loss and helps future debugging.

---

### Executor Restart Loses Open Position State — `has_position=0` After Restart (V4.1.19 — FIXED 2026-04-29)

**Symptom:** After restarting `ralph-live` while a live position was open (issue #100: Long QM on SimCT-Tradeify-1), `signal_pipeline` logs showed `has_position=0` across all 16 strategies. DB had `current_position=1` and CrossTrade confirmed the live position. The position was unprotected — session-end flatten would not have fired.

**Root Cause (RC1, Critical):** `CrossTradeTrader.get_positions()` swallowed ALL exceptions internally and returned `[]` on any network/parse failure. `_reconcile_positions()` received `[]`, saw `db_pos=1 / nt_pos=0`, and executed `reconcile_closing_db_position` — writing a phantom close and zeroing `current_position`. The existing `try/except continue` in the reconcile was dead code because exceptions never reached it.

**Root Cause (RC2, High):** `place_bracket()` returns no order IDs (CrossTrade webhook is fire-and-forget). `live_positions.stop_order_id` / `take_profit_order_id` were always NULL.

**Root Cause (RC3, Doc):** CrossTrade `/positions` endpoint lags 30-120s after a bracket TP/SL fill. Existing 5s poll handles this correctly — no code change needed.

**Fix (V4.1.19, PR #118, 2026-04-29):**
- Removed exception swallowing from `get_positions()` — all 6 callsites already had `try/except`. Exceptions now propagate correctly.
- Added 500ms confirmation re-query in `_reconcile_positions()` before zeroing any position the first CT query shows as flat. Both queries must confirm flat before writing the phantom close.
- Added `CrossTradeTrader.get_orders()` and `_try_save_bracket_order_ids()` helper — queries CT `/orders` after entry fill to populate bracket order IDs. Best-effort, never blocks position creation.

**Key lesson:** A method returning a sentinel value (`[]`) instead of raising makes all callers' `try/except` blocks silently ineffective. Verify that exception handlers are reachable, not just syntactically present.

---

### NT Recovery Exit-Fill Orphaned by Reconciler Time Window (V4.1.20 — FIXED 2026-04-30)

**Symptom (issue #109):** NT executed Short 2 ES on SimCT-Bulenox-1 (s91, orb) at 17:20:13 UTC on 2026-04-29. `nt_executions` row id=604 had `matched_position_id=NULL` and `reconciled_at` set as orphan. lp1130 was a Long 2 ES that opened and closed in 0.09 seconds at 17:21:20 UTC.

**Root Cause:** `_try_nt_execution_recovery` fires up to 120s after the actual NT execution when the fast-poll missed the entry fill. It correctly created and closed lp1130, but lp1130's `opened_at` (17:21:20) was 7 seconds past the reconciler's `nt_time + 60s` window (17:21:13). The reconciler couldn't match exit exec id=604 to lp1130. After 300s grace, exec 604 was classified as orphan. Secondary: `strategy.current_position` was never reset to 0 after nt_recovery's `_close_position`, leaving a stale non-zero counter that caused a spurious `ct_tp_sl_exit_detected` 5s later.

**Fix (V4.1.20, PR #119, 2026-04-30):**
- After `_close_position` in `_try_nt_execution_recovery`, query back the recovery position and directly SET `matched_position_id = pos_id, reconciled_at = NOW()` on the exit NT execution row. `AND reconciled_at IS NULL` guard prevents double-update if the row was already orphaned before the fix deployed.
- After `_close_position`, reset `strategy.current_position = 0` and call `_save_strategy_state` — nt_recovery opens and closes in one shot; the order-send path already incremented the counter.

**Issue #108 (split-fill aggregation):** Reconciler fix was already deployed in commit 24752e8 (V4.1.20 `POSITION_MATCH_SQL` remaining-capacity LEFT JOIN). Issue was left open after a direct-push commit; closed manually.

**Key lesson:** When a writer (nt_recovery) synthesizes DB rows to backfill a missed event, it must also link those rows to the reconciliation system — it can't rely on time-windowed matchers that assume the fill and the record are created close in time.

---

### Audit BT_DATA_STALE False-Positive on Valid End-of-Session Export (V4.1.21 — FIXED 2026-04-30)

**Symptom (issue #105):** `post_market_audit.py --run-backtests` classified every strategy as `G_DATA_QUALITY` with `BT_DATA_STALE` regardless of whether `daily_bars/` files were present and complete.

**Root Cause (Layer 1 — executor, fixed V4.1.18 / issue #96):** `_export_daily_bars_per_instrument()` was called at executor startup (~09:10 ET) when strategies were pre-session-flat. It wrote parquet files with only pre-market IBKR bars (last bar ~04:16 ET), then set `_bars_exported_today[instrument] = today` — blocking the end-of-session export from ever running. The `datetime.utcnow() >= session_end_utc` guard added in V4.1.18 prevents the startup export.

**Root Cause (Layer 2 — audit, fixed V4.1.21 / issue #105):** The freshness check in `generate_signals_for_strategy` used `if _last_bar < _session_close` (strict). IBKR 1m bars are open-timestamped — the last bar for a 16:00 ET session close is the 15:59 bar (19:59 UTC), which always fails `< 20:00 UTC`. Even a perfectly complete end-of-session export returned BT_DATA_STALE.

**Fix (V4.1.21, PR #120, 2026-04-30):** Changed threshold to `_session_close - timedelta(minutes=10)`. Any file with last bar ≥ 15:50 ET passes (executor's completeness threshold is 5 minutes, so any export it accepts will pass the audit). Pre-market bars and genuinely truncated exports (< 15:50 ET) are still correctly flagged.

**Key lesson:** When comparing timestamps to a nominal boundary (session close), always apply a tolerance that accounts for how the data source represents that boundary. IBKR open-timestamped bars will always be 1 minute "short" of the close they cover.

---

### Reconciler instr_like Regression + Short-Position Remaining-Capacity Bug (V4.1.22 — FIXED 2026-04-30)

**Symptom (issue #110):** NT fills for micro-instrument strategies (MES, MNQ, MYM, etc.) were either orphaned or only partially linked. On 2026-04-29, s85 (trend_mtf, ES.v.0, contract_size=0.5 = 5 MES) had a fragmented 5-lot exit at 18:09:08 split into 4 NT execution rows (qty=1+1+1+2=5). Fill id=614 (qty=1) matched position lp1133; fills 615-617 (qty=1+1+2) were orphaned. P&L was correct.

**Root Cause 1 — normalize_instrument regression (PR #114 / issue #107):** `normalize_instrument("MES JUN26")` returned "ES", making `instr_like = "ES%"`. But the executor stores the translated micro instrument in live_orders (`contract_symbol = "MES.v.0"`) and live_positions (`contract_symbol = "MES"`). `"MES.v.0" LIKE 'ES%'` = FALSE; `"MES" LIKE 'ES%'` = FALSE. All micro-instrument matching was silently broken post-deployment (Syncthing synced at 23:55 UTC on 2026-04-29). The old code used `base_symbol()` directly ("MES%") and worked correctly.

**Root Cause 2 — Short-position ABS() missing:** `POSITION_MATCH_SQL` had `(p.quantity - already_matched) >= fill_qty`. For Short positions, `p.quantity` is negative (e.g., -5). `(-5 - 0) >= 1` = FALSE. The remaining-capacity check never passed for Short positions, so only the FIRST exit fill could match (when `already_matched = 0`... actually, also fails for Short). In practice fill 614 matched via the old code (pre-23:55 sync); the new code would fail even for single exact-qty exit fills on Short positions.

**Fix (V4.1.22, issue #110, 2026-04-30):**
- `try_match_to_order` and `try_match_to_position`: changed `instr_like` from `normalize_instrument(...) + "%"` to `base_symbol(...) + "%"`. This correctly uses "MES%" to match "MES.v.0" and "MES".
- `POSITION_MATCH_SQL`: changed `p.quantity` to `ABS(p.quantity)` in both the capacity filter and ORDER BY. Short positions (qty < 0) now compute remaining correctly.
- `normalize_instrument()` function removed (was only used for instr_like; `INSTRUMENT_ALIASES` dict kept as reference).
- DB backfill: `UPDATE nt_executions SET matched_position_id = 1133 WHERE id IN (615, 616, 617)` — links the three orphaned fragmented fills from 2026-04-29 to their position.

**Key lesson:** When normalizing instrument names for SQL matching, the comparison must match the form stored in the DB (the executor's translated/micro form), not the strategy's base instrument. Normalizing to the standard form breaks micro-instrument strategies. Use `base_symbol()` to strip only the contract month suffix.

---

### s75 (orb/YM, SimCT-Tradeify-2): Tight SL = $12.50, 10.8:1 R:R (investigation closed 2026-04-30)

**Symptom (issue #111):** Strategy 75 (orb, YM.v.0, contract_size=0.5) averaged 30-second trade durations on 2026-04-29 across 8 trades. One position (lp1100) lasted 3.7ms.

**Analysis:**
- `sl_ticks=5`, `tp_ticks=54`, `contract_size=0.5` = 5 MYM contracts, MYM tick = $0.50.
- Dollar SL = 5 ticks × $2.50/tick (5 MYM) = **$12.50**. Dollar TP = 54 × $2.50 = **$135**.
- R:R = 54:5 = 10.8:1. Break-even win rate = 1/(1+10.8) = **8.5%**.
- 2026-04-29: 10 trades, 4 wins (40% win rate), +$197.50.
- The 3.7ms position (lp1100) is normal CrossTrade behavior: SL bracket placed at entry+5 ticks, price gapped through SL before the next CT poll cycle. P&L=-$17.50 (5 ticks + 2-tick slippage at market).

**Decision:** Accept as-is. Strategy is profitable with a 40% win rate >> 8.5% breakeven. The tight SL is by design — high R:R keeps it positive even with frequent SL hits. Only 2 days of live data (April 28-29); continue monitoring but no parameter change needed.

---

### s84 (bb_squeeze/NQ, SimRalph-6): Zero lifetime trades — no signals generated (investigation closed 2026-04-30)

**Symptom (issue #112):** Strategy 84 (bb_squeeze, NQ.v.0, SimRalph-6, contract_size=0.5) had zero trades on 2026-04-29. Investigation confirmed it has **zero lifetime positions** since creation on 2026-04-28 12:30 UTC.

**Analysis:** Executor logs for 2026-04-29 show only startup messages (`pnl_config_updated`, `instrument_translated`, `contract_resolved_crosstrade`) for s84. Signal pipeline snapshots consistently show `no_signal` for the checked strategies; s84 was never in a `signal_found` state. Root cause: bb_squeeze conditions (`squeeze_threshold=0.015313`, `bb_std=2.5`, `squeeze_bars=3`) did not trigger on MNQ 5m bars during the session. NOT a max_positions blockout.

**Decision:** Keep enabled. s84 is only 28 hours old — too early to classify parameters as unviable. Monitor for 5+ more sessions before considering parameter adjustment or disabling.
