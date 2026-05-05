# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Quick Start

**Read [AGENTS.md](AGENTS.md) first** - It's the authoritative entry point with complete context on V5.1 features, architecture, and common tasks.

**Multi-agent repo — pre-flight worktree check.** Before any branch op (`checkout -b`, `reset --hard`, `rebase`, `branch -d`), run `git branch -a | grep -E 'worktree-agent-|isolation/' | head`. If matches exist, branch a worktree off `origin/main` (`git worktree add ../$(basename $PWD)-issue<N> -b <type>/<N>-<desc> origin/main`) before mutating refs. Full rules: [docs/GIT_WORKFLOW.md](docs/GIT_WORKFLOW.md).

**Verifying dashboard changes against real VPS data — use the render-proof pattern.** Pages hang through `ssh -L` tunnels because they fan out to many slow endpoints. Curl the endpoint via the dashboard proxy, write a static HTML that renders the JSON, screenshot. Procedure: [docs/VPS_VERIFICATION.md](docs/VPS_VERIFICATION.md).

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
2. **API** - Routes split per-feature under `api/src/routes/*.ts` (PR #78, issue #30). Bootstrap in `api/src/index.ts` mounts each router. Bearer auth in `api/src/middleware/auth.ts`. Reads from PostgreSQL, returns JSON.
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
| `api/src/index.ts` | Bootstrap (60 lines): CORS, logger, router mounts |
| `api/src/middleware/auth.ts` | Bearer-auth middleware (mutating routers attach it; read-only ones skip it) |
| `api/src/routes/engine.ts` | `/api/engine/*`, `/api/stats*`, `/api/refinement/*` (mutations: bearer-auth) |
| `api/src/routes/winners.ts` | `/api/winners/*`, `/api/apex/*`, `/api/export/*`, `/api/performance/*` |
| `api/src/routes/leaderboard.ts` | `/api/leaderboard/*`, `/api/categories/*` |
| `api/src/routes/live.ts` | `/api/live/*` (mutations: bearer-auth) |
| `api/src/routes/prop-farm.ts` | `/api/prop-farm/*` (mutations: bearer-auth) |
| `api/src/routes/learning.ts` | `/api/learning/*` |
| `api/src/routes/health.ts` | `/api/health/*`, `/api/notifications/subscribe` |
| `api/src/routes/risk.ts` | `/api/risk/*`, `/api/firm-score/*` |
| `api/src/routes/scaling.ts` | `/api/scaling/*` |
| `api/src/routes/home.ts` | `/api/home/today` |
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

1. **DB Schema Sync** - After any `parameter_schema` change: `TRUNCATE optimizer_state; systemctl --user restart ralph-engine`

2. **System vs User Systemd** - System-level `ralph-engine.service` is DISABLED. Always `systemctl --user`. If 30+ processes: `sudo systemctl status ralph-engine`

3. **Engine Logs via Journal** - `ralph-engine.service` uses `StandardOutput=journal`. Use `journalctl --user -u ralph-engine -f`. Old `engine.log` no longer exists — do not recreate it.

4. **Config Caching** - Workers cache settings at startup. `.env` or `config.py` changes require FULL restart.

5. **Atomic Restart + Zombie Prevention (V4.1.14)** - `&&` chaining fails on engine stop timeout. Always use separate SSH commands: `ssh dora 'systemctl --user stop ralph-engine'` then `ssh dora 'systemctl --user start ralph-engine'`. The engine service calls `scripts/cleanup-stray-coordinators.sh` via `ExecStartPre` to kill any escaped coordinator processes before starting. **NEVER put `pkill -f "src.coordinator"` inline in an ExecStartPre bash wrapper** — the wrapper's own cmdline contains that literal string, so `pkill -f` matches it and SIGTERMs its own parent → crash loop. 2026-04-17 incident hit this for 83+ restart attempts. The cleanup script is invoked by path so the pattern never appears in the shell's argv. **Never use `restart_all.sh` for the engine** — it starts processes outside systemd's cgroup. Service also has `KillMode=control-group` + `TimeoutStopSec=120`.

6. **rsync .env** - ALWAYS `--exclude '.env'`. VPS has production credentials that differ from local.

7. **Dashboard Rebuilds** - Changes invisible until `bun run build` on VPS + restart. `bun` not in PATH for non-interactive SSH — prefix with `export PATH=$HOME/.bun/bin:$PATH`.

8. **Live Executor is System-Level** - `ralph-live.service` requires `sudo systemctl` (NOT `--user`). Check status: `ps aux | grep src.live` and `journalctl -u ralph-live -f` (V4.1.14: switched from file-append to journal). The old `live-executor.log` file is no longer being written by the service — do not rely on it. File-append mode caused a silent failure mode where an external file replacement orphaned the process's stdout FD (pointed to deleted inode), hiding 4+ hours of execution diagnostics.

9. **Score Fields (V5.1)** - Dual-mode: eval uses `score_for_eval()` (pass_rate × speed), PA uses `score_for_pa()` (survival_rate × avg_extraction). `optimization_score` stores mode-specific score. `optimization_mode` on `runs`, `winner_mode` on `winners`. V5.1 stats: `run_timestamp >= '2026-03-15 13:46:00'`. 50K accounts.

10. **Dual-Mode Engine (V5.1)** - Two independent loops: eval workers (default 5) and PA workers (default 7) with separate TS bandits and Bayesian optimizers. `mode.json` controls allocation. Dashboard WorkerControl adjusts live.

11. **Self-Maintaining Engine (V5.1.3)** - Coordinator auto-scales workers by cgroup memory (shed >80%, add <60% sustained 5 checks), cleans empty `optimizer_state` rows every 10 min, limits unfreezing to 50 per restart (`BayesianParamOptimizer._unfreeze_count`). MemoryMax=28GB.

12. **Mode-Filtering is Critical (V5.1)** - EVERY DB query touching runs/bandits/optimizer_state MUST filter by `optimization_mode`/`mode`. Missing filter on `check_duplicate()` caused PA workers to loop forever. Missing filter on `count_trials()` broke exploration floors.

13. **IBKR Data Backfill** - 7 instruments (ZS, ZL, ZW, ZC, ZM, MET, 6S) have no data — disabled until IBKR backfill. Systemd timer: `ralph-sunday-ibkr-backfill.timer` (Sun 22:30 UTC, `Persistent=true`). Enable on VPS: `systemctl --user enable --now ralph-sunday-ibkr-backfill.timer`. Manual: `python3 scripts/ibkr_backfill.py --instruments ZS,ZL --wait-for-gateway`. Check cache health (no IB Gateway required): `python3 scripts/refresh_parquet_cache.py`.

14. **NG Contract Size** - MNG (Micro Natural Gas) is NOT available on Tradovate for Apex. NG only explores `[1.0, 2.0]`. All other micros (MES, MNQ, MYM, M2K, MCL) ARE available.

15. **Category Leaderboard Scoring** - Category views use `optimization_score` (not `apex_potential_score`). `category_leaderboard` excludes `archived` AND `winner_mode IS NULL`. Refinement selection uses `optimization_score` for both modes.

16. **Faithful Execution Rules (V4.0.6+)** - Three non-negotiables when adding/modifying live strategies: (1) MTF strategies receive `{"1m": df, "Xm": df_htf}` dict, not bare DataFrame. (2) Entries only when `current_position == 0` (flat gate). (3) CrossTrade TP/SL in ticks natively; Tradovate needs `tp_points = tp_ticks * tick_size`.

17. **CrossTrade Integration (V4.1)** - Webhook: semicolon-delimited `key=value` pairs (NOT JSON). Instrument format: `{BASE} {MM-YY}` (e.g., `MES 06-26`). Config: `CROSSTRADE_SECRET_KEY`, `CROSSTRADE_WEBHOOK_URL`, `RALPH_LIVE_BROKER=crosstrade`. 5 sim accounts: SimRalph-1 through SimRalph-5. SimRalph-1 copy-trades to APEX PA.

18. **Executor Hot-Reload (V4.1)** - Executor polls DB every 60s for strategy changes. After enabling a strategy via dashboard, wait up to 60s for pickup.

19. **Exit Price IBKR Bar Lookup (V4.1)** — ALWAYS use `strategy.instrument_id` (e.g., `ES.v.0`) for IBKR bar lookup, NOT `live_instrument_id` (e.g., `MES.v.0`). IBKR subscribes to base instruments only. Using mini → empty bars → exit_price=0 → P&L never recorded. Applies to `_update_position_prices()` too.

20. **Monthly Contract Roll (V4.1)** - Quarterly (ES/NQ/YM/RTY): roll after 14th of delivery month. Monthly (NG/CL/HG/PL): contract expires ~25th of the month BEFORE delivery — roll after 25th of prior month.

21. **Base Timeframe Resampling + Bar Limits (V4.1.1/V4.1.3)** - For single-TF strategies with `base_timeframe != "1m"`, executor resamples 1m bars. Bar limit: `max(500, 100 * tf_minutes)`. HTF EMA warmup override: `bar_limit = max(base_limit, htf_ema_period * 3 * htf_minutes)`.

22. **CrossTrade REST API Filtering** - `/positions?account=X` and `/orders?account=X` params are BROKEN — return all data. Filter client-side by `account` field. `/executions` returns 404. `cancelallorders` webhook is global — cancels ALL orders on ALL accounts.

23. **NinjaTrader Sim Data Subscriptions** - Sim accounts need open chart or Market Analyzer per instrument. Without it: "Market data unavailable." NG especially prone to dropping subscription.

24. **Strategy Detail Page** - Stats use `live_positions` (not `live_orders`). PostgreSQL DECIMAL values arrive as strings — always `Number()` or `parseFloat()` before `.toFixed()`. Positions before 2026-03-25 excluded (pre-V4.0.6 TP/SL bug data).

25. **Executor Restart via SSH** - `ssh dora 'sudo systemctl restart ralph-live'` works passwordlessly (restart-only sudoers rule). No password needed. `status` and `journalctl` still require a tty — pipe sudo only works for restart/stop/start.

26. **Disabled Instruments Must Be `active=false` in DB** - `UPDATE instruments SET active = false WHERE id IN ('ZS','ZL','ZW','ZC','ZM','MET','6S');` Missing-data blacklist is in-memory (lost on restart) — `active=true` wastes cycles until blacklist rebuilds.

27. **Health Check + Data Freshness** - `scripts/live-trading-check.sh`: CrossTrade API connectivity, NinjaTrader data rejection patterns, IBKR bar staleness per instrument (alert if >3 days old or backfill >3 days stale), stuck-reconnect detection (2h threshold). Runs every 30 min Mon-Fri + Sunday evening. `health-check.sh` (daily 12:00 UTC) also checks parquet cache staleness: alert on any of 38 `*_stitched.parquet` files >3 days old (SIL removed 2026-05-02, issue #140). Note: `ibkr_backfill.py`'s own post-run check only alerts on instruments in `INSTRUMENT_MAP`; health-check.sh globs all files, so delete orphaned parquets from VPS when removing instruments. Standalone diagnosis: `python3 scripts/refresh_parquet_cache.py` (no IB Gateway needed).

28. **Computed Exit Prices (V4.1.2 / V4.1.14)** - CrossTrade `/executions` returns 404. Executor computes exit from `entry ± (tp/sl_ticks × tick_size)`, uses IBKR bar direction to determine TP vs SL. If >50 ticks from IBKR close, falls back to IBKR close — **UNLESS** `|ibkr_close - entry| > max(tp_ticks, sl_ticks) × 10` ticks (V4.1.14), in which case the IBKR bar is treated as stale/bogus and the computed TP/SL is used instead. This prevents phantom P&L from a single bad IBKR bar (root cause of the 2026-04-17 Alpha Monk $5170 phantom — IBKR returned 80.2 on CL while market was at 83.27, fallback wrote $5170 into DB).

29. **Session Flatten: Snapshot + Sweep (V4.1.6)** - Executor builds `_strategies_to_flatten` snapshot before the loop (time-independent). Post-session sweep catches any `!is_active() && current_position != 0`. After flatten, verifies closed (3s, retries 3×, Telegram alert if still open).

30. **Failure Handling (V4.1.2)** - 3 consecutive rejections → 30-min cooldown. Daily rejection counter alerts at 10+/strategy. Gradual recovery: 60s extra cooldown before resuming.

31. **Daily Live vs Backtest Evaluation** - `scripts/daily_live_vs_backtest.py` runs 00:30 UTC via `ralph-live-eval.timer`. Checks signal alignment, HTF bars, R:R, trade count/win rate.

32. **INSTRUMENT_CONFIG Must Match DB Instruments** — `ApexPhaseSimulator.INSTRUMENT_CONFIG` in `engine/src/core/apex.py` is authoritative for tick_value/point_value/fee. Missing instruments silently fall back to ES defaults (50 vs 100K for currency futures = 2,000x P&L error). When adding instruments to DB, ALWAYS add to `INSTRUMENT_CONFIG` too. `engine/src/apex.py` is dead code — only `core/apex.py` matters.

33. **Mid-Session Restart Hardening (V4.1.7)** - On restart: (1) queries `live_positions` for actual daily P&L (not stale `daily_pnl`), (2) replays signal history to determine warmup position, (3) checks last 3 bars for signals, (4) `risk_block_breakdown` log shows which gate blocked each strategy.

34. **Graceful IBKR Shutdown + CLOSE-WAIT Recovery (V4.1.8)** - SIGTERM handler calls `_graceful_shutdown()` for clean IBKR disconnect. Systemd: `KillMode=mixed`, `TimeoutStopSec=15`. Pre-connect: detects CLOSE-WAIT zombies (≥10 → auto-restart Docker gateway).

35. **Contract Month `_QUARTERLY` Set Must Include All Quarterly Instruments** — `_QUARTERLY` in `engine/src/crosstrade/trading.py`. Missing instruments get wrong month → "Instrument not found" rejections. When adding instruments to live trading, ALWAYS verify they're in `_QUARTERLY` or `_BIMONTHLY`. Full quarterly list: ES, MES, NQ, MNQ, YM, MYM, RTY, M2K, UB, ZB, ZN, ZT, 6A, 6B, 6C, 6E, 6J, 6S, and their micros.

36. **Watchdog + Bar Staleness (V4.1.4/V4.1.5)** - Watchdog is a SEPARATE `_watchdog_loop()` asyncio task. Logs `executor_heartbeat` every 30s. If loop stalled >5 min: SIGTERM then SIGKILL. Also auto-resubscribes IBKR instruments with no bar update in 5 min (session-aware: 8 AM–6 PM ET only).

37. **V4.1.9 Executor Behavior** — Max 10 entries/day per strategy. No new entries within 30 min of session end. Daily IBKR bar export to `engine/data/daily_bars/{YYYYMMDD}_{SYMBOL}.parquet` after session close.

38. **Deployment Gate** — `scripts/deploy-gate.sh` blocks deploys during RTH (09:00-16:30 ET Mon-Fri). Use `--force` for emergencies.

39. **Winner Revalidation** — `scripts/revalidate_winners.py --check --live` re-backtests active winners. Run after IBKR backfill to catch stale winners.

40. **Winner Score Tracking (V4.1.9)** — Four scores: `apex_potential_score` (original, never overwritten), `fresh_score`, `forward_score`, `recent_score` (30d). Score is `min(100, (net_profit/max_drawdown)*20)` — NOT comparable to `apex_potential_score`. Weekly refresh via `ralph-winner-refresh.timer` (Monday 11:00 UTC).

41. **Weekend Bulk Refresh (V4.1.14 timeouts)** — Every Friday 22:00 UTC: stops engine, IBKR backfill (`timeout 21600` = 6h), `bulk_refresh_winners.py --stale-days 1` (`timeout 36000` = 10h), restarts engine via EXIT trap. Service `TimeoutStartSec=43200` (12h). Earlier 6h service timeout + 4h/5h internal timeouts were too tight — hit mid-refresh on 2026-04-17. Bulk refresh partitions by instrument (one worker per instrument); big-winner instruments (NG 517, 6J 414) can still hit the 10h cap — daily `ralph-winner-reeval.timer` covers stragglers. Services must use explicit `Environment=POSTGRES_HOST/PORT/USER/PASSWORD/DB` directives — EnvironmentFile alone silently fails to expose DB vars.

42. **IBKR Stuck-Reconnect Self-Healing (V4.1.10)** — After `STUCK_RECONNECT_THRESHOLD=5` failures (~5 min), `connect()` auto-restarts Docker gateway and resets counter. Suppressed during maintenance window (23:45-00:15 ET). One-time Telegram alert per stuck episode.

43. **NEVER name variable `signal` inside `executor.py:run()` (V4.1.10)** — `import signal` is at module top for SIGTERM handler. ANY local `signal =` in `run()` shadows the stdlib module → `UnboundLocalError` at startup on every `signal.SIGTERM` reference. **Result variable MUST be `trade_signal`**. Warning comment is in the code.

44. **Prop Farm Tracking (V4.1.11)** — Tables: `prop_farm_accounts`, `prop_farm_payouts`, `prop_farm_decisions`. Dashboard: `/prop-farm`. Sim naming: `SimCT-{Firm}-N` (NinjaTrader forces `Sim` prefix). Each account maps to `sim_accounts` + `live_strategies` + `prop_farm_accounts` rows.

45. **Multi-Firm Scoring (V4.1.11)** — `winner_firm_scores` per-winner per-firm. `engine/src/core/firm_configs.py` defines `FirmConfig`. Tradeify's 40% consistency rule drops orb strategies from 90%+ to <10% eval pass. Batch scoring: `scripts/score_winners_for_firms.py --top 100`. Always check `winner_firm_scores` before deploying to non-Apex firms — Apex scores are NOT comparable.

46. **Tradeify Select Rules (V4.1.11)** — 50K: $3K profit target, $2K trailing drawdown (EOD), 40% consistency rule, 4 standard / 40 micro contracts. Funded Flex: NO consistency rule, locked drawdown, 90/10 split from dollar one. CRITICAL: Cannot trade mini AND micro of same instrument simultaneously.

47. **Contract Size 0.2 = 2 Micro Contracts** — `contract_size` fractions: 0.1=1 micro, 0.2=2 micros, 1.0=1 standard. Use the micro instrument in NinjaTrader with the corresponding quantity.

48. **`SessionConfig` Field is `end_time`, Not `session_end`** — Dataclass uses `start_time`/`end_time`. Never use `session_start`/`session_end` — they don't exist → AttributeError crash-loop that's invisible to the watchdog heartbeat.

49. **Active Tradeify Strategies** — s54: Vortex Giant (ORB RTY→M2K x2) on `SimCT-Tradeify-1`, 88% pass, 11.5d avg. s55: Donchian MNQ on `SimCT-Tradeify-2`, 92% pass, 11d avg. Always check `winner_firm_scores` before deploying.

50. **CrossTrade Account Names Must Exactly Match NinjaTrader** — NinjaTrader may add double `Sim` prefix. Always verify via CrossTrade `/accounts` API before assuming names match DB.

51. **Signal-Bar Dedup + Trade Cooldown (V4.1.12)** — Executor tracks `_last_entry_bar_time` per strategy — skips same bar after trade exit (matches backtester's one-trade-per-bar). Post-trade cooldown matches base_timeframe: 60s for 1m, 300s for 5m, 900s for 15m+.

52. **Post-Session Fill Gate (V4.1.13)** — `_check_fills_crosstrade()` gates pending orders after session end: real CT fills → immediately flatten; no CT fill → discard pending order. `PYTHONUNBUFFERED=1` in `/etc/systemd/system/ralph-live.service` ensures immediate log flush.

53. **ORB Strategy Fires All Day** — `orb` entries continue throughout the full session (not just at open). `range_period × base_timeframe` establishes bias only. s54 fires ~25 trades/day. Verify win rate + R:R vs backtest, not entry timing.

54. **pgrep gate before `systemctl --user restart ralph-dashboard`** — A restart while a parallel `bun run build` / `next build` is rewriting `dashboard/.next/` will pick up an in-progress build (no `BUILD_ID`), and Next.js crashloops via systemd's `Restart=always`. The hazard is not just two builds racing; it's a service restart catching an in-flight build. Always pre-flight: `ssh dora 'pgrep -f "bun run build|next build"'` — if anything matches, wait. Same gate applies before any manual `bun run build`. 2026-04-27 #19 crashlooped 50× via build race; #32 crashlooped 9× via restart-during-build (~7 min degraded). API restarts are always safe (Bun runs TS at runtime, no `.next/` involvement).

55. **`pgrep -f PATTERN` self-matches its own argv inside polling loops** — When using `Bash run_in_background` to wait on a process exit via `until ssh dora 'pgrep -f "X" > /dev/null'`, the polling command's zsh `-c` wrapper carries `"X"` in its argv (inside the grep filter) → pgrep always finds itself → loop never exits. Same family as `pkill -f "src.coordinator"` self-killing in ExecStartPre wrappers (gotcha #5). **Capture the PID first**, then poll with `kill -0 $PID 2>/dev/null` — exits cleanly when the process is gone, doesn't match anything else. Or use `pgrep -fx EXACT_CMD` with a pattern narrow enough to exclude any plausible diagnostic command.

56. **Dashboard build hits "ESLint 6.4.0" → use `--no-lint`** — `bun run build` (or `next build`) on the dashboard fails post-compile with `error - Your project has an older version of ESLint installed (6.4.0). Please upgrade to ESLint version 7 or above`, despite `dashboard/package.json` declaring `eslint@^8.57.0`. Transitive dep is finding ESLint 6 first. Compilation succeeds; only the lint pass fails — but it blocks BUILD_ID write, leaving `.next/` half-built. **Workaround:** `./node_modules/.bin/next build --no-lint`. **Permanent fix (TODO):** add `eslint: { ignoreDuringBuilds: true }` to `dashboard/next.config.js`, or `bun pm ls | grep eslint` to find and pin the offending dep. Hit during the 2026-04-27/28 PR cleanup session — every dashboard build needed `--no-lint`.

57. **ssh-launched dora builds via `nohup` + captured PID, never `Bash run_in_background`** — The harness auto-backgrounds `Bash` calls when stdout exceeds 15.1KB. The local bash exits, the SSH connection closes, but the bun child on dora keeps running because SSH's server-side bash doesn't propagate SIGHUP. Starting a second build → race for `dashboard/.next/`, neither produces BUILD_ID, ~10 min wasted. **Always:** `nohup ./node_modules/.bin/next build --no-lint > /tmp/build.log 2>&1 & echo "PID: $!"`. Capture PID. Wait with `Monitor` `until ! ssh dora "kill -0 $PID 2>/dev/null"; do sleep 30; done` — survives SSH disconnects, exits cleanly on bun exit.

58. **Router Split (PR #78 / issue #30)** — API endpoints live in `api/src/routes/{engine,winners,leaderboard,live,prop-farm,learning,health,risk,scaling,home}.ts`. `api/src/index.ts` is a 60-line bootstrap that mounts each router at `/`. Bearer-auth middleware is at `api/src/middleware/auth.ts` and is attached per-router (mutating routers carry it; read-only routers skip it). When **adding** an endpoint: pick the right router file, follow the `router.get(...)`/`router.post(...)` pattern, attach `authMiddleware` if it's a mutation. Don't put endpoints in `index.ts` — they belong in routers.

59. **Fast-Poll Entry Fill Detection (V4.1.15 / issue #84)** — `_fast_poll_after_send()` in `executor.py` fires at T+1.0, T+2.5, T+4.0 seconds after every bracket send. Catches entry+SL trades that open and close inside the 5s `_check_fills_crosstrade` poll window (the "race-miss" class). Verified 2026-04-28: all 12 sid=80 fills detected at 1.5–1.8s; 5.1s-hold trade fully recorded. Before fix: 8.4–18% of NT executions were never written to DB. After fix: 0% race-miss (fill lag ≤2s). **`live_orders.order_type` and `.status` use Title Case** (`'Bracket'`, `'Filled'`, `'Cancelled'`) — always match case in SQL or use `ILIKE`.

60. **Daily Bar Export Completeness Check + Gap Fill (V4.1.17 / issue #83)** — `_export_daily_bars_per_instrument()` (now async) checks `last_bar_time >= session_end - 5min` before writing parquet. If short: calls `IBKRFeed.fetch_gap_bars()` — a one-shot `keepUpToDate=False` reqHistoricalDataAsync for just the gap window — merges into in-memory buffer, then writes. Fires `daily_bar_export_short` log + Telegram alert if still short after fill attempt. Partial parquet is always written (partial > nothing). Watchdog stale-bar check extended 16→17 ET to cover full CME session before maintenance window. Root cause of 2026-04-28 truncation: IBKR `keepUpToDate` subscription dropped at 09:00 ET; export at session close wrote whatever was in the frozen buffer.

61. **Discovery Data Source vs Databento Scoring — Two Separate Pipelines** — The engine uses two completely different data sources that are NOT interchangeable: (1) **Discovery bar data**: NT export `.txt` files in `engine/data/nt_exports/` stitched into `nt_exports/cache/*_stitched.parquet` by the DataLoader, supplemented by `scripts/ibkr_backfill.py` which fetches IBKR data and merges it into those same parquet caches. (2) **Scoring data**: Databento parquet files in `~/vault/Trading/data/cache/` (e.g. `ES.v.0.parquet`) used only by `bulk_refresh_winners.py` and `firm_score_worker.py` to compute `fresh_score` and `winner_firm_scores`. When someone says "Databento data," clarify which pipeline — discovery or scoring — before acting. The dashboard "Databento-era" cutoff (`2026-04-26 15:11 UTC`) is a SCORING boundary, not a discovery data boundary.

62. **Reset Learning State After Major Data Source Change** — `bandit_weights` and `optimizer_state` accumulate learning from every run. If a significant fraction of prior runs used contaminated/stale data (e.g., NT exports ended Jan 29, 2026, engine ran for ~10 weeks on that data), the TS bandits and Bayesian optimizers will be biased toward what "worked" on the bad dataset. Reset when: prior data source was stale for a significant period AND fresh data substantially changes market coverage. **How:** `PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c "TRUNCATE bandit_weights; TRUNCATE optimizer_state;"` then restart engine. The engine re-seeds Bayesian optimizers from existing `runs` rows (V5.1.2 fix), so it won't cold-start — it just won't carry a stale pickled model. Historical `runs` rows are preserved. Last reset: 2026-04-29 (all V5.1 runs prior to this date were on NT data ending 2026-01-29).

63. **Bar Export Pre-Session Guard (V4.1.18)** — `_export_daily_bars_per_instrument` gates on `datetime.utcnow() >= session_end_utc`, NOT just `not is_active()`. Pre-session, `is_active()` is False (session hasn't started yet), which would falsely trigger the export, detect a "gap" vs today's future session end, fire gap-fill, and burn the `_bars_exported_today` slot — causing the real post-session export to be skipped. The `now_utc >= session_end_utc` guard prevents all of this. Log `daily_bar_export_no_bars` when `get_bars()` returns empty; set `_bars_exported_today` before `continue` to prevent tight loop.

64. **Periodic Position Reconcile + Immediate Rejection Alert (V4.1.18)** — `_reconcile_positions()` now runs every 300 s during active session hours (CT-only, gate: `any(s.session.is_active())`). `_last_reconcile_check` is set to `monotonic()` in `run()` after the startup reconcile to defer the first periodic call by 5 min. Mismatch triggers `_notify_reconcile_mismatch()` Telegram alert, deduped per strategy via `_last_mismatch_alert_sent` (300 s cooldown). Entry-order rejection alert fires on 1st rejection (was: 10+).

65. **NT Recovery Exit-Fill Linking (V4.1.20 — issue #109)** — `_try_nt_execution_recovery` fires up to 120 s after the actual NT execution. The reconciler's 60 s match window can't bridge that gap, so exit fills get orphaned. Fix: after `_close_position`, query back the just-created position and directly set `matched_position_id` + `reconciled_at` on the exit NT execution row (`AND reconciled_at IS NULL` guard prevents double-update of already-orphaned rows). Also: `strategy.current_position = 0` + `_save_strategy_state` must be called after nt_recovery's `_close_position` — nt_recovery opens and closes in one shot but the fill-send path already incremented the counter, so without an explicit reset it stays non-zero and causes a spurious `ct_tp_sl_exit_detected` on the next poll cycle.

66. **Audit BT_DATA_STALE Threshold is 10 Minutes (V4.1.21 — issue #105)** — `post_market_audit.py`'s freshness check uses `_session_close - timedelta(minutes=10)` as the threshold, NOT strict `< session_close`. IBKR 1m bars are open-timestamped: the last bar for a 16:00 ET session close is the 15:59 bar (19:59 UTC), which always fails a strict `< 20:00 UTC` check. 10-minute tolerance aligns with the executor's 5-minute completeness threshold — any export the executor accepts (last bar ≥ 15:55 ET) will pass the audit. Files with last bar < 15:50 ET (pre-market, truncated) still correctly return BT_DATA_STALE.

67. **NT Reconciler `instr_like` Must Use `base_symbol()`, NOT `normalize_instrument()` (V4.1.22 — issue #110)** — The reconciler (`services/nt-webhook/reconciler.py`) uses `base_symbol(instrument) + "%"` for `instr_like` comparisons against `live_orders.contract_symbol` and `live_positions.contract_symbol`. These DB columns store the executor's translated micro instrument (e.g., `"MES.v.0"`, `"MES"`) — NOT the strategy's standard instrument (`"ES"`). Using `normalize_instrument()` (which maps "MES"→"ES") produces `LIKE 'ES%'`, which always fails for micro-instrument strategies. Also: `POSITION_MATCH_SQL` uses `ABS(p.quantity)` in the remaining-capacity check — Short positions store negative quantity; without ABS, `(-5 - 0) >= 1` is always FALSE.

68. **Bar-Range SL-Proximity Guard (V4.1.24 — issue #132)** — `execute_signal()` in `executor.py` skips entries where the signal bar's range already covers the SL level: for LONG, `bar_low ≤ entry_price − sl_dist`; for SHORT, `bar_high ≥ entry_price + sl_dist`. Prevents sub-tick churn where fill + immediate SL-hit happens in < 1 second (S74: sl_ticks=2 on 15m QM = $25 stop, avg 6s; S75: sl_ticks=5 on 5m YM = $25 stop, avg 14s). Fail-safe: if IBKR bar data is unavailable, guard is bypassed and entry proceeds. The guard uses the *latest 1m IBKR bar* at signal time — not the completed strategy-TF bar — which is semantically imprecise for MTF strategies but correct in practice (1m bar at entry covering the SL means SL will be hit immediately regardless).

69. **Pre-Session NT Test Fills → `pre_session_test` Classification (V4.1.24 — issue #130)** — NinjaTrader fires round-trip connectivity test trades on ALL accounts (including PropFirm sim accounts) before each session open (~12:33–12:52 UTC, before 14:30 UTC / 09:30 ET). These arrive in `nt_executions` with no Ralph `live_orders` match and were previously counted as `orphan`, inflating the orphan metric by ~34/day. Fix: reconciler classifies any unmatched fill with `nt_time < 14:30 UTC` as `pre_session_test` (INFO log, reconciled_at set, excluded from orphan counter and alert). Uses fill's `nt_time`, NOT `now_utc`, so the classification is stable regardless of when the reconciler runs. `RalphFillsExporter.cs` logs `PRESESSION_FILL` for NT Output visibility and adds `is_pre_session: true` to the raw_json payload. Do NOT re-add account filtering to RalphFillsExporter — that was the issue #126 regression.

70. **CrossTrade order IDs are UUID strings — `live_positions.{stop,take_profit}_order_id` is TEXT (V4.1.25 — issue #141)** — CrossTrade's `/orders` REST endpoint returns 32-char hex UUID strings (e.g. `'ce2c6234f6bc472fbcae2e1b49af7b3a'`), NOT integers. Before V4.1.25, `_try_save_bracket_order_ids()` cast via `int(o_id)` and crashed with `ValueError` on every CT bracket fill — caught by `fast_poll_record_error`, so trades were not lost but the protective-order IDs were never persisted (silently NULL since V4.1.19). Two consumers depend on those IDs: post-restart protective-order cancellation (issue #100 RC2) and the V4.1.23 reconciler bracket-exit `order_id` direct-match path (`POSITION_ORDER_ID_MATCH_SQL`). Fix: columns migrated INTEGER → TEXT via `scripts/migrate_v4-1-25_text_order_ids.sql` (idempotent — `information_schema` guard + `USING ::text`); ORM `Mapped[Optional[str]] = mapped_column(String)`; executor stores `str(o_id)`; reconciler binds `str(nt_order_id)` so the WHERE clause does not raise `operator does not exist: text = integer`. **Migration order: SQL first, then redeploy executor + reconciler — never the other way.**

71. **NT CSV Selection Uses Proximity Not Recency (issue #147)** — `post_market_audit.py`'s `find_nt_csv_for_date()` (formerly `find_latest_nt_csv`) picks the CSV **closest to** `target_date` within 1 day, NOT the newest file. Backtest grid CSVs from later dates would win under the old `(date DESC, mtime DESC)` sort, producing 60 false-positive `F_BUG_PHANTOM_DB_FILL` entries in NT cross-reference. New sort: `(days_proximity ASC, mtime DESC)` with a `> 1 day` guard. Accepts `target_date + 1` only for midnight-straddle session exports; anything `target_date + 2` or later returns None. If you see false phantom fills after a backtest grid run, check that the correct session CSV is being selected.

72. **Partial-Fill Exit Orphans → `partial_fill` Sibling Detection (V4.1.26 — issue #146)** — When NT splits a bracket SL/TP exit into multiple partial fills (e.g., qty=2 + qty=3 for a 5-contract position), the first partial is matched normally via `try_match_to_position`. Subsequent partials can fail normal matching (position capacity consumed or `closed_at` window elapsed) and become permanent orphans — inflating the orphan count ~2/day when S75 runs. Fix: `try_match_as_partial_fill()` runs BEFORE the grace-period classification; it looks for sibling `nt_executions` (same account/instrument/side within `PARTIAL_FILL_WINDOW_SECONDS`, default 2s) that already have `matched_position_id` set. Ambiguity guard: fetches `LIMIT 2` siblings; if they point to two DIFFERENT positions (two independent exits within 2s on the same account/instrument/side), the match is refused — bail rather than guess. Stats counter: `partial_fill` (separate from `orphan`). Sibling id logged for audit trail.

73. **`nt_executions.classification` Persists the Reconciler's Verdict (V4.1.27 — issue #125)** — The reconciler classifies every fill into one of seven buckets (`matched_order`, `matched_position`, `mirror`, `pre_session_test`, `possibly_external`, `partial_fill`, `orphan`); the pre/post-market audit SQL in PAI skill workflows previously derived classification on-the-fly with only six buckets, lumping `pre_session_test`, `possibly_external`, and `partial_fill` into `orphan`. On 2026-04-29 this inflated the alarm signal from 14 real orphans to 48 reported. Fix: `scripts/migrate_v4-1-27_classification_column.sql` adds a `classification TEXT` column with two indexes (`(classification)` and `(classification, received_at DESC)`) and backfills historical rows. Reconciler writes the label inline with `reconciled_at = NOW()` in every UPDATE — for the past-grace branch the classification is decided BEFORE the UPDATE so a single write persists both fields. Audit queries read `classification` directly. **Migration order: run the SQL first, redeploy the reconciler second.** The reconciler is forward-compatible with the column missing (writes will fail until the column exists), so deploying the reconciler first will block reconciliation. Historical `partial_fill` rows backfill as `matched_position` (indistinguishable without log replay); historical `possibly_external` rows backfill as `orphan`. The PAI skill workflows `PostMarketCheck/Audit.md` and `PreMarketCheck/Check.md` are updated in lockstep to query the column directly.

75. **IBKR keepUpToDate Three-Layer Defense (V4.1.29 — issue #159)** — `reqHistoricalDataAsync(keepUpToDate=True)` silently stops invoking the bar callback feed-wide on some session days (2026-04-28 / gotcha #60, 2026-05-01 / 9 instruments simultaneously). The trap: live trade exits keep firing on point-in-time `reqHistoricalDataAsync` while the rolling buffer feeding the daily-bar export has been frozen for hours. V4.1.29 added three independent defense layers: (1) `_pre_export_resubscribe_check` fires every main-loop tick in the `[session_end - ralph_pre_export_resubscribe_lead_minutes (default 10), session_end)` window per instrument and force-resubscribes any instrument stale per `md_feed.get_stale_instruments(max_age_seconds=ralph_pre_export_stale_threshold_seconds, default 180)`; idempotent per `(instrument, today_iso)` via `_pre_export_resubscribe_done`; wrapped in `asyncio.wait_for(timeout=15)` so one stuck Gateway can't stall the loop; respects CME 17–18 ET maintenance suppression; respects shared cooldown with the watchdog. (2) Watchdog stale-sweep tightened with per-instrument cooldown (default 300s, `ralph_watchdog_resubscribe_cooldown_seconds`-overridable) keyed in `_watchdog_resubscribe_last_at`; new `ibkr_watchdog_resubscribed` INFO + `ibkr_watchdog_resubscribe_cooldown` DEBUG; cooldown state shared with pre-export check (single source of truth — either layer counts as "last resubscribe"). (3) `IBKRFeed.fetch_gap_bars` extended with optional `max_chunk_hours: int | None = None`; when set, splits `[from_dt, utcnow]` into hour-sized chunks via `_fetch_gap_bars_chunked` with 0.3s inter-chunk pacing sleep, advances cursor `chunk_end + 60s` to avoid 1-minute boundary overlap, merges per-chunk so chunk-N failure preserves chunks 0..N-1; export's gap-fill callsite passes `max_chunk_hours=1`; default behavior (no kwarg) bytewise unchanged for existing callers. Telegram formatter contract pinned by `tests/test_bar_export_alert.py` — `_notify_bar_export_short` renders `gap_minutes` parameter verbatim, never recomputes from any clock source. The "1681m vs journal 300m" report on 2026-05-01 was deploy-version skew (in-tree formatter at `executor.py:1480` already passes the parameter directly into the f-string); restart `ralph-live` first if alerts persist post-V4.1.29 deploy.

74. **Copy-Trade Follower Divergence Detection (V4.1.28 — issue #102)** — V4.1.18 added entry-rejection alerts and a 300s sim-vs-DB position reconciler, but it only queried the **sim master account** where the bracket was sent. Real prop-firm follower accounts (BX, TDFY, MFFU, LTE — 6 active today) receive copies via CrossTrade's NinjaTrader copy-trade and can have rejected stops/TPs that leave the follower open with **no protective order** (root cause of 2026-04-29 Bulenox incident: sim stopped out cleanly, real eval account stayed open ~10 min unprotected). Fix: `LiveStrategy.follower_accounts` populated from `prop_farm_accounts` JOIN at `load_strategies` time (status `IN ('eval','pa','active')` only). New `_check_follower_divergence` polls CT `/positions` (unfiltered, client-side filter per gotcha #22), compares each follower's net position to `strategy.current_position`, requires 2 consecutive divergent reads ~3s apart before reporting (anti-flap, mirrors V4.1.19 `reconcile_db_pos_not_on_ct` flat-confirmation pattern). Two layers: post-bracket fast-poll fires divergence checks at +5s and +15s from a `_post_bracket_follower_check` task in `_fast_poll_after_send`; periodic reconcile sweep added at the end of `_reconcile_positions` (reuses existing 300s cadence — no new timer). Telegram alert deduped 300s per `(strategy_id, follower_account)` via `_last_follower_alert_sent`; CRITICAL severity tag when sim is flat AND follower is non-zero. Auto-flatten env-gated by `RALPH_AUTO_FLATTEN_FOLLOWER_DIVERGENCE` (default false); only fires on the sim-flat/follower-open scenario; uses CT `closeposition` webhook (gotcha #22: it IS account-scoped for closeposition, only `cancelallorders` is global). All four alert paths (`entry_rejection`, `position_mismatch`, `follower_divergence`, `auto_flatten_attempt`) write to `nt_rejection_events` for forensics — `_record_rejection_event` swallows DB errors so trading paths never block on audit writes. **Migration order:** apply `scripts/migrate_v4-1-28_rejection_events.sql` BEFORE the executor restart; if reversed, divergence-detection still works but audit rows are silently dropped during the deploy window. Audit query: `SELECT event_type, COUNT(*), MAX(detected_at) FROM nt_rejection_events WHERE detected_at > NOW() - INTERVAL '7 days' GROUP BY event_type;`.

79. **Prop balance auto-update (issue #177) — balance write logic must stay in sync.** `scripts/update_prop_farm_balances.py` replicates the UPDATE logic from `PATCH /api/prop-farm/accounts/:id/balance` (routes/prop-farm.ts). If you change one, change the other. Fields kept in sync: `current_balance`, `balance_updated_at = NOW()`, `high_water_mark = GREATEST(COALESCE(high_water_mark,0), new_balance)`, `updated_at = NOW()`. Timer fires Mon–Fri 20:05 UTC via `ralph-prop-farm-balance.timer`. Date boundary for P&L: `COALESCE(pa_activation_date, eval_start_date, created_at)` — PA accounts need pa_activation_date as floor to avoid counting eval-phase trades as PA P&L.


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
