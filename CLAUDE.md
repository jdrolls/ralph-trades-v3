# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Quick Start

**Read [AGENTS.md](AGENTS.md) first** - It's the authoritative entry point with complete context on V5.1 features, architecture, and common tasks.

## Build & Run Commands

### Engine (Python 3.11+)
```bash
cd engine
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Run locally (single worker, debug)
python -m src.main

# Run production (16 parallel workers)
python -m src.coordinator --workers 16

# Run tests
pytest tests/
```

### API (Bun + Hono)
```bash
cd api
bun install
bun run dev      # Development (port 4000, watch mode)
bun run start    # Production
```

### Dashboard (Next.js 14)
```bash
cd dashboard
bun install
bun run dev      # Development (port 3000)
bun run build    # Production build
bun run lint     # ESLint
```

### Docker (local dev)
```bash
docker-compose up -d postgres    # Database only
docker-compose up                # All services
```

## Architecture

```
Engine (Python) ──writes──> PostgreSQL <──reads── API (Bun/Hono) <──fetches── Dashboard (Next.js)
     │                          │
     └── state/status.json      └── winners, runs, bandit_weights, optimizer_state
```

**Three-tier system:**
1. **Engine** - ML-powered discovery loop with 16 parallel workers. Thompson Sampling selects strategy+instrument, Bayesian Optimization suggests parameters, Apex Simulator validates against funded trading rules.
2. **API** - All routes in `api/src/index.ts`. Reads from PostgreSQL, returns JSON.
3. **Dashboard** - Polls API every 30-60s. Route components in `dashboard/src/app/`.

## Key Directories

| Path | Purpose |
|------|---------|
| `engine/src/config.py` | All settings (V5.1: `ralph_eval_workers`, `ralph_pa_workers`, `ralph_min_trials_per_pair`) |
| `engine/src/main.py` | Discovery loop (101KB - read carefully) |
| `engine/src/coordinator.py` | Parallel worker management |
| `engine/src/strategies/` | 15 strategy implementations |
| `engine/src/learning/` | Thompson Sampling, Bayesian, Regime Detection |
| `engine/src/core/apex.py` | Apex phase simulator |
| `engine/src/crosstrade/` | V4.1: CrossTrade API (auth, client, trading) — webhook order execution + REST state queries |
| `engine/src/tradovate/` | V4.0: Tradovate API (auth, client, contracts, data, trading, websocket) — kept as fallback |
| `engine/src/live/` | V4.0: Live execution (executor, risk manager, session). **System-level** service (`sudo systemctl` required) |
| `engine/src/jobs/` | V4.0: Scheduled jobs (data_refresh, winner_reeval) |
| `engine/src/monitoring/` | V4.0: Degradation detection |
| `api/src/index.ts` | All 30+ REST endpoints including `/api/live/*` |
| `dashboard/src/app/live/` | V4.0: Live trading UI (overview, strategies, positions, accounts) |
| `docs/` | Full documentation (start with INDEX.md) |

## VPS Operations

```bash
# SSH access
ssh dora

# Engine control (user-level systemd - NO sudo)
systemctl --user start ralph-engine
systemctl --user stop ralph-engine
systemctl --user restart ralph-engine
journalctl --user -u ralph-engine -f

# Health check (should show 17: 1 coordinator + 16 workers)
ps aux | grep coordinator | grep -v grep | wc -l

# Database
PGPASSWORD=ralph psql -h localhost -U ralph -d ralph
```

## Critical Gotchas

1. **DB Schema Sync** - Strategy `parameter_schema` in database must match Python code. After any schema change:
   ```bash
   TRUNCATE optimizer_state;
   systemctl --user restart ralph-engine
   ```

2. **System vs User Systemd** - A system-level `ralph-engine.service` exists but is DISABLED. Always use `systemctl --user` (no sudo). If you see 30+ processes instead of 17, check: `sudo systemctl status ralph-engine`

2a. **Engine Logs via Journal** - `ralph-engine.service` uses `StandardOutput=journal` (changed 2026-04-06 from `append:engine.log` which bypassed journald entirely). Use `journalctl --user -u ralph-engine -f` for live logs. The old `engine.log` file no longer exists — do not recreate it.

3. **Config Caching** - Workers cache settings at startup. Changes to `config.py` or environment variables require a FULL restart.

4. **Atomic Restart** - Use separate SSH commands (chaining with `&&` fails on timeout):
   ```bash
   ssh dora "systemctl --user stop ralph-engine"
   ssh dora "systemctl --user start ralph-engine"
   ```

5. **rsync .env** - ALWAYS exclude `.env` from rsync (`--exclude '.env'`). VPS `.env` has production Tradovate credentials that differ from local.

6. **Dashboard Rebuilds** - Dashboard is a Next.js static build. Code changes are NOT visible until you run `bun run build` on the VPS AND restart the dashboard service. `bun` is not in PATH for non-interactive SSH — prefix with `export PATH=$HOME/.bun/bin:$PATH`.

7. **Live Executor is System-Level** - `ralph-live.service` requires `sudo systemctl` (NOT `systemctl --user`). `sudo systemctl restart ralph-live` works over SSH without a tty, but `sudo systemctl status ralph-live` requires a tty (password prompt). To check status, use `ps aux | grep src.live` and `tail ~/live/ralph-trades-v3/engine/live-executor.log`.

8. **Score Fields (V5.1)** - Dual-mode scoring: eval mode uses `score_for_eval()` (pass_rate × speed, 0-100), PA mode uses `score_for_pa()` (survival_rate × avg_extraction, dollar EV). `optimization_score` stores the mode-specific score. `optimization_mode` column on `runs` table indicates 'eval' or 'pa'. `winner_mode` column on `winners` table. V5.1 stats filter to `run_timestamp >= '2026-03-15 13:46:00'`. 50K accounts (not 100K).

9. **Dual-Mode Engine (V5.1)** - Engine runs two independent optimization loops: eval workers (default 5) optimize for fast eval pass, PA workers (default 7) optimize for dollar extraction. Separate TS bandits and Bayesian optimizers per mode. `mode.json` controls allocation: `{"eval_workers": 5, "pa_workers": 7, "refinement_workers": 0}`. Dashboard WorkerControl component adjusts allocation live.

30. **Self-Maintaining Engine (V5.1.3)** - Coordinator has three automated maintenance systems: (1) **Memory-aware worker scaling** reads cgroup `memory.current` every 60s — sheds workers above 80% of `ralph_memory_budget_gb` (24 GB default), adds workers below 60% sustained for 5 checks. Uses cgroup path NOT VmRSS sums (VmRSS double-counts COW shared pages). (2) **Optimizer state cleanup** runs every 10 minutes — deletes DB rows with `observation_count=0` older than 1 hour. On startup, deletes ALL empty states. (3) **Batched unfreezing** limits V5.1.3 exhaustion→cooldown migration to 50 per process restart via class-level counter `BayesianParamOptimizer._unfreeze_count`. Worker spawn delay is 3s (configurable via `ralph_worker_spawn_delay`). MemoryMax is 28 GB.

10. **Mode-Filtering is Critical (V5.1)** - EVERY database query that partitions runs/bandits/optimizer state MUST filter by `optimization_mode` or `mode`. Missing mode filters cause silent bugs: `check_duplicate()` without mode filter made PA workers loop forever (all params already tested by eval). `count_trials()` without mode filter broke exploration floors. When adding queries, always include the mode dimension.

11. **IBKR Data Backfill** - Engine uses NinjaTrader CSV exports + parquet cache as primary data source. 7 instruments (ZS, ZL, ZW, ZC, ZM, MET, 6S) have no data — disabled until IBKR backfill runs. Weekly cron: `scripts/sunday-ibkr-backfill.sh` (Sunday 22:30 UTC). Manual: `python3 scripts/ibkr_backfill.py --instruments ZS,ZL --wait-for-gateway`.

12. **NG Contract Size (V5.1.1)** - MNG (Micro Natural Gas) is NOT available on Tradovate for Apex. NG removed from `HAS_MINI_INSTRUMENTS` — only explores `[1.0, 2.0]`. All other micros (MES, MNQ, MYM, M2K, MCL) ARE available. 2,140 fractional NG winners archived. Top 50 re-simulated at 1.0 contracts via `scripts/resim_ng_at_full_contract.py`.

13. **Category Leaderboard Scoring (V5.1.1)** - Category views use `optimization_score` (not `apex_potential_score`). `category_leaderboard` excludes `archived` AND `winner_mode IS NULL` winners. `category_leaderboard_all` (legacy toggle ON) includes them. Variants endpoint also excludes archived. Refinement selection uses `optimization_score` for both eval and PA modes.

14. **Live Executor Faithful Execution (V4.0.6)** - Three critical fixes ensure the live executor matches backtester behavior:
    - **TP/SL in points, not ticks:** Tradovate's bracket API `profitTarget`/`stopLoss` fields are in POINTS. The executor now converts: `tp_points = tp_ticks * tick_size`. Previously passed raw tick counts, causing 4x wider TP/SL on ES/MES (16 pts instead of 4 pts).
    - **Multi-timeframe signals:** For MTF strategies (e.g., `trend_mtf`), the executor resamples 1m IBKR bars to build higher timeframes and passes `{"1m": df, "15m": df_15m}` dict. Previously passed a bare DataFrame, which disabled the 15m HTF filter entirely.
    - **Flat-position gate:** The executor only generates entry signals when `current_position == 0`, matching the backtester's one-position-at-a-time model. Previously stacked multiple entries on rapid signals.

15. **CrossTrade Integration (V4.1)** - CrossTrade replaces Tradovate for order execution. Webhook format is **semicolon-delimited key=value pairs** (`key=secret;command=place;account=SimRalph-1;instrument=MES 06-26;action=buy;qty=1;order_type=market;tif=day;take_profit=16ticks;stop_loss=32ticks;`). NOT freeform text, NOT JSON. TP/SL in ticks natively (no conversion). NinjaTrader instrument format: `{BASE} {MM-YY}` (e.g., `MES 06-26`). REST API wraps responses: `{"accounts": [...]}`, `{"positions": [...]}`. Position fields: `marketPosition` (Long/Short), `averagePrice`, `unrealizedProfitLoss`. Config: `CROSSTRADE_SECRET_KEY`, `CROSSTRADE_WEBHOOK_URL`, `RALPH_LIVE_BROKER=crosstrade`. 5 sim accounts: SimRalph-1 through SimRalph-5. SimRalph-1 copy-trades to APEX PA.

16. **Executor Hot-Reload (V4.1)** - The executor polls the DB every 60 seconds for strategy changes (new/disabled/re-enabled). New strategies and IBKR instrument subscriptions are added automatically without restart. State preserved across reloads: pending orders, failure counters, IBKR connection. **After enabling a strategy via dashboard, wait up to 60s** for the executor to pick it up.

17. **Exit Price IBKR Bar Lookup (V4.1)** - When detecting TP/SL exits via CrossTrade, the executor looks up the exit price from IBKR bars. **Always use `strategy.instrument_id`** (e.g., `ES.v.0`) for bar lookup, NOT `live_instrument_id` (e.g., `MES.v.0`). IBKR subscribes to the base instrument only. Using the mini instrument returns empty bars → exit_price=0 → P&L never recorded. Same applies to `_update_position_prices()`.

18. **Monthly Contract Roll (V4.1)** - CrossTrade uses NinjaTrader instrument format `{BASE} {MM-YY}`. Roll logic differs by expiry cycle: **Quarterly** (ES, NQ, YM, RTY): roll after 14th of delivery month. **Monthly** (NG, CL, HG, PL): contract expires ~25th of the month BEFORE delivery — roll after the 25th of the prior month. E.g., NG April delivery expires ~March 27, so after March 25 use NG May (`NG 05-26`).

19. **Base Timeframe Resampling (V4.1.1)** - IBKR always provides 1m bars. For single-TF strategies with `base_timeframe != "1m"` (e.g., `trend` on 15m), the executor resamples 1m bars to the base timeframe before passing to `generate_signals()`. Without this, a 16/42 EMA crossover runs on 1m data instead of 15m — completely different signals vs backtest. **Bar limit scales with timeframe**: `bar_limit = max(500, 100 * tf_minutes)`. For 15m strategies this requests 1500 1m bars → ~100 15m bars. Previously hardcoded at 500, which only gave ~34 15m bars — below the 50-bar minimum, silently preventing ALL non-MTF 15m strategies from ever generating signals.

20. **CrossTrade REST API Filtering (V4.1)** - The `/positions?account=X` and `/orders?account=X` params are **BROKEN** — they return ALL data regardless of account. The executor fetches unfiltered and filters client-side by the `account` field in each response. The `/executions` endpoint does not exist (404). The `cancelallorders` webhook command is **global** — no account/instrument params, cancels ALL orders on ALL accounts.

21. **NinjaTrader Sim Data Subscriptions (V4.1)** - NinjaTrader loads market data on-demand. Sim accounts need an open chart or Market Analyzer for each instrument to activate the data feed. Without it, orders get "Market data unavailable" or "no market data to drive simulation engine." NG is especially prone to dropping its subscription. Keep charts open for all traded instruments.

22. **Strategy Detail Page (V5.1.1)** - `/live/strategy/[id]` shows KPI stats and trade history for a live strategy. Stats computed from `live_positions` (not `live_orders`). The orders endpoint's correlated subquery time-window matching is unreliable — always use positions as the authoritative P&L source. Positions before 2026-03-25 are excluded (pre-V4.0.6 TP/SL bug data). PostgreSQL DECIMAL values arrive as strings in the API response — always wrap in `Number()` or `parseFloat()` before calling `.toFixed()`.

23. **Failure Pause Bug Fix (V4.1)** - The executor's failure pause mechanism (3 consecutive rejections → 30 min cooldown) wasn't working because `_record_order()` was called before the `_consecutive_failures` counter increment. If `_record_order()` threw, the counter never incremented. Fixed 2026-03-31: counter increment moved before `_record_order()`, which is now wrapped in try/except.

25. **Executor Event Loop Freeze (V4.1.1)** - The executor's async main loop can freeze after the daily IBKR Gateway restart (5 AM ET / 09:00 UTC). The ib_async background task and the main loop share the asyncio event loop; without periodic activity touching the IBKR bar buffers, the loop can stall indefinitely (process alive but no log output). Fixed with a 30-second heartbeat that reads bars for all instruments, keeping the event loop responsive. The heartbeat also serves as a liveness signal in logs. `kill` sends SIGTERM which systemd treats as clean exit — won't auto-restart. Use `sudo systemctl restart ralph-live` or `kill -9` + wait for `Restart=on-failure`.

26. **Executor Restart via SSH** - `sudo systemctl restart ralph-live` requires password. Use: `ssh dora 'echo "PASSWORD" | sudo -S systemctl restart ralph-live'`. The sudoers file at `/etc/sudoers.d/ralph-live` was not present as of 2026-04-01 — password is required.

27. **Post-Restart Optimizer Reconciliation (V5.1.2)** - After engine restart, optimizer states loaded from DB lag behind actual runs. `check_duplicate()` now returns the existing run's `optimization_score` and feeds it back to the optimizer via `record()`, advancing it past stale saved state. Without this, workers spin in duplicate loops producing zero runs. The fix uses `db.query(Run.optimization_score)` (column-only) to avoid SQLAlchemy `DetachedInstanceError`.

28. **Disabled Instruments Must Be `active=false` in DB** - 7 instruments (ZS, ZL, ZW, ZC, ZM, MET, 6S) had `active=true` despite no data, causing workers to waste cycles on `data_not_found` after every restart (missing-data blacklist is in-memory, lost on restart). Set via: `UPDATE instruments SET active = false WHERE id IN ('ZS','ZL','ZW','ZC','ZM','MET','6S');`

29. **Health Check V4.1.1** - `scripts/live-trading-check.sh` upgraded to check: CrossTrade API connectivity (Bearer auth), NinjaTrader "Market data unavailable" rejection patterns, engine/API/dashboard via process detection (not `systemctl --user` which fails from cron), per-strategy P&L in Telegram reports, IBKR bars per instrument. See `docs/RUNBOOK.md` V4.1 section for full details.

30. **Computed Exit Prices (V4.1.2)** - CrossTrade `/executions` endpoint returns 404 — no actual fill prices available. When bracket TP/SL fires (position disappears), the executor now COMPUTES the exit price from `entry ± (tp_ticks × tick_size)` or `entry ± (sl_ticks × tick_size)`, using IBKR bar close direction to determine TP vs SL. Sanity check: if computed price is >20 ticks from IBKR close, falls back to IBKR close (indicates session flatten or manual close, not bracket exit). Logs both prices for auditing: `exit_price_computed` with `source=computed|ibkr`. Fill check interval reduced from 10s to 5s.

31. **Session Flatten Verification (V4.1.2)** - After sending CrossTrade flatten command at session close, executor now verifies the position actually closed (waits 3s, re-queries /positions). Retries up to 3 times. If position still open after 3 retries, sends Telegram alert about orphaned position. Previously, flatten was fire-and-forget — orphaned positions went undetected.

32. **NG Strategy Swap (V4.1.2)** - Strategy 7 (Ultra Giant, grid_scalp NG, TP=211/SL=55) disabled. Those TP/SL were 20x outside grid_scalp schema bounds — bracket orders never fired during sessions. Replaced with Strategy 10 (trend_mtf NG, TP=51/SL=12, 5m base, score=85.14, 92% pass rate). The new TP/SL will actually fire. NG requires NinjaTrader Market Analyzer chart to maintain data subscription.

33. **Failure Handling Improvements (V4.1.2)** - Rejection logging now includes instrument name (not just strategy_id). Daily rejection counter with Telegram alert at 10+ rejections per strategy. Gradual recovery after 30-min pause: 60s extra cooldown before resuming normal signal generation, preventing rapid-fire rejections when data subscription is intermittent.

34. **Backtester Signal/Data Misalignment (V5.1.4 — FIXED)** - Single-TF strategies with `base_timeframe != "1m"` had misaligned signal/data arrays. Signals were generated on base_tf bars (e.g., 15m → N/15 entries) but backtester simulated on 1m bars (N entries). **Fix:** `run_backtest()` now reindexes signals to the 1m index after `generate_signals()` when lengths don't match (`signals.reindex(df.index, fill_value=False)`). MTF strategies unaffected (already generate on 1m index). Pre-fix non-1m winners archived via `migrate_v5-1-4_fix_single_tf_misalignment.sql`. Optimizer state cleared for all 14 affected strategy types to purge corrupted Bayesian landscapes.

35. **HTF EMA Bar Warmup (V4.1.3)** - The executor's bar_limit calculation now accounts for HTF EMA warmup in MTF strategies. A strategy with `htf_ema_period=45` on 15m needs 45+ fifteen-minute bars = 675+ 1m bars. Previously, `bar_limit` was calculated solely from `base_timeframe`, which could give insufficient 15m bars (e.g., base_tf="5m" → bar_limit=500 → only ~33 15m bars for EMA(45)). Fixed: `bar_limit = max(base_limit, htf_ema_period * 3 * htf_minutes)`.

36. **Daily Live vs Backtest Evaluation (V4.1.3)** - `scripts/daily_live_vs_backtest.py` runs daily at 00:30 UTC via `ralph-live-eval.timer`. Checks all enabled live strategies for: signal/data alignment, HTF bar adequacy, R:R ratio vs breakeven, trade count and win rate, signal density comparison. Sends Telegram alerts on issues/warnings.

38. **INSTRUMENT_CONFIG Must Match DB Instruments (V5.1.4)** — `ApexPhaseSimulator.INSTRUMENT_CONFIG` in `engine/src/core/apex.py` is the authoritative source for tick_value, point_value, and fee during backtesting. If an active instrument is missing from this dict, the engine silently falls back to ES defaults (point_value=50) — causing wildly wrong P&L math (e.g., 2,000x error for currency futures). When adding new instruments to the DB, ALWAYS add them to INSTRUMENT_CONFIG too. `engine/src/apex.py` is dead code (nothing imports it) — only `core/apex.py` matters. Fixed 2026-04-08: added 6A, 6J, MBT; purged 60 corrupted optimizer states.

37. **Session Flatten Exit Pricing (V4.1.3)** - Session flatten now uses `strategy.instrument_id` (base) for IBKR bar lookup, NOT `live_instrument_id` (mini). IBKR subscribes to base instruments only — using mini returns empty bars, causing exit_price=0 and orphaned DB positions. IBKR bars are fetched AFTER the flatten+verification (3-9s fresher data), not before. A `_flatten_pending` set prevents `_check_fills()` from racing the session flatten code and using TP/SL computation (wrong for market-order flattens). The computed exit price sanity check threshold was widened from 20 to 50 ticks — bracket fills are exact but IBKR 1m bar close can drift 25+ ticks on volatile instruments.

39. **Independent Watchdog Heartbeat (V4.1.4)** - The executor heartbeat is now a SEPARATE asyncio task (`_watchdog_loop`) from the main trading loop. Previously, the heartbeat ran inside the main loop — if the loop froze (e.g., ib_async event loop deadlock after IBKR daily restart), the heartbeat froze too, giving no indication of the problem. The watchdog: (1) logs `executor_heartbeat` with `loop_age` every 30s regardless of main loop state, (2) touches IBKR bars to keep the event loop responsive, (3) if main loop hasn't iterated in 5 minutes, sends SIGKILL to self — systemd `Restart=on-failure` brings the process back in 30s. The main loop updates `_last_loop_iteration` timestamp each iteration so the watchdog can detect stalls.

40. **IBKR Bar Staleness Detection (V4.1.5)** - The `keepUpToDate=True` IBKR subscription can silently stop delivering bar updates. When this happens, the executor's in-memory bars go stale — no new signals are generated because strategies keep seeing the same data. The main loop and heartbeat continue normally, masking the issue. Fix: `IBKRFeed` now tracks `_last_bar_update` per instrument (monotonic timestamp). The watchdog checks every 30s for instruments with no update in 5 minutes via `get_stale_instruments()`. Stale instruments are automatically resubscribed via `resubscribe_instrument()` which cancels the old subscription and creates a fresh one. Logs `ibkr_stale_bars_detected` when triggered.

41. **Session Flatten Race Condition (V4.1.6)** - The flatten window is 1 minute (15:59-16:00 ET). Each flatten takes ~3s with verification. With 14+ strategies needing flattening, the sequential loop blows past 16:00 ET — `is_active()` and `should_flatten()` return False for remaining strategies, silently orphaning positions. Fix: (1) **Snapshot**: before the strategy loop, build `_strategies_to_flatten` set using current time. The flatten decision is then time-independent. (2) **Post-session sweep**: after the main loop, any strategy with `!is_active() && current_position != 0` gets flattened with full verification. Logs `session_flatten_snapshot` at decision time and `post_session_sweep_flattening` for catches.

42. **Mid-Session Restart Hardening (V4.1.7)** - Four fixes for backtest-to-live divergence after executor crashes mid-session: (1) **Daily P&L reconciliation**: same-day restarts now query `live_positions` for actual realized P&L instead of trusting stale DB `daily_pnl`. Prevents `global_daily_loss_limit` from blocking all 39 strategies. (2) **Signal warmup**: replays today's signal history through a position-state machine to determine what position each strategy SHOULD be in. Sets `warmup_position`/`warmup_entry_price` — does NOT place orders, but suppresses opposite-direction entries until the simulated position exits via TP/SL. (3) **Multi-bar signal lookback**: `generate_signal()` now checks last 3 bars (1m) or 2 bars (higher TF) instead of only `signals.iloc[-1]`. 5-minute staleness cap prevents acting on very old signals. (4) **Risk gate logging**: `risk_block_breakdown` log shows which gate (daily_loss_limit, global_daily_loss_limit, max_drawdown, position_limit) blocked each strategy. `startup_risk_state` log shows global P&L headroom on startup.

43. **Graceful IBKR Shutdown + CLOSE-WAIT Recovery (V4.1.8)** - After SIGKILL (watchdog or systemd timeout), TCP connections to IBKR Gateway linger as CLOSE-WAIT zombies. ~50 zombies saturate the gateway — new connections TCP-handshake but API-handshake times out indefinitely. V4.1.8 fixes: (1) **SIGTERM signal handler** via `loop.add_signal_handler()` triggers `_graceful_shutdown()` which calls `stop()` with 10s timeout for clean IBKR disconnect. (2) **Systemd hardening**: `KillMode=mixed`, `KillSignal=SIGTERM`, `TimeoutStopSec=15` — SIGTERM first, SIGKILL only after 15s. (3) **Pre-connect health check**: `IBKRFeed._check_gateway_health()` runs `ss -tn state close-wait` before connecting. If >= 10 zombies, `_restart_gateway()` auto-restarts the Docker container and waits 15s. (4) **Watchdog SIGTERM-first**: sends SIGTERM instead of immediate SIGKILL, with 12s fallback to SIGKILL.

44. **Contract Month `_QUARTERLY` Set Must Include All Quarterly Instruments (V4.1.8)** - `_QUARTERLY` in `engine/src/crosstrade/trading.py` determines which instruments use quarterly (Mar/Jun/Sep/Dec) vs monthly contract months. Missing instruments default to monthly logic — e.g., UB gets `05-26` instead of `06-26`, causing "Instrument not found" rejections. On 2026-04-09, UB, 6B, 6C were missing → 15 rejections in 30 minutes. When adding instruments to live trading, ALWAYS verify they're in `_QUARTERLY` (or `_BIMONTHLY`). Full quarterly list includes: ES, MES, NQ, MNQ, YM, MYM, RTY, M2K, UB, ZB, ZN, ZT, 6A, 6B, 6C, 6E, 6J, 6S, and their micros.

## Deployment

```bash
# Sync local to VPS (ALWAYS exclude .env — VPS has its own credentials)
rsync -avz --exclude 'node_modules' --exclude '.venv' --exclude '.next' --exclude '.git' \
  --exclude '__pycache__' --exclude '.env' \
  ~/live/ralph-trades-v3/ dora:~/live/ralph-trades-v3/

# Option A: Use deploy scripts (kill + restart individual services)
ssh dora "cd ~/live/ralph-trades-v3 && bash deploy-api.sh"
ssh dora "cd ~/live/ralph-trades-v3 && bash deploy-dashboard.sh"  # includes bun run build

# Option B: Use systemd (restart all three user-level services)
ssh dora "systemctl --user restart ralph-engine ralph-api ralph-dashboard"

# Live executor (SYSTEM-LEVEL — requires sudo, must be run manually on VPS)
# ssh dora then: sudo systemctl restart ralph-live
```

**V4.0 Scheduled Jobs:**
- `ralph-data-refresh.timer` — 23:00 UTC daily (Tradovate data fetch)
- `ralph-winner-reeval.timer` — 23:30 UTC daily (winner degradation check)
- `ralph-live-eval.timer` — 00:30 UTC daily (live vs backtest strategy evaluation)

45. **V4.1.9 Executor Improvements** — Four changes to reduce live trading divergence: (1) **Max entries per day** (`max_entries_per_day=10` default on `LiveStrategy`) — prevents churning strategies from excessive round-trips. Counter resets at daily risk reset. (2) **Close window** — no new entries within 30 min of session end. Reduces session flatten losses from late entries that never hit TP/SL. (3) **Session-aware stale bar suppression** — watchdog skips stale bar detection outside 8 AM - 6 PM ET. Eliminates noisy post-session resubscription loop. (4) **Daily IBKR bar export** — after session close when all positions flat, exports in-memory 1m bars to `engine/data/daily_bars/{YYYYMMDD}_{SYMBOL}.parquet` for next-day backtest verification.

46. **IBKR Backfill Fixed (V4.1.9)** — `scripts/ibkr_backfill.py` had two bugs causing ALL historical data requests to fail silently since creation: (1) 60s timeout too short for large requests, (2) single request for 365 days exceeds IBKR per-request limits. Fix: chunks into 20-day windows with 300s timeout each, resolves ContFuture to concrete Future for endDateTime pagination. Cache path: `engine/data/nt_exports/cache/{SYMBOL}_stitched.parquet`. Run: `python scripts/ibkr_backfill.py --days 90`.

47. **Deployment Gate (V4.1.9)** — `scripts/deploy-gate.sh` blocks deploys during RTH (09:00-16:30 ET Mon-Fri). Use `--force` for emergencies. Integrate: add `bash scripts/deploy-gate.sh || exit 1` to deploy scripts.

48. **Winner Revalidation Script** — `scripts/revalidate_winners.py` re-backtests all active winners against updated data. Modes: `--check` (report only), `--archive` (archive stale), `--live` (only live-enabled). Run after IBKR backfill to catch winners that don't hold up on recent data.

49. **Historical Data Was Stale Since Jan 29 (CRITICAL)** — All NinjaTrader CSV exports and parquet cache ended at 2026-01-29. The IBKR backfill cron ran weekly but always failed (bug #46). All 357,035 engine runs and 2,868 winners were optimized against data ending 10+ weeks ago. Live execution was unaffected (uses IBKR streaming bars). After fix, run backfill + revalidation to identify stale winners.

50. **Winner Score Tracking System (V4.1.9)** — Three-score degradation detection to distinguish overfit from regime change. Schema: `winners` table has `apex_potential_score` (original, never overwritten), `fresh_score` (all data), `forward_score` (out-of-sample from discovery forward), `recent_score` (last 30 days). Append-only `winner_score_history` table captures trajectory. Diagnostic: if original high and forward low → overfit; if original high and fresh low → regime change; if fresh high and recent low → recent regime shift. Weekly refresh via `ralph-winner-refresh.timer` (Monday 11:00 UTC). Manual run: `python scripts/refresh_winner_scores.py --live`. Dashboard `/live/strategies` shows Orig/Fresh/Fwd/30d columns with color coding (green ≥80% of orig, yellow ≥50%, red <50%). Score is a `min(100, (net_profit/max_drawdown) * 20)` proxy — NOT directly comparable to apex_potential_score but consistent for trajectory analysis.

51. **Data Freshness Monitoring (V4.1.9)** — `live-trading-check.sh` now verifies parquet cache mtime for every actively-traded instrument. Alert if any instrument data is > 10 days old or if `ibkr_backfill.log` hasn't shown "Backfill complete" in > 8 days. This catches Sunday IBKR backfill failures before they silently corrupt a week of discovery runs.

52. **Weekend Bulk Winner Refresh (V4.1.9, stale-only in V4.1.10)** — **Every Friday 22:00 UTC** (1 hour after futures market close), `ralph-weekend-refresh.timer` runs `weekend_winner_refresh.sh` which: (1) stops `ralph-engine`, (2) runs IBKR backfill, (3) runs `bulk_refresh_winners.py --all --workers 14`, (4) restarts engine via bash EXIT trap. **V4.1.10 — stale-only filter**: the script now accepts `--stale-days N` (default 1) and only refreshes winners where `fresh_score_at IS NULL OR fresh_score_at < NOW() - INTERVAL 'N days'`. Because the engine writes `fresh_score_at = created_at` at discovery time, a winner born in the last day is already fresh by construction and gets skipped. Pass `--stale-days 0` to force a full re-run (e.g. after schema or data changes that invalidate existing scores). **V4.1.10 — systemd env fix**: `ralph-weekend-refresh.service` and `ralph-winner-refresh.service` now declare `Environment=POSTGRES_HOST/PORT/USER/PASSWORD/DB` explicitly, matching `ralph-engine.service`. Previously they only had `EnvironmentFile=-/.../.env`, which silently didn't expose the POSTGRES_* vars to the Python process, causing `bulk_refresh_winners.py` to crash on `password authentication failed for user "ralph"` on 2026-04-11 (scheduled Friday run). If you add new env-dependent services, always use explicit `Environment=` directives, not just EnvironmentFile. EXIT trap guarantees engine restart even if script crashes. Monday 11:00 UTC live-only refresh (`ralph-winner-refresh.timer`) runs as backup insurance.

53. **Leaderboard Updated Column (V4.1.10 — replaces V4.1.9 Fresh column)** — Category leaderboard (`/leaderboard`) shows an `Updated` column rendering `w.fresh_score_at` as a relative-time string (e.g. `2h ago`, `3d ago`, `2w ago`). Color buckets by age: <24h green, <7d yellow, <30d amber, ≥30d red. Hover tooltip shows exact timestamp + the numeric `fresh_score` (when present) + 30d recent score as diagnostic context. Newly discovered winners are "fresh by construction" — the engine at `main.py:~1408` writes `fresh_score_at = created_at` right after inserting a Winner, because the backtest was already run against the current parquet cache. Never blank anymore. Helper: `dashboard/src/lib/relativeTime.ts` → `formatRelativeTime()`. API: `/api/categories` already returned `fresh_score_at` since V4.1.9, no API change needed. **Why this replaced the score-based Fresh column:** `fresh_score` uses a `(net_profit/max_drawdown)*20` proxy that isn't directly comparable to `apex_potential_score` (gotcha #50), so a leaderboard column showing the raw number mixed scales. The Updated column is pure recency — dates are honest, scores move to the detail view where they can be contextualized properly.

54. **IBKR Stuck-Reconnect Self-Healing (V4.1.10)** — On 2026-04-10 the executor was silently blind for 22 hours after the 09:00 UTC IBKR Gateway daily restart left clientId=10 wedged inside the gateway. Heartbeat was healthy, CLOSE-WAIT was 0, but every reconnect attempt got "Error 326 — clientId 10 already in use." 211 failed reconnects went undetected because (a) `live-trading-check.sh` had a silent bash bug in `BARS_LOADED` that fell through to "All systems OK" (44 false-OK Telegram reports during the outage), and (b) the error pattern only matched `ibkr_connection_refused`, not `ibkr_connection_timeout` or "clientId N already in use." Fixes: (1) **`IBKRFeed` self-heals** — `_consecutive_connect_failures` increments on each except branch. After `STUCK_RECONNECT_THRESHOLD=5` (~5 min at 60s reconnect delay), `connect()` calls `_restart_gateway()` (Docker container restart) and resets the counter. (2) **Maintenance window skip** — `_in_ibkr_maintenance_window()` returns True 23:45-00:15 ET; auto-restart is suppressed during IBKR's nightly housekeeping. (3) **Watchdog Telegram alerts** — `_notify_ibkr_stuck()` and `_notify_ibkr_recovered()` page once per stuck episode, deduped via `_ibkr_alert_sent`. **Known gap:** alerts do not fire on first-startup connect failures (`_last_successful_connect` is None until the first successful `_qualify_and_subscribe()`). Self-healing still works in that case. (4) **`live-trading-check.sh` hardening** — sanitize `BARS_LOADED`, broaden grep to all three failure modes, add stuck-reconnect age detector with 2h threshold and same maintenance-window skip. **Verified in production 2026-04-10 20:11:09→20:13:43**: full recovery in ~2 minutes, zero manual intervention.

55. **NEVER name a local variable `signal` inside `executor.py:run()` (V4.1.10)** — `engine/src/live/executor.py` does `import signal` at the top to register SIGTERM/SIGINT handlers (V4.1.8 graceful shutdown) at the start of `run()`. Python binds names lexically per function, so any local assignment to `signal` anywhere in `run()` makes Python treat **every** `signal.SIGTERM` / `signal.SIGKILL` reference in that function as an unbound local — `UnboundLocalError: cannot access local variable 'signal' where it is not associated with a value` at process startup, before reaching the main loop. The V4.1.9 staged code introduced `signal = await self.generate_signal(strategy)` and was un-deployable until renamed to `trade_signal` on 2026-04-10. The bug stayed hidden because the running executor was on V4.1.7 (no signal handler) — it was only triggered when V4.1.10 was deployed. **Rule: in `run()`, the signal-generation result variable MUST be `trade_signal` or any name other than `signal`.** A warning comment is in the code at the assignment site. The same rule applies to any other method in this file that imports/uses the stdlib `signal` module — currently `_watchdog_loop` uses `signal.SIGTERM` in its watchdog kill path.

56. **Prop Farm Tracking (V4.1.11)** — `prop_farm_accounts`, `prop_farm_payouts`, `prop_farm_decisions` tables track multi-firm prop farming portfolio. Dashboard at `/prop-farm`. API: `/api/prop-farm/*` (9 endpoints). Sim account naming: `SimCT-{Firm}-N` (NinjaTrader forces `Sim` prefix). Each prop farm account maps to a `sim_accounts` row + `live_strategies` row + `prop_farm_accounts` row.

57. **Multi-Firm Scoring (V4.1.11)** — `winner_firm_scores` table stores per-winner, per-firm eval/PA scores. `engine/src/core/firm_configs.py` defines `FirmConfig` (extends `ApexAccountConfig`) with Tradeify, Bulenox, MFFU rules. Key difference: Tradeify has 40% eval consistency rule that drops orb strategies from 90%+ to <10% eval pass. Batch scoring: `scripts/score_winners_for_firms.py --top 100`. Dashboard: firm selector on Leaderboard (both Categories and Individual views), firm scores on Explorer detail page. API: `/api/categories/firm/:firm`, `/api/winners/:id/firm-scores`, `/api/prop-farm/candidates?firm=X`.

58. **Tradeify Select Rules (V4.1.11)** — 50K: profit_target=$3K, trailing_drawdown=$2K (EOD, not intraday), 40% eval consistency rule, 4 standard / 40 micro contracts, no min trading days (but consistency forces 3+), unlimited eval time. Funded (Flex path): NO consistency rule, locked drawdown (stops trailing once balance > start+$100), progressive scaling, 90/10 split from dollar one, $0 activation fee. CRITICAL: Cannot trade mini AND micro of same instrument simultaneously.

59. **Contract Size 0.2 = 2 Micro Contracts** — Ralph's `contract_size` field uses fractions: 0.1 = 1 micro, 0.2 = 2 micros, 0.5 = 5 micros, 1.0 = 1 standard. Tradeify 50K allows 40 micros (= contract_size 4.0 in micro terms). When deploying to NinjaTrader, use the micro instrument (MCL, MES, MNQ, MYM, M2K) with the corresponding quantity.

60. **`tradovate_account_id` is `str`, Not `int` (V4.1.11)** — `LiveStrategy.tradovate_account_id` was changed from `int` to `str` after adding Tradeify sim account `SimCT-Tradeify-1` with string ID `TDFYSL50386091176`. The old `int()` cast at strategy loading crashed on this string, silently blocking 28 of 34 strategies from loading (only the 6 strategies loaded before the error remained active). The executor heartbeat showed `strategies=6` but the health check didn't detect the mismatch. When adding new sim accounts with non-numeric `tradovate_account_id` values, no code changes are needed — the field is now `str` throughout.

61. **`SessionConfig` Field is `end_time`, Not `session_end` (V4.1.12 — FIXED)** — `SessionConfig` dataclass in `engine/src/live/session.py` uses `start_time`/`end_time` fields, NOT `session_start`/`session_end`. The V4.1.9 close-window code at `executor.py:2187` referenced `strategy.session.session_end` which threw `AttributeError` on every main loop iteration — a crash-loop of 730+ errors at 1/sec. The watchdog heartbeat was unaffected (independent asyncio task), so the process appeared healthy. Health check and PreMarketCheck both passed. Fixed: `session_end` → `end_time`. **When accessing SessionConfig fields, always use `start_time`/`end_time`, never `session_start`/`session_end`.**

62. **Tradeify Live Strategy (V4.1.12)** — Strategy 54: Vortex Giant (ORB RTY→M2K x2) on `SimCT-Tradeify-1`. Winner `26be3393`. TP=91/SL=16 ticks, range_period=13, 5m base. 88% Tradeify eval pass rate, 11.5d avg. Tradeify's 40% consistency rule kills high-frequency/big-TP strategies (e.g., ORB RTY at full contract = 4.1% pass). Always check `winner_firm_scores` for Tradeify-specific pass rates before deploying — Apex scores are NOT comparable due to consistency rule.

63. **CrossTrade Account Names Must Exactly Match NinjaTrader** — The executor sends `broker_account_name` in CrossTrade webhook orders. If the name doesn't exist in NinjaTrader, orders are rejected with "Account not found." NinjaTrader forces a `Sim` prefix on sim accounts — if you name one `SimCT-Tradeify-1`, NinjaTrader may create `SimSimCT-Tradeify-1`. Always verify the actual account name in CrossTrade `/accounts` API matches `sim_accounts.name` in the DB. PreMarketCheck Step 2.5i now validates this.

64. **Signal-Bar Deduplication (V4.1.12)** — The executor now tracks `_last_entry_bar_time` per strategy. After a trade exits (TP/SL), the executor skips the same signal bar on subsequent iterations. Previously, strategies with tight SL (e.g., CL sl_ticks=6 = $0.06) would exit in 9 seconds and re-enter 4x on the same signal bar within 90 seconds — the backtester only takes one trade per signal bar. The dedup field resets on daily reset and session flatten.

65. **Trade Cooldown Matches Base Timeframe (V4.1.12)** — The post-trade cooldown was hardcoded at 15 seconds. Now it matches the strategy's base_timeframe: 60s for 1m, 300s for 5m, 900s for 15m/30m/60m. This prevents the executor from re-signaling within the same bar window where the previous trade occurred, matching backtester behavior.

66. **Daily Bar Export Now Saves Full IBKR Buffer (V4.1.12)** — The daily bar export previously filtered bars by `bars.index.date == today_utc`, which dropped bars when the IBKR index timezone didn't match UTC. Now exports the full 2000-bar buffer without date filtering. Analysis tools handle date filtering downstream.

67. **Post-Session Fill Gate in `_check_fills_crosstrade` (V4.1.13)** — `_check_fills_crosstrade()` had no session gate on its pending-order fill detection path. Orders placed near session close (e.g., 15:59 ET) could still be in `_pending_orders` when the fill check ran after 16:00 ET. Two failure modes: (1) `ct_entry_fill_detected` — CrossTrade shows a real position → executor created a DB `live_positions` record with `current_position` never set in memory, so the post-session sweep missed it and the position lingered open in DB. (2) `ct_fill_assumed` — 60s elapsed with no CT fill → executor invented a phantom trade. Fix: if `strategy.session and not strategy.session.is_active()`, check if a real CT position exists: if yes, immediately flatten it on NinjaTrader; if no, discard the pending order. New log events: `post_session_fill_detected_flattening`, `post_session_pending_order_discarded`. **Also:** Added `Environment=PYTHONUNBUFFERED=1` to `/etc/systemd/system/ralph-live.service` — Python's stdout was block-buffered when piped to the log file, causing the last log lines of a session to be held in the buffer (visible via `lsof SIZE/OFF` mismatch). Now every log line flushes immediately.

68. **ORB Strategy Fires All Day, Not Just at Open** — `orb` strategies named "Opening Range Breakout" use `range_period × base_timeframe` to establish the opening range bias, but entries continue throughout the full session. Strategy 54 (orb RTY, range_period=13 × 5m = 65-min range) fires ~25 trades/day in backtest. The name is misleading — it's "range-bias trend following." When auditing ORB live execution, do not expect entries to cluster near the open; all-day entries are by design. Verify the win rate and R:R are consistent with backtest (35.5% win rate + 5.7:1 R:R for s54).

## Documentation Index

| Document | Purpose |
|----------|---------|
| [AGENTS.md](AGENTS.md) | **Start here** - Full context for AI agents |
| [docs/INDEX.md](docs/INDEX.md) | Documentation navigation hub |
| [docs/EXTENDING.md](docs/EXTENDING.md) | Adding strategies (single-TF, multi-TF) |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | Operations playbook |
| [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md) | Bug tracker with fixes |
| [docs/DATABASE_REFERENCE.md](docs/DATABASE_REFERENCE.md) | Schema reference |
| [docs/prop-farming/](docs/prop-farming/) | Prop farming plan, firm comparison, PA data, dashboard spec |
