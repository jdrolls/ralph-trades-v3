# Ralph Trades V3 - AI Agent Context

**Start here if you are an AI Agent.** This file contains everything you need to know to develop, maintain, and extend Ralph Trades V3.

---

## 1. Project Overview

Ralph Trades V3 is a **self-learning strategy discovery engine** integrated with **Apex Trader Funding** evaluation criteria. It runs continuously to find profitable algorithmic trading strategies that can pass funded account challenges.

### Core Objectives
1.  **Discovery:** Use Thompson Sampling and Bayesian Optimization to explore the parameter space of various trading strategies (Trend, Mean Reversion, Breakout, etc.).
2.  **Validation:** Test every strategy against strict Apex Phase 1, 2, and 3 rules (Profit Targets, Trailing Drawdown, Consistency).
3.  **Visualization:** Provide a real-time dashboard for monitoring performance and downloading winning strategies.

---

## 2. Infrastructure & Environment

**Host:** VPS (Ubuntu 24.04)
**IP:** `69.30.247.103`
**User:** `administrator`
**Root Path:** `/home/administrator/live/ralph-trades-v3`

### Services (Systemd User Units)
All services run as user systemd units. Use `systemctl --user` to manage them.

| Service | Description | Port | Command |
|---------|-------------|------|---------|
| `ralph-dashboard` | Next.js Frontend | 3000 | `/usr/bin/node .../next start -H 0.0.0.0` |
| `ralph-api` | Bun/Hono Backend | 4000 | `~/.bun/bin/bun run src/index.ts` |
| *Engine* | Python Core | N/A | Currently ran via nohup, plan to migrate to `ralph-engine` service |

**Key Commands:**
```bash
# Restart Dashboard
systemctl --user restart ralph-dashboard

# Restart API
systemctl --user restart ralph-api

# Check Logs
journalctl --user -u ralph-api -f
journalctl --user -u ralph-dashboard -f
```

### Database
- **Type:** PostgreSQL 16
- **Host:** `127.0.0.1` (Port 5432)
- **Database:** `ralph`
- **User:** `ralph`
- **Password:** `ralph` (Simple password for local/vps internal access)
- **Connection String:** `postgres://ralph:ralph@127.0.0.1:5432/ralph`

---

## 3. Technology Stack

### Engine (The Brain)
- **Language:** Python 3.12 (in `.venv`)
- **Libraries:** Pandas, NumPy, SQLAlchemy, Pydantic, Structlog.
- **Location:** `engine/`
- **Entry Point:** `engine/src/main.py`
- **Key Logic:**
    - `src/core/apex.py`: Simulates Apex Phase 1/2/3 rules.
    - `src/learning.py`: Thompson Sampling & Bayesian Optimization.
    - `src/database/models.py`: SQLAlchemy ORM models.

### API (The Gateway)
- **Language:** TypeScript
- **Runtime:** Bun
- **Framework:** Hono
- **Database Driver:** Postgres.js
- **Location:** `api/`
- **Entry Point:** `api/src/index.ts`
- **Endpoints:**
    - `/api/stats`: Dashboard metrics.
    - `/api/apex/phase[1-3]`: Leaderboards.
    - `/api/trades/:id`: Download trade CSVs.

### Dashboard (The UI)
- **Language:** TypeScript
- **Framework:** Next.js 14 (App Router)
- **Styling:** Tailwind CSS
- **Location:** `dashboard/`
- **Build:** `bun run build` -> `next start`

---

## 4. Key Workflows

### Trade Data Saving
- **Trigger:** When the engine finds a "Winner" (Passes Apex Criteria + DSR), it saves trade data.
- **Storage:** CSV files saved to `engine/data/trades/{run_id}.csv`.
- **Serving:** API serves these files via `/api/trades/:id`.
- **UI:** Download links available on Winners and Apex pages.

### Apex Evaluation Logic
- **Priority:** Phase 3 > Phase 2 > Phase 1.
- **Criteria:**
    - Phase 1 ($50k): $3k Profit, 10 days.
    - Phase 2 ($100k): $3k Profit, 10 days, Consistency.
    - Phase 3 ($250k): $3.2k Profit, 365 days, Consistency.
- **Code:** `engine/src/core/apex.py` -> `evaluate_strategy_for_apex`.

---

## 5. Deployment Guide

**To Deploy Updates:**

1.  **Sync Code:**
    ```bash
    rsync -avz --exclude 'node_modules' --exclude '.venv' . dora:~/live/ralph-trades-v3/
    ```

2.  **Restart Services (VPS):**
    ```bash
    ssh dora "systemctl --user restart ralph-api ralph-dashboard"
    ```

3.  **Restart Engine (VPS):**
    ```bash
    ssh dora "pkill -f 'python3 -m src.main'; cd ~/live/ralph-trades-v3/engine && nohup .venv/bin/python3 -m src.main > /tmp/ralph-engine.log 2>&1 &"
    ```

---

## 6. Roadmap & Status

- [x] Phase 1: Core Engine & Dashboard
- [x] Apex Integration (Phases 1-3)
- [x] Trade CSV Export
- [x] Systemd Stability
- [ ] **Phase 2: Research Module** (Integrate LLM for strategy generation)
- [ ] **Phase 3: Live Execution** (Connect to NinjaTrader/Rithmic)

---

**End of Context.**
