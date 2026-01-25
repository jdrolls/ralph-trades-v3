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
| Deploy Scripts | `~/live/ralph-trades-v3/scripts/` |

---

## 9. Component-Specific Deployment

**IMPORTANT:** The dashboard uses Next.js which requires a production build. Dev mode caches aggressively and won't reflect code changes without a rebuild.

### Dashboard-Only Deployment

Use when you've only changed dashboard code (React components, pages, styles):

```bash
# Option 1: Use the deploy script
rsync -avz --exclude 'node_modules' --exclude '.next' \
  ~/live/ralph-trades-v3/dashboard/ dora:~/live/ralph-trades-v3/dashboard/
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy-dashboard.sh"

# Option 2: Manual steps
ssh dora "cd ~/live/ralph-trades-v3/dashboard && \
  fuser -k 3000/tcp 2>/dev/null || true && \
  pkill -f 'next-server' || true && \
  ~/.bun/bin/bun run build && \
  nohup ~/.bun/bin/bun run start > /tmp/ralph-dashboard.log 2>&1 &"
```

### API-Only Deployment

Use when you've only changed API code:

```bash
rsync -avz --exclude 'node_modules' \
  ~/live/ralph-trades-v3/api/ dora:~/live/ralph-trades-v3/api/
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy-api.sh"
```

### Engine-Only Restart

Use when you've changed Python engine code:

```bash
rsync -avz --exclude '.venv' --exclude '__pycache__' \
  ~/live/ralph-trades-v3/engine/ dora:~/live/ralph-trades-v3/engine/
ssh dora "pkill -f 'python3 -m src.main' || true && \
  cd ~/live/ralph-trades-v3/engine && \
  source .venv/bin/activate && \
  nohup python3 -m src.main >> engine.log 2>&1 &"
```

### Full Restart (All Services)

Use for major changes or when unsure:

```bash
rsync -avz --exclude 'node_modules' --exclude '.venv' --exclude '.next' \
  ~/live/ralph-trades-v3/ dora:~/live/ralph-trades-v3/
ssh dora "bash ~/live/ralph-trades-v3/scripts/restart_all.sh"
```

---

## 10. Git Workflow

### Branch Naming

| Type | Pattern | Example |
|------|---------|---------|
| Bug fix | `fix/short-description` | `fix/leaderboard-pass-rate` |
| Feature | `feature/short-description` | `feature/phase3-mini-cycles` |
| Refactor | `refactor/short-description` | `refactor/apex-simulator` |

### Standard Workflow

```bash
# 1. Create branch from main
git checkout main && git pull
git checkout -b fix/short-description

# 2. Make changes, test locally
cd dashboard && bun run dev  # Test dashboard changes
cd api && bun run dev        # Test API changes
cd engine && python -m src.main  # Test engine changes

# 3. Commit with descriptive message
git add -A
git commit -m "fix: multiply pass rate by 100 for percentage display"

# 4. Deploy and verify on VPS
# (Use component-specific deployment from section 9)

# 5. Push and create PR
git push -u origin fix/short-description
gh pr create --fill  # Or create via GitHub UI

# 6. After merge, clean up
git checkout main && git pull
git branch -d fix/short-description
```

### Commit Message Format

```
type: short description

- Detail 1
- Detail 2
```

Types: `fix`, `feature`, `refactor`, `docs`, `chore`, `test`

---

## 11. Process Management

### Check Running Processes

```bash
# All Ralph processes
ssh dora "ps aux | grep -E '(python3 -m src.main|bun run|next)' | grep -v grep"

# Check specific ports
ssh dora "lsof -i :3000"  # Dashboard
ssh dora "lsof -i :4000"  # API
```

### Kill Stale Processes

```bash
# Dashboard (Next.js)
ssh dora "pkill -f 'next-server' || true; fuser -k 3000/tcp 2>/dev/null || true"

# API (Bun/Hono)
ssh dora "pkill -f 'bun run src/index.ts' || true; fuser -k 4000/tcp 2>/dev/null || true"

# Engine (Python)
ssh dora "pkill -f 'python3 -m src.main' || true"
```

### View Logs

```bash
ssh dora "tail -50 /tmp/ralph-dashboard.log"  # Dashboard
ssh dora "tail -50 /tmp/ralph-api.log"        # API
ssh dora "tail -50 ~/live/ralph-trades-v3/engine/engine.log"  # Engine
```

---

## 12. Next.js Caching Gotchas

**Critical:** Next.js has aggressive caching that can cause deployed changes to not appear.

| Mode | Command | Caching | Use For |
|------|---------|---------|---------|
| Dev | `bun run dev` | Heavy caching, hot reload | Local development only |
| Production | `bun run build && bun run start` | Compiled output | VPS deployment |

**Common Issues:**

1. **Changes not appearing after deploy**
   - Cause: Old `next-server` process still running
   - Fix: `fuser -k 3000/tcp` before starting

2. **Build not picking up changes**
   - Cause: `.next` folder cached
   - Fix: `rm -rf .next && bun run build`

3. **Dev mode on VPS**
   - Never use `bun run dev` in production
   - Always use `bun run build && bun run start`

---
**End of Context.**
