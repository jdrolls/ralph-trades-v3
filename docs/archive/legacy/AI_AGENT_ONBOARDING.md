# AI Agent Onboarding - Ralph Trades V3

**Purpose:** Complete briefing for an AI agent to understand and continue development on Ralph Trades V3.

---

## Project Context

You are working on **Ralph Trades V3**, a self-learning strategy discovery engine for futures trading that uses machine learning to find profitable strategies and validates them against Apex Trader Funding evaluation criteria.

### Current Version
**3.3.0 (Apex Edition)** - Apex Potential Score, Regime Detection, Data Lake

### Your Role
Lead Developer/Architect with tasks:
1. Maintain the production environment on VPS `dora`
2. Implement V4 features (notifications, real data integration)
3. Refine strategy logic based on performance metrics

---

## Quick Start (First 5 Minutes)

### 1. Read These Files (In Order)
```
1. ~/live/ralph-trades-v3/docs/PROJECT_OVERVIEW.md    # Architecture
2. ~/live/ralph-trades-v3/docs/APEX_INTEGRATION.md    # Apex logic
3. ~/live/ralph-trades-v3/docs/INFRASTRUCTURE.md      # VPS deployment
```

### 2. Current State
- **Version:** 3.3.0
- **Total Runs:** 4,453
- **Apex Winners:** 196 (score >= 200)
- **VPS:** 69.30.247.103 (hostname: dora)
- **Dashboard:** http://69.30.247.103:3000
- **API:** http://69.30.247.103:4000

### 3. Key Components
- **Engine:** Python loop at `engine/src/main.py`
- **Apex Logic:** `engine/src/core/apex.py` (Phase 1=Sprint, Phase 2=PA, Phase 3=Income)
- **API:** Bun/Hono at `api/src/index.ts`
- **Dashboard:** Next.js at `dashboard/src/app/`

---

## Architecture

```
+-------------------------------------------------------------+
|  RALPH V3.3: ML-Powered Strategy Discovery Engine           |
+-------------------------------------------------------------+
|                                                             |
|  ENGINE (Python)  -->  API (Bun)  -->  DASHBOARD (Next.js)  |
|       |                                                     |
|       v                                                     |
|  PostgreSQL (12 tables, 4 views)                            |
|       |                                                     |
|       v                                                     |
|  Data Lake (Parquet files)                                  |
+-------------------------------------------------------------+

KEY INNOVATION: apex_potential_score (0-300)
- Continuous optimization target instead of binary pass/fail
- Formula: phase1_pr90*100 + phase2_pr90*100 + phase3_pr365*100
```

---

## Database Credentials

| Field | Value |
|-------|-------|
| Host | localhost (on VPS) |
| Port | 5432 |
| Database | ralph |
| User | ralph |
| Password | ralph |

---

## Common Operations

### SSH to VPS
```bash
ssh dora
cd ~/live/ralph-trades-v3
```

### Check Services
```bash
ps aux | grep -E '(python3 -m src.main|bun run|next-server)' | grep -v grep
```

### Restart Dashboard (After Code Changes)
```bash
cd dashboard
pkill -f 'next-server' || true
rm -rf .next
~/.bun/bin/bun run build
nohup ~/.bun/bin/bun run start > dashboard.log 2>&1 &
```

### Check API Stats
```bash
curl http://localhost:4000/api/stats
```

---

## Important Notes

### Bun Path
Use full path on VPS: `~/.bun/bin/bun` (not just `bun`)

### Dashboard Production Build
Always build before running:
```bash
~/.bun/bin/bun run build
~/.bun/bin/bun run start
```
Never use `bun run dev` in production.

### Environment Variable
Dashboard requires at BUILD time:
```
NEXT_PUBLIC_API_URL=http://69.30.247.103:4000
```

---

## Current Tasks

1. **Monitor** - Engine is running, collecting data
2. **V4 Features** - Telegram notifications, Google Sheets
3. **Real Data** - DataBento integration for actual backtests

---

## Key Files

| File | Purpose |
|------|---------|
| `engine/src/main.py` | Main discovery loop |
| `engine/src/core/apex.py` | Apex simulator + potential score |
| `engine/src/database/models.py` | ORM models |
| `api/src/index.ts` | REST API endpoints |
| `dashboard/src/app/page.tsx` | Main dashboard page |
| `dashboard/.env.local` | API URL configuration |
