# Ralph Trades V3 - Developer Handoff Guide

**Date:** 2026-01-24  
**Version:** 3.3.0 (Apex Edition)  
**Status:** Production Ready

---

## Current State

Ralph V3 is a **production-ready** self-learning strategy discovery engine with Apex Trader Funding integration. The system is fully functional and deployed on VPS.

### What's Complete

1. **Core ML Engine**
   - Thompson Sampling for strategy selection
   - Bayesian Optimization for parameter search
   - Regime detection (4 market states)
   - Apex Phase Simulator (Phase 1, 2, 3)
   - **Apex Potential Score (0-300)** - continuous optimization target
   - Deflated Sharpe Ratio validation
   - Data Lake (Parquet storage)

2. **Database Schema**
   - 12 tables with full ORM models
   - 15+ Apex-specific columns including `apex_potential_score`
   - 4 views for heatmaps and leaderboards

3. **REST API**
   - 15+ endpoints (Bun + Hono)
   - Stats, runs, winners, heatmap, regimes
   - Engine control (start/stop)

4. **Dashboard**
   - Next.js 14 with TailwindCSS
   - Real-time stats and visualizations
   - Production build deployed

5. **Deployment**
   - VPS: dora (69.30.247.103)
   - All services running
   - Syncthing auto-sync from local

### What's NOT Complete

1. **Real Backtest Engine** - Currently using mock data
2. **Notifications** - No Telegram/email alerts yet
3. **NinjaScript Generation** - Winners not auto-converted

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
- Dashboard: http://69.30.247.103:3000
- API: http://69.30.247.103:4000

---

## Current Stats

| Metric | Value |
|--------|-------|
| Total Runs | 4,453 |
| Apex Winners | 196 |
| Engine CPU | ~71% |

---

## Key Files

| Purpose | File |
|---------|------|
| Main Loop | `engine/src/main.py` |
| Apex Simulator | `engine/src/core/apex.py` |
| Database Models | `engine/src/database/models.py` |
| API Routes | `api/src/index.ts` |
| Dashboard Main | `dashboard/src/app/page.tsx` |

---

## Feature-to-File Map

Quick reference for tracing features through the stack:

| Feature | Frontend | API Endpoint | API Lines | Database |
|---------|----------|--------------|-----------|----------|
| **Leaderboard** | `dashboard/src/app/leaderboard/page.tsx` | `GET /api/leaderboard` | 525-724 | `winners` + `runs` |
| **Heatmap** | `dashboard/src/app/heatmap/page.tsx` | `GET /api/heatmap/*` | 228-291 | `heatmap_data` view |
| **Winners List** | `dashboard/src/app/winners/page.tsx` | `GET /api/winners` | 297-341 | `winners` table |
| **Winner Details** | `dashboard/src/app/explorer/[id]/page.tsx` | `GET /api/winners/:id` | 343-358 | `winners` + `runs` |
| **Refinement** | `dashboard/src/app/explorer/[id]/page.tsx` | `POST /api/winners/:id/refine` | 410-431 | `winners.refinement_status` |
| **Refinement Queue** | `dashboard/src/components/RefinementPanel.tsx` | `GET /api/refinement/queue` | 485-503 | `winners` table |
| **Engine Control** | `dashboard/src/components/EngineControl.tsx` | `GET/POST /api/engine/*` | 62-107 | `engine/state/*.json` |
| **Engine Mode** | `dashboard/src/components/EngineControl.tsx` | `GET/POST /api/engine/mode` | 1052-1138 | `engine/state/mode.json` |
| **Stats Overview** | `dashboard/src/app/page.tsx` | `GET /api/stats` | 23-37 | `runs` + `winners` |
| **Enhanced Stats** | `dashboard/src/app/page.tsx` | `GET /api/stats/enhanced` | 958-1045 | `runs` + `winners` |
| **Score Distribution** | `dashboard/src/components/ScoreHistogram.tsx` | `GET /api/learning/score-distribution` | 821-902 | `runs` table |
| **Regime Performance** | `dashboard/src/app/regimes/page.tsx` | `GET /api/learning/regime-performance` | 905-928 | `runs` + `regimes` |
| **Bandits** | `dashboard/src/app/bandits/page.tsx` | `GET /api/bandits` | 173-194 | `bandit_weights` |
| **Regimes** | `dashboard/src/app/regimes/page.tsx` | `GET /api/regimes/*` | 200-222 | `regimes` + `regime_history` |
| **Apex Phases** | `dashboard/src/app/apex/page.tsx` | `GET /api/apex/phase*` | 364-403 | `winners` + `runs` |
| **Instruments** | Various filters | `GET /api/instruments` | 1144-1151 | `instruments` table |
| **Strategies** | Various filters | `GET /api/strategies` | 1153-1160 | `strategy_types` table |

**Note:** API Lines refer to `api/src/index.ts`. See `docs/API_REFERENCE.md` for full endpoint documentation.

---

## Development Workflow

### 1. Make Changes Locally
```bash
cd ~/live/ralph-trades-v3
# Edit files
```

### 2. Syncthing Auto-Syncs
Files sync automatically to VPS within seconds.

### 3. Rebuild on VPS (if needed)
```bash
ssh dora

# Dashboard (if frontend changed)
cd ~/live/ralph-trades-v3/dashboard
pkill -f 'next-server' || true
rm -rf .next
~/.bun/bin/bun run build
nohup ~/.bun/bin/bun run start > dashboard.log 2>&1 &

# API (if backend changed)
cd ~/live/ralph-trades-v3/api
pkill -f 'bun run src/index.ts' || true
nohup ~/.bun/bin/bun run src/index.ts > api.log 2>&1 &

# Engine (if Python changed)
cd ~/live/ralph-trades-v3/engine
pkill -f 'python3 -m src.main' || true
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' nohup python3 -m src.main > engine.log 2>&1 &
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
ps aux | grep -E '(python3 -m src.main|bun run|next-server)' | grep -v grep
```

### View Logs
```bash
ssh dora "tail -f ~/live/ralph-trades-v3/engine/engine.log"
```

### Query Database
```bash
ssh dora "PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph"
```

### View Recent Winners
```sql
SELECT strategy_type_id, instrument_id, apex_potential_score, apex_best_pr
FROM runs 
WHERE apex_potential_score >= 200
ORDER BY apex_potential_score DESC
LIMIT 10;
```

---

## Troubleshooting

### Dashboard 400 Errors
**Cause:** Stale .next build  
**Fix:**
```bash
cd dashboard && rm -rf .next && ~/.bun/bin/bun run build && ~/.bun/bin/bun run start
```

### API Returns 0 Runs
**Cause:** apex_potential_score is NULL  
**Fix:**
```sql
UPDATE runs SET apex_potential_score = 
  COALESCE(apex_phase1_pr90, 0) * 100 + 
  COALESCE(apex_phase2_pr90, 0) * 100 + 
  COALESCE(apex_phase3_pr365, 0) * 100
WHERE apex_potential_score IS NULL;
```

### Bun Not Found in SSH
**Cause:** Non-login shell doesn't have PATH  
**Fix:** Use full path `~/.bun/bin/bun`

---

## V4 Roadmap

1. **Notifications** - Telegram bot for winner alerts
2. **Google Sheets** - Auto-populate leaderboard
3. **DataBento** - Real historical data integration
4. **NinjaScript** - Auto-generate trading code

See `docs/V4_ROADMAP.md` for details.

---

## Important Notes

- **Always use production build** for dashboard (`bun run build && bun run start`)
- **Use full bun path** on VPS (`~/.bun/bin/bun`)
- **Database password** is `ralph` (not `ralph_v3_secret`)
- **Syncthing handles sync** - no need for manual rsync usually

---

**Version:** 3.3.0  
**Last Updated:** 2026-01-24
