# Ralph Trades V3 - Quick Start Guide


---

## What Is Ralph V3?

Ralph Trades V3 is a **self-learning strategy discovery engine** that:

1. **Discovers** promising strategies via Bayesian optimization
2. **Explores** multiple timeframes (1m, 5m, 15m) automatically (V3.8)
3. **Validates** winners against Apex Trader Funding evaluation criteria
4. **Refines** winners with dense ±30% local optimization
5. **Exports** to NinjaTrader C# code

---

## Current Status

**OPERATIONAL** on VPS (38.247.148.8)

| Metric | Value |
|--------|-------|
| Version | V5.1.1 (Dual-Mode Engine, Strategy Detail Page) |
| Total Strategies | 15 |
| Timeframes Explored | 1m, 5m, 15m |
| Engine Workers | 16 parallel |
| Run Distribution | 41% fast (<1s), 24% medium, 35% full Apex |
| Throughput | ~14 runs/minute (~840/hour) |

---

## Access

| Service | URL |
|---------|-----|
| **Dashboard** | http://38.247.148.8:3000 |
| **Dashboard (via Cloudflare)** | https://ralph.rhds.dev |
| **API** | http://38.247.148.8:4000 |

---

## Quick Commands

### Check Status
```bash
ssh ralph-live "curl -s http://localhost:4000/api/stats | python3 -m json.tool"
```

### View Live Logs
```bash
ssh ralph-discovery "tail -f ~/live/ralph-trades-v3/engine/engine.log"
```

### Query Database
```bash
ssh ralph-live "PGPASSWORD='ralph' psql -h 127.0.0.1 -U ralph -d ralph"
```

**Useful Queries:**
```sql
-- Total runs
SELECT COUNT(*) FROM runs;

-- Winners by timeframe (V3.8)
SELECT base_timeframe, COUNT(*) 
FROM winners 
GROUP BY base_timeframe;

-- Top 10 by potential score
SELECT strategy_type_id, instrument_id, base_timeframe, apex_potential_score
FROM runs 
WHERE apex_potential_score IS NOT NULL
ORDER BY apex_potential_score DESC 
LIMIT 10;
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
- **V3.8:** Also suggests optimal base timeframe (1m, 5m, or 15m)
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

---

## V3.8 Timeframe Exploration

The engine now automatically explores different base timeframes:

### How It Works
1. Bayesian optimizer includes `base_timeframe` as a categorical hyperparameter
2. Engine suggests parameters like `{period: 20, tp_ticks: 60, base_timeframe: "5m"}`
3. Data loader resamples 1m data to the suggested timeframe
4. Results include timeframe in database and API responses

### Configuration
```bash
# Enable timeframe exploration (default: true)
export RALPH_TIMEFRAME_EXPLORATION=true

# Timeframes to explore (default: 1m,5m,15m)
export RALPH_EXPLORATION_TIMEFRAMES=1m,5m,15m
```

### Dashboard Display
- **Leaderboard:** TF column shows base timeframe or multi-TF badge
- **Explorer:** TF badge on each winner card
- **Strategy Detail:** TF badge in header

---

## Dashboard Pages

| Page | URL | Description |
|------|-----|-------------|
| Dashboard | `/` | Overview, stats, recent runs |
| Leaderboard | `/leaderboard` | Category and individual view with TF column |
| Explorer | `/explorer` | Winner cards with TF badges |
| Strategy Detail | `/explorer/[id]` | Full details including TF badge |
| About | `/about` | System information and architecture |
| Learning | `/learning` | Learning analytics and bandit visualizations |
| Live Overview | `/live` | Live trading status and controls |
| Live Strategies | `/live/strategies` | Enable/disable winners for live trading |
| Live Accounts | `/live/accounts` | Manage Tradovate SIM accounts |
| Live Positions | `/live/positions` | Position monitor with flatten controls |

---

## Live Trading (V4.1)

The live trading system uses IBKR for market data and CrossTrade (NinjaTrader webhooks) for order execution across multiple sim accounts. For full operational procedures — starting/stopping the executor, managing strategies, contract rolls, and troubleshooting — see [RUNBOOK.md](RUNBOOK.md).

**Quick check:**
```bash
# Is the live executor running?
ssh ralph-live "ps aux | grep src.live | grep -v grep"

# Recent live positions
ssh ralph-live "PGPASSWORD='ralph' psql -h 127.0.0.1 -U ralph -d ralph -c \"SELECT * FROM live_positions ORDER BY opened_at DESC LIMIT 5;\""
```

---

## Troubleshooting

### Dashboard shows "Loading..."
**Cause:** JavaScript chunks returning 400 errors
**Fix:** Rebuild dashboard via systemd:
```bash
ssh ralph-live "systemctl --user restart ralph-dashboard"
```

Or manual rebuild:
```bash
ssh ralph-live "cd ~/live/ralph-trades-v3/dashboard && rm -rf .next && ~/.bun/bin/bun run build && systemctl --user restart ralph-dashboard"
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
**Check status:**
```bash
ssh ralph-discovery "systemctl --user status ralph-engine"
```

**View logs:**
```bash
ssh ralph-discovery "journalctl --user -u ralph-engine -n 100"
```

**Restart (user-level systemd):**
```bash
ssh ralph-discovery "systemctl --user restart ralph-engine"
```

> **⚠️ Never use `sudo systemctl` for ralph-engine!** See KNOWN_ISSUES.md for why.

### Timeframe data not showing (V3.8)
**Cause:** Migration not run
**Fix:**
```bash
ssh ralph-live "PGPASSWORD='ralph' psql -h 127.0.0.1 -U ralph -d ralph -f ~/live/ralph-trades-v3/scripts/migrate_v3-8_timeframe.sql"
```

---

## Local Development

### API Testing
```bash
# Start API locally (requires DATABASE_URL)
cd api
DATABASE_URL='postgresql://ralph:ralph@38.247.148.8:5432/ralph' bun run src/index.ts

# Test endpoints
curl -s 'http://localhost:4000/health' | jq
curl -s 'http://localhost:4000/api/leaderboard?limit=3' | jq '.winners[0] | {name, base_timeframe}'
```

### Dashboard Testing
```bash
cd dashboard
bun run dev
# Open http://localhost:3000
```

### TypeScript Type Checking
```bash
cd api && bun run tsc --noEmit
cd dashboard && bun run tsc --noEmit
```

---

## Key Documentation

| Document | Purpose |
|----------|---------|
| `docs/INDEX.md` | **Documentation hub - start here** |
| `docs/PROJECT_OVERVIEW.md` | Full architecture |
| `docs/RUNBOOK.md` | Operations playbook (includes live executor, deploy scripts) |
| `docs/API_REFERENCE.md` | API endpoints |
| `docs/DATABASE_REFERENCE.md` | Schema reference |
| `docs/EXTENDING.md` | Adding strategies (single-TF, multi-TF) |
| `AGENTS.md` | AI agent entry point |
