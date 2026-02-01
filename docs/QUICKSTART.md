# Ralph Trades V3 - Quick Start Guide

**Version:** 3.7.0 (Multi-Timeframe)  
**Last Updated:** 2026-01-31

---

## What Is Ralph V3?

Ralph Trades V3 is a **self-learning strategy discovery engine** that:

1. **Discovers** promising strategies via sparse grid search
2. **Refines** winners with dense ±30% local optimization
3. **Learns** which strategies work in which market conditions
4. **Validates** winners against Apex Trader Funding evaluation criteria
5. **Analyzes** parameter sensitivity (robust vs fragile)

---

## Current Status

**OPERATIONAL** on VPS (69.30.247.103)

| Metric | Value |
|--------|-------|
| Total Runs | 4,453 |
| Apex Winners | 196 |
| Engine CPU | ~350% (5 workers) |
| Speed | ~30 runs/second (parallel) |

---

## Access

| Service | URL |
|---------|-----|
| **Dashboard** | http://69.30.247.103:3000 |
| **API** | http://69.30.247.103:4000 |

---

## Quick Commands

### Check Status
```bash
ssh dora "curl -s http://localhost:4000/api/stats | python3 -m json.tool"
```

### View Live Logs
```bash
ssh dora "tail -f ~/live/ralph-trades-v3/engine/engine.log"
```

### Query Database
```bash
ssh dora "PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph"
```

**Useful Queries:**
```sql
-- Total runs
SELECT COUNT(*) FROM runs;

-- Apex winners by score
SELECT COUNT(*) FROM runs WHERE apex_potential_score >= 200;

-- Top 10 by potential score
SELECT strategy_type_id, instrument_id, apex_potential_score, apex_best_pr
FROM runs 
WHERE apex_potential_score IS NOT NULL
ORDER BY apex_potential_score DESC 
LIMIT 10;

-- Winners by strategy
SELECT strategy_type_id, COUNT(*) FROM winners GROUP BY strategy_type_id;
```

---

## How It Works

### 1. Regime Detection
Every day, the system classifies the market into one of 4 regimes:
- **LowVol_Ranging** - Choppy, low volatility
- **LowVol_Trending** - Smooth trend, low volatility
- **HighVol_Ranging** - Choppy, high volatility
- **HighVol_Trending** - Strong trend, high volatility

### 2. Strategy Selection (Thompson Sampling)
The Multi-Armed Bandit decides which strategy type to test next:
- Strategies that have worked get more trials (exploitation)
- Uncertain strategies get occasional trials (exploration)

### 3. Parameter Optimization (Bayesian)
Gaussian Process models the performance surface:
- Suggests parameters likely to beat current best
- Avoids testing parameters near known failures

### 4. Apex Evaluation
Every backtest is evaluated against Apex Trader Funding rules:
- **Phase 1:** $3,000 profit, 1 day min
- **Phase 2:** $3,000 profit, 8 days min, 30% consistency
- **Phase 3:** $800 mini-cycle, 8 days min, 30% consistency

### 5. Potential Score
Continuous score (0-300) combining all phase pass rates:
```
apex_potential_score = phase1_pr90*100 + phase2_pr90*100 + phase3_pr365*100
```

### 6. Winner Refinement (V3.4.1)
High-scoring winners (score >= 60) trigger refinement:
- Dense grid search ±30% around winning parameters
- Tests 175-875 additional combinations per winner
- Calculates sensitivity and robustness metrics
- Identifies fragile vs robust strategies

---

## Dashboard Pages

| Page | URL | Description |
|------|-----|-------------|
| Dashboard | `/` | Overview, stats, recent runs |
| Runs | `/runs` | Searchable table of all backtests |
| Winners | `/winners` | Leaderboard of validated strategies |
| Heatmap | `/heatmap` | Strategy x Instrument matrix |
| Regimes | `/regimes` | Market regime timeline |
| Apex | `/apex` | Apex-specific leaderboards |

---

## Troubleshooting

### Dashboard shows "Loading..."
**Cause:** JavaScript chunks returning 400 errors
**Fix:** Rebuild dashboard:
```bash
ssh dora "cd ~/live/ralph-trades-v3/dashboard && pkill -f 'next-server' && rm -rf .next && ~/.bun/bin/bun run build && nohup ~/.bun/bin/bun run start > dashboard.log 2>&1 &"
```

### API returns 0 runs
**Cause:** `apex_potential_score` is NULL
**Fix:** Backfill:
```sql
UPDATE runs SET apex_potential_score = 
  COALESCE(apex_phase1_pr90, 0) * 100 + 
  COALESCE(apex_phase2_pr90, 0) * 100 + 
  COALESCE(apex_phase3_pr365, 0) * 100
WHERE apex_potential_score IS NULL;
```

### Engine stopped
**Check logs:**
```bash
ssh dora "tail -100 ~/live/ralph-trades-v3/engine/engine.log"
```

**Restart (Parallel Mode - V3.4.3):**
```bash
ssh dora "cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate && POSTGRES_PASSWORD='ralph' nohup python3 -m src.coordinator --workers 5 > engine.log 2>&1 &"
```

**Restart (Single Worker - Legacy):**
```bash
ssh dora "cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate && POSTGRES_PASSWORD='ralph' nohup python3 -m src.main > engine.log 2>&1 &"
```

---

## Local Testing Commands

Before deploying changes, test locally:

### API Testing
```bash
# Start API locally (requires DATABASE_URL)
cd api
DATABASE_URL='postgresql://ralph:ralph@69.30.247.103:5432/ralph' bun run src/index.ts

# In another terminal, test endpoints
curl -s 'http://localhost:4000/health' | jq
curl -s 'http://localhost:4000/api/stats' | jq
curl -s 'http://localhost:4000/api/leaderboard?limit=3' | jq '.winners[0]'
```

### Dashboard Testing
```bash
# Start dashboard locally
cd dashboard
bun run dev

# Open http://localhost:3000 in browser
# Test: Leaderboard loads, filters work, no console errors
```

### TypeScript Type Checking
```bash
cd api && bun run tsc --noEmit
cd dashboard && bun run tsc --noEmit
```

### Quick Validation Checklist
1. API `/health` returns `{"status":"ok"}`
2. `/api/leaderboard` returns winners (not empty)
3. Dashboard leaderboard shows data
4. No TypeScript errors

---

## Key Documentation

- `docs/INDEX.md` - **Documentation index (start here)**
- `docs/API_REFERENCE.md` - Full API endpoint documentation
- `docs/OPERATIONS.md` - Process management, deployment
- `docs/WINNER_MODEL.md` - Winner field definitions
- `docs/APEX_INTEGRATION.md` - Apex evaluation details
- `docs/INFRASTRUCTURE.md` - VPS and deployment
- `docs/V4_ROADMAP.md` - Future enhancements
