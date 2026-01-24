# Ralph Trades V3 - AI Agent Context

**Start here if you are an AI Agent.** This file contains everything you need to know to develop, maintain, and extend Ralph Trades V3.

---

## 1. Project Overview

Ralph Trades V3 is a **self-learning strategy discovery engine** integrated with **Apex Trader Funding** evaluation criteria. It runs continuously to find profitable algorithmic trading strategies that can pass funded account challenges.

### Core Objectives
1.  **Discovery:** Use Thompson Sampling and Bayesian Optimization to explore the parameter space of various strategies (Trend, Mean Reversion, Breakout).
2.  **Validation:** Test every strategy against strict Apex Phase 1, 2, and 3 rules using **Real Historical Data**.
3.  **Visualization:** Provide a real-time dashboard for monitoring performance, pass rates (30/90/365d), and downloading winning strategies.

---

## 2. Infrastructure & Environment

**Host:** VPS (Ubuntu 24.04)
**IP:** `69.30.247.103`
**User:** `administrator`
**Root Path:** `/home/administrator/live/ralph-trades-v3`

### Deployment Model
We use a hybrid approach:
1.  **Systemd User Services:** Used for `ralph-api` and `ralph-dashboard` to ensure high availability (`systemctl --user`).
2.  **Shell Script (`restart_all.sh`):** Used for the `engine` and coordinating full restarts.

**IMPORTANT:** The `engine` is currently started via `nohup` in `restart_all.sh` rather than a systemd unit. This is to allow for easy updates via the control script.

### Database
- **Type:** PostgreSQL 16 (Native System Install - NOT Docker)
- **Host:** `127.0.0.1` (Port 5432)
- **Database:** `ralph`
- **User:** `ralph`
- **Password:** `ralph`
- **Connection String:** `postgres://ralph:ralph@127.0.0.1:5432/ralph`

---

## 3. Technology Stack

### Engine (The Brain)
- **Language:** Python 3.12 (Managed via `pyproject.toml` + `.venv`)
- **Key Libs:** `pandas`, `numpy`, `sqlalchemy`, `structlog`, `pyarrow`, `fastparquet`.
- **Location:** `engine/`
- **Data Source:** **DataBento Parquet Files** (Real 1-minute bars).
    - Cache Path: `~/vault/Trading/data/cache` (on VPS).
- **Key Modules:**
    - `src/main.py`: The orchestration loop.
    - `src/core/apex.py`: Apex Phase Simulator (Sprint/PA/Income logic).
    - `src/backtest/vectorized.py`: High-performance NumPy backtester.
    - `src/data/loader.py`: Loads/caches DataBento parquet files.

### API (The Gateway)
- **Language:** TypeScript (Bun + Hono)
- **Location:** `api/`
- **Endpoints:**
    - `/api/stats`: Dashboard summary.
    - `/api/engine/status`: Start/Stop control.
    - `/api/export/ninjascript/:id`: Generate `.cs` strategies.
    - `/api/export/report/:id`: Generate `.md` reports.

### Dashboard (The UI)
- **Language:** TypeScript (Next.js 14)
- **Location:** `dashboard/`
- **Features:** Interactive Charts (Recharts), Apex Leaderboards, Strategy Downloads.

---

## 4. Key Logic & Decisions

### Apex Phases
The engine evaluates every strategy against three distinct goals:
*   **Phase 1 (Sprint):** Hit $3k profit ASAP. (Pass in 1 day allowed).
*   **Phase 2 (PA Builder):** Hit $3k profit with consistency (8 days min).
*   **Phase 3 (Income):** Survive 365 days with steady profit.

### The DSR Decision (Deflated Sharpe Ratio)
*   **Status:** **ENABLED (Global Count)**.
*   **Reason:** DSR is a critical robustness metric that prevents false discoveries ("lucky" strategies) by adjusting the Sharpe Ratio based on the total number of independent trials (backtests) run globally. We enable it to ensure only statistically significant strategies are promoted to the "Winners" circle.

### Optimization Strategy: Robustness First / Plateau Selection
*   **Method:** We prioritize broad, stable parameter regions ("Plateaus") over narrow, high-performance spikes ("Peaks").
*   **Implementation:** The engine looks for clusters of profitable parameters rather than single best points, ensuring strategies are robust to market noise.

### Regime Detection
*   **Method:** **Online / Zero-Lookahead**.
*   **Details:** Regimes (Trend/MeanRev/Vol) are detected in real-time using only past data. No future data peeking is allowed, ensuring backtest realism.

### Slippage Model
*   **Type:** **Volatility-Adjusted**.
*   **Details:** Slippage is dynamic based on current market volatility (ATR), simulating wider spreads during high-volatility events.

### Strategy Naming
*   Strategies are assigned deterministic "Superhero" names (e.g., "Iron Condor", "Golden Dragon") based on their parameters hash. This makes them memorable and easy to track.

---

## 5. Development Guide

### Running Locally
```bash
# 1. Database
# Ensure local Postgres is running (brew services start postgresql@14 or similar)
# Create DB 'ralph' and user 'ralph' with password 'ralph'

# 2. Engine
cd engine
source .venv/bin/activate
# Ensure you have data in engine/data/cache or point to vault
python -m src.main

# 3. API
cd api
bun run src/index.ts

# 4. Dashboard
cd dashboard
npm run dev
```

### Deploying to VPS
Use the provided script to sync code and restart services safely:

```bash
# 1. Sync Code
rsync -avz --exclude 'node_modules' --exclude '.venv' --exclude '.next' ~/live/ralph-trades-v3/ dora:~/live/ralph-trades-v3/

# 2. Restart (Handles API, Dashboard, and Engine)
ssh dora "cd ~/live/ralph-trades-v3 && bash scripts/restart_all.sh"
```

---

## 6. Common Pitfalls

1.  **DB Password:** Always use `ralph`. Legacy configs may reference `ralph_v3_secret` - ignore them.
2.  **Service Conflicts:** If `restart_all.sh` fails, check if systemd is holding the ports (`lsof -i :3000`). You may need to `systemctl --user stop ralph-dashboard`.
3.  **Data Missing:** The engine requires parquet files in the cache directory. If it says "No data", ensure the VPS has access to `~/vault/Trading/data/cache`.
4.  **Edit Safety:** When using the `Edit` tool, verify the file content first. The codebase moves fast.

---

## 7. Roadmap Status
- [x] Phase 1: Core Engine & Dashboard
- [x] Phase 2: Apex Integration (Phases 1-3)
- [x] Phase 3: Engine Control & Exports
- [x] Phase 4: Real Data (DataBento Integration)
- [ ] Phase 5: Notifications (Telegram/Sheets)
- [ ] Phase 6: Live Execution Bridge

---

## 8. Operations Runbook (AI Agent Quick Reference)

**IMPORTANT:** Before debugging any production issue, read this section first.

### SSH Access
```bash
# SSH hostname is "dora" (configured in ~/.ssh/config)
ssh dora

# WRONG: These will fail
# ssh vps
# ssh 69.30.247.103  # Works but use hostname for consistency
```

### Quick Health Check
```bash
# Run this ONE command to check everything:
ssh dora "cd ~/live/ralph-trades-v3 && echo '=== ENGINE ===' && pgrep -f 'python -m src.main' && echo 'Running' || echo 'NOT RUNNING' && echo '=== RECENT RUNS ===' && PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -t -c \"SELECT COUNT(*) || ' runs in last 5 min' FROM runs WHERE run_timestamp > NOW() - INTERVAL '5 minutes';\""
```

### Engine Management

**Start Engine:**
```bash
ssh dora "cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate && nohup python -m src.main >> engine.log 2>&1 &"
```

**Stop Engine:**
```bash
ssh dora "pkill -f 'python -m src.main'"
```

**Check Engine Logs:**
```bash
# Correct log location (NOT /tmp/ralph-engine.log)
ssh dora "tail -50 ~/live/ralph-trades-v3/engine/engine.log"

# Search for errors
ssh dora "tail -500 ~/live/ralph-trades-v3/engine/engine.log | grep -iE 'error|failed|exception'"

# Watch live (with grep for important events)
ssh dora "tail -f ~/live/ralph-trades-v3/engine/engine.log | grep -E 'WINNER|error|apex'"
```

### Database Quick Queries
```bash
# Recent runs with Apex data
ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c \"SELECT run_timestamp, strategy_type_id, instrument_id, apex_best_pr FROM runs ORDER BY run_timestamp DESC LIMIT 5;\""

# Winner count
ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c \"SELECT COUNT(*) FROM winners;\""

# Check schema (verify columns exist)
ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c \"SELECT column_name FROM information_schema.columns WHERE table_name = 'runs' AND column_name LIKE 'apex%' ORDER BY column_name;\""
```

### Common Failure Modes

| Symptom | Cause | Fix |
|---------|-------|-----|
| `ModuleNotFoundError: pandas` | venv not activated | Use `source .venv/bin/activate` before starting |
| Engine running but no DB writes | DB connection failed | Check `POSTGRES_PASSWORD=ralph` is set |
| Dashboard empty | Engine died | Check engine process, restart if needed |
| Deploy script fails "Expected 11 columns" | Schema has 12 columns now | Ignore - validation is outdated |
| `ssh vps` fails | Wrong hostname | Use `ssh dora` |

### File Locations

| What | VPS Path |
|------|----------|
| Project Root | `~/live/ralph-trades-v3` |
| Engine | `~/live/ralph-trades-v3/engine/` |
| Engine venv | `~/live/ralph-trades-v3/engine/.venv/` |
| Engine Log | `~/live/ralph-trades-v3/engine/engine.log` |
| Data Cache | `~/vault/Trading/data/cache/` |
| API | `~/live/ralph-trades-v3/api/` |
| Dashboard | `~/live/ralph-trades-v3/dashboard/` |

---
**End of Context.**
