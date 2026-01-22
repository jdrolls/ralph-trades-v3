# Ralph Trades V3 - Quick Start Guide

**For:** Jonathan Rhoades  
**Created:** 2026-01-22

---

## What Is Ralph V3?

Ralph Trades V3 is a **self-learning strategy discovery engine** that:

1. **Remembers** every backtest (successes AND failures)
2. **Learns** which strategies work in which market conditions
3. **Adapts** its search using Bayesian Optimization and Thompson Sampling
4. **Validates** winners with Deflated Sharpe Ratio to prevent false positives

**Key Innovation:** Instead of random search, Ralph V3 uses machine learning to focus compute on high-probability areas and avoid testing the same failures repeatedly.

---

## Current Status (2026-01-22)

✅ **OPERATIONAL** on VPS (69.30.247.103)

**Performance (First 3 Minutes):**
- 831 backtests completed
- 159 passed initial filters (19% pass rate)
- 142 validated winners (17% win rate after DSR)
- Top winner: Deflated Sharpe 4.31

**Best Strategies:**
1. Trend following on MNQ (Sharpe 5.26, DSR 4.31)
2. Donchian breakout on YM (Sharpe 4.72, DSR 4.13)
3. Opening Range on MYM (Sharpe 4.59, DSR 3.79)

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
ssh dora "tail -f /tmp/ralph-engine.log"
```

### Restart Everything
```bash
ssh dora "bash ~/live/ralph-trades-v3/scripts/restart_all.sh"
```

### Query Database
```bash
ssh dora "PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph"
```

**Useful Queries:**
```sql
-- Total runs
SELECT COUNT(*) FROM runs;

-- Winners by strategy
SELECT strategy_type_id, COUNT(*) FROM winners GROUP BY strategy_type_id;

-- Top 10 winners
SELECT strategy_type_id, instrument_id, sharpe_ratio, deflated_sharpe 
FROM winners ORDER BY deflated_sharpe DESC LIMIT 10;

-- Heatmap
SELECT * FROM heatmap_data;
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
The **Multi-Armed Bandit** decides which strategy type to test next:
- Strategies that have worked get more trials (exploitation)
- Uncertain strategies get occasional trials (exploration)
- Each (strategy, instrument, regime) combo has its own probability

### 3. Parameter Optimization (Bayesian)
Within a strategy type, **Gaussian Process** models the performance surface:
- Suggests parameters likely to beat the current best
- Avoids testing parameters near known failures
- Marks space as "exhausted" after 500 observations

### 4. Deduplication
Before running a backtest:
- Hash the (strategy, instrument, parameters, regime)
- Check if this exact combo was tested before
- Skip if duplicate

### 5. Validation (Deflated Sharpe Ratio)
When a strategy passes filters:
- Calculate how many trials were needed to find it
- Raise the bar based on trial count (prevents false positives)
- Only save if Sharpe > minimum_required(n_trials)

---

## Dashboard Pages

| Page | URL | Description |
|------|-----|-------------|
| Dashboard | `/` | Overview, stats, heatmap, recent winners |
| Runs | `/runs` | Searchable table of all backtests |
| Heatmap | `/heatmap` | Strategy × Instrument win rate matrix |
| Winners | `/winners` | Leaderboard of validated strategies |
| Regimes | `/regimes` | Current market regime classifications |

---

## Troubleshooting

### Dashboard shows 0s
**Cause:** API URL not set correctly or CORS issue  
**Fix:** Restart dashboard with correct API URL:
```bash
ssh dora "pkill -f 'next dev' && cd ~/live/ralph-trades-v3/dashboard && NEXT_PUBLIC_API_URL='http://69.30.247.103:4000' ~/.bun/bin/bun run dev > /tmp/ralph-dashboard.log 2>&1 &"
```

### Engine stopped
**Check logs:**
```bash
ssh dora "tail -100 /tmp/ralph-engine.log"
```

**Restart:**
```bash
ssh dora "cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate && POSTGRES_PASSWORD='ralph_v3_secret' nohup python3 -m src.main > /tmp/ralph-engine.log 2>&1 &"
```

### Database connection failed
**Check PostgreSQL:**
```bash
ssh dora "echo 'Acidfree1!' | sudo -S systemctl status postgresql"
```

**Restart if needed:**
```bash
ssh dora "echo 'Acidfree1!' | sudo -S systemctl restart postgresql"
```

---

## What's Next?

See `docs/V4_ROADMAP.md` for future enhancements:
- Telegram notifications
- Google Sheets integration
- LLM-powered research module
- NinjaTrader auto-deployment

---

**For detailed documentation, see:**
- `docs/PLAN.md` - Full architecture
- `docs/EXTENDING.md` - How to add instruments/strategies/regimes
- `docs/DEPLOYMENT_STATUS.md` - Current deployment details
- `docs/V4_ROADMAP.md` - Future enhancements
