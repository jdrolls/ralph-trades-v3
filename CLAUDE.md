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
| `engine/src/tradovate/` | V4.0: Tradovate API (auth, client, contracts, data, trading, websocket) |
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

3. **Config Caching** - Workers cache settings at startup. Changes to `config.py` or environment variables require a FULL restart.

4. **Atomic Restart** - Use separate SSH commands (chaining with `&&` fails on timeout):
   ```bash
   ssh dora "systemctl --user stop ralph-engine"
   ssh dora "systemctl --user start ralph-engine"
   ```

5. **rsync .env** - ALWAYS exclude `.env` from rsync (`--exclude '.env'`). VPS `.env` has production Tradovate credentials that differ from local.

6. **Dashboard Rebuilds** - Dashboard is a Next.js static build. Code changes are NOT visible until you run `bun run build` on the VPS AND restart the dashboard service. `bun` is not in PATH for non-interactive SSH — prefix with `export PATH=$HOME/.bun/bin:$PATH`.

7. **Live Executor is System-Level** - `ralph-live.service` requires `sudo systemctl` (NOT `systemctl --user`). SSH piped sudo doesn't work due to password shell escaping — must run sudo commands manually on VPS.

8. **Score Fields (V5.1)** - Dual-mode scoring: eval mode uses `score_for_eval()` (pass_rate × speed, 0-100), PA mode uses `score_for_pa()` (survival_rate × avg_extraction, dollar EV). `optimization_score` stores the mode-specific score. `optimization_mode` column on `runs` table indicates 'eval' or 'pa'. `winner_mode` column on `winners` table. V5.1 stats filter to `run_timestamp >= '2026-03-15 13:46:00'`. 50K accounts (not 100K).

9. **Dual-Mode Engine (V5.1)** - Engine runs two independent optimization loops: eval workers (default 6) optimize for fast eval pass, PA workers (default 10) optimize for dollar extraction. Separate TS bandits and Bayesian optimizers per mode. `mode.json` controls allocation: `{"eval_workers": 6, "pa_workers": 10, "refinement_workers": 0}`. Dashboard WorkerControl component adjusts allocation live.

10. **Mode-Filtering is Critical (V5.1)** - EVERY database query that partitions runs/bandits/optimizer state MUST filter by `optimization_mode` or `mode`. Missing mode filters cause silent bugs: `check_duplicate()` without mode filter made PA workers loop forever (all params already tested by eval). `count_trials()` without mode filter broke exploration floors. When adding queries, always include the mode dimension.

11. **IBKR Data Backfill** - Engine uses NinjaTrader CSV exports + parquet cache as primary data source. 7 instruments (ZS, ZL, ZW, ZC, ZM, MET, 6S) have no data — disabled until IBKR backfill runs. Weekly cron: `scripts/sunday-ibkr-backfill.sh` (Sunday 22:30 UTC). Manual: `python3 scripts/ibkr_backfill.py --instruments ZS,ZL --wait-for-gateway`.

12. **NG Contract Size (V5.1.1)** - MNG (Micro Natural Gas) is NOT available on Tradovate for Apex. NG removed from `HAS_MINI_INSTRUMENTS` — only explores `[1.0, 2.0]`. All other micros (MES, MNQ, MYM, M2K, MCL) ARE available. 2,140 fractional NG winners archived. Top 50 re-simulated at 1.0 contracts via `scripts/resim_ng_at_full_contract.py`.

13. **Category Leaderboard Scoring (V5.1.1)** - Category views use `optimization_score` (not `apex_potential_score`). `category_leaderboard` excludes `archived` AND `winner_mode IS NULL` winners. `category_leaderboard_all` (legacy toggle ON) includes them. Variants endpoint also excludes archived. Refinement selection uses `optimization_score` for both eval and PA modes.

14. **Live Executor Faithful Execution (V4.0.6)** - Three critical fixes ensure the live executor matches backtester behavior:
    - **TP/SL in points, not ticks:** Tradovate's bracket API `profitTarget`/`stopLoss` fields are in POINTS. The executor now converts: `tp_points = tp_ticks * tick_size`. Previously passed raw tick counts, causing 4x wider TP/SL on ES/MES (16 pts instead of 4 pts).
    - **Multi-timeframe signals:** For MTF strategies (e.g., `trend_mtf`), the executor resamples 1m IBKR bars to build higher timeframes and passes `{"1m": df, "15m": df_15m}` dict. Previously passed a bare DataFrame, which disabled the 15m HTF filter entirely.
    - **Flat-position gate:** The executor only generates entry signals when `current_position == 0`, matching the backtester's one-position-at-a-time model. Previously stacked multiple entries on rapid signals.

15. **Strategy Detail Page (V5.1.1)** - `/live/strategy/[id]` shows KPI stats and trade history for a live strategy. Stats computed from `live_positions` (not `live_orders`). The orders endpoint's correlated subquery time-window matching is unreliable — always use positions as the authoritative P&L source. Positions before 2026-03-25 are excluded (pre-V4.0.6 TP/SL bug data). PostgreSQL DECIMAL values arrive as strings in the API response — always wrap in `Number()` or `parseFloat()` before calling `.toFixed()`.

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

## Documentation Index

| Document | Purpose |
|----------|---------|
| [AGENTS.md](AGENTS.md) | **Start here** - Full context for AI agents |
| [docs/INDEX.md](docs/INDEX.md) | Documentation navigation hub |
| [docs/EXTENDING.md](docs/EXTENDING.md) | Adding strategies (single-TF, multi-TF) |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | Operations playbook |
| [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md) | Bug tracker with fixes |
| [docs/DATABASE_REFERENCE.md](docs/DATABASE_REFERENCE.md) | Schema reference |
