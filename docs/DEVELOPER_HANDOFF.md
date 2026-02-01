# Ralph Trades V3 - Developer Handoff Guide

**Date:** 2026-02-01  
**Version:** 3.8.2 (Performance Optimization)  
**Status:** Production Ready

---

## Current State

Ralph V3 is a **production-ready** self-learning strategy discovery engine with Apex Trader Funding integration. The system is fully functional and deployed on VPS.

### What's Complete

1. **Core ML Engine**
   - Thompson Sampling for strategy selection
   - Bayesian Optimization for parameter search
   - **V3.8:** Timeframe exploration as Bayesian hyperparameter
   - Regime detection (4 market states)
   - Apex Phase Simulator (Phase 1, 2, 3)
   - Apex Potential Score (0-300) continuous optimization
   - Deflated Sharpe Ratio validation
   - Data Lake (Parquet storage)
   - **V3.8.2:** Parquet cache for 40x faster data loading

2. **Multi-Timeframe Support (V3.7-3.8)**
   - On-the-fly resampling (1m to 2m, 5m, 10m, 15m, 30m, 60m)
   - 10 strategies (9 single-TF + 1 multi-TF)
   - **V3.8:** Automatic timeframe exploration (1m, 5m, 15m)
   - Dashboard timeframe display everywhere
   - **V3.8.2:** Vectorized session close detection (~45% faster)

3. **Database Schema**
   - 12 tables with full ORM models
   - 15+ Apex-specific columns
   - **V3.8:** `base_timeframe`, `required_timeframes` columns
   - 4 views for heatmaps and leaderboards

4. **REST API**
   - 20+ endpoints (Bun + Hono)
   - **V3.8:** All endpoints return timeframe fields
   - NinjaScript export with Apex guardrails

5. **Dashboard**
   - Next.js 14 with TailwindCSS
   - Category leaderboard with phase toggle
   - **V3.8:** Timeframe badges throughout UI
   - Real-time stats and visualizations

6. **Deployment**
   - VPS: dora (69.30.247.103)
   - Cloudflare Tunnel (https://ralph.rhds.dev)
   - All services running 24/7

### What's NOT Complete

1. **Notifications** - No Telegram/email alerts yet
2. **Advanced Learning** - Ensemble methods, RL (see V4_ROADMAP.md)

---

## VPS Access

| Field | Value |
|-------|-------|
| Host | dora (69.30.247.103) |
| User | administrator |
| SSH | `ssh dora` |

**Database:**
| Field | Value |
|-------|-------|
| Host | localhost:5432 |
| Database | ralph |
| User | ralph |
| Password | ralph |

**URLs:**
- Dashboard: http://69.30.247.103:3000 or https://ralph.rhds.dev
- API: http://69.30.247.103:4000

---

## Key Files

| Purpose | File |
|---------|------|
| Main Loop | `engine/src/main.py` |
| Coordinator | `engine/src/coordinator.py` |
| Config (V3.8 TF settings) | `engine/src/config.py` |
| Bayesian Optimizer (V3.8) | `engine/src/learning/optimizer.py` |
| Data Loader (V3.7 MTF) | `engine/src/data/loader.py` |
| Apex Simulator | `engine/src/core/apex.py` |
| Database Models | `engine/src/database/models.py` |
| API Routes | `api/src/index.ts` |
| Dashboard Main | `dashboard/src/app/page.tsx` |
| Leaderboard | `dashboard/src/app/leaderboard/page.tsx` |
| Explorer | `dashboard/src/app/explorer/page.tsx` |

---

## V3.8 Timeframe Exploration

### How It Works
1. Bayesian optimizer includes `base_timeframe` as categorical hyperparameter
2. Engine suggests parameters like `{period: 20, base_timeframe: "5m"}`
3. Data loader resamples 1m data to suggested timeframe
4. Results stored with `base_timeframe` and `required_timeframes`

### Configuration
```bash
# Enable/disable (default: true)
export RALPH_TIMEFRAME_EXPLORATION=true

# Timeframes to explore (default: 1m,5m,15m)
export RALPH_EXPLORATION_TIMEFRAMES=1m,5m,15m
```

### Database Columns
- `runs.base_timeframe` - VARCHAR(10)
- `runs.required_timeframes` - TEXT[]
- `winners.base_timeframe` - VARCHAR(10)
- `winners.required_timeframes` - TEXT[]

---

## Development Workflow

### 1. Make Changes Locally
```bash
cd ~/live/ralph-trades-v3
# Edit files
```

### 2. Syncthing Auto-Syncs
Files sync automatically to VPS within seconds.

### 3. Deploy Changes
```bash
# Full deployment
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy.sh all"

# Or individual services
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy.sh engine"
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy.sh api"
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy.sh dashboard"
```

### 4. Commit and Push
```bash
git add .
git commit -m "feat: description"
git push
```

---

## Common Tasks

### Check System Status
```bash
ssh dora
ps aux | grep -E '(coordinator|bun run|next-server)' | grep -v grep
```

### View Logs
```bash
ssh dora "tail -f ~/live/ralph-trades-v3/engine/engine.log"
```

### Query Database
```bash
ssh dora "PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph"
```

### View Winners by Timeframe (V3.8)
```sql
SELECT base_timeframe, COUNT(*) FROM winners GROUP BY base_timeframe ORDER BY 2 DESC;
```

---

## Troubleshooting

### Dashboard 400 Errors
**Cause:** Stale .next build  
**Fix:**
```bash
ssh dora "cd ~/live/ralph-trades-v3/dashboard && rm -rf .next && ~/.bun/bin/bun run build && nohup ~/.bun/bin/bun run start > dashboard.log 2>&1 &"
```

### API Returns 0 Runs
**Cause:** apex_potential_score is NULL  
**Fix:** Backfill - see DATABASE_REFERENCE.md

### Timeframe Data Missing (V3.8)
**Cause:** Migration not run  
**Fix:**
```bash
ssh dora "PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -f ~/live/ralph-trades-v3/scripts/migrate_v3-8_timeframe.sql"
```

### Bun Not Found in SSH
**Cause:** Non-login shell doesn't have PATH  
**Fix:** Use full path `~/.bun/bin/bun`

---

## Documentation Map

| Document | Purpose |
|----------|---------|
| `AGENTS.md` | AI agent entry point |
| `docs/INDEX.md` | Documentation hub |
| `docs/QUICKSTART.md` | Getting started |
| `docs/PROJECT_OVERVIEW.md` | Full architecture |
| `docs/RUNBOOK.md` | Operations playbook |
| `docs/API_REFERENCE.md` | API endpoints |
| `docs/DATABASE_REFERENCE.md` | Schema reference |
| `docs/EXTENDING.md` | Adding strategies |
| `PLAN_v3-8.md` | Current version plan |
| `PLAN_v3-7.md` | Previous version plan |

---

**Version:** 3.8.2  
**Last Updated:** 2026-02-01
