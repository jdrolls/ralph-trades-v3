# Ralph Trades V3 - Deployment Status

**Last Updated:** 2026-01-24  
**Status:** OPERATIONAL (V3.4.3 - Parallel Performance Edition)

---

## Current Performance

| Metric | Value |
|--------|-------|
| Total Runs | 4,453+ |
| Apex Winners (score >= 200) | 196+ |
| DSR-Validated Winners | 246+ |
| Pass Rate | ~5.5% |
| Engine CPU | ~350% (5 workers) |
| Speed | ~30 runs/second (parallel) |
| Throughput Improvement | 9x vs single worker |

---

## Services Running on VPS (69.30.247.103)

| Service | Status | Port | Process | Log |
|---------|--------|------|---------|-----|
| PostgreSQL | Running | 5432 | System service | `/var/log/postgresql/` |
| Engine | Running | N/A | `python3 -m src.coordinator` (5 workers) | `engine/engine.log` |
| API | Running | 4000 | `bun run src/index.ts` | `api/api.log` |
| Dashboard | Running | 3000 | `next-server` (production) | `dashboard/dashboard.log` |

---

## Access URLs

| Service | URL | Status |
|---------|-----|--------|
| Dashboard | http://69.30.247.103:3000 | Accessible |
| API | http://69.30.247.103:4000 | Accessible |
| API Health | http://69.30.247.103:4000/health | Returns `{"status":"ok"}` |
| API Stats | http://69.30.247.103:4000/api/stats | Returns live data |

---

## Database Credentials

| Field | Value |
|-------|-------|
| Host | localhost |
| Port | 5432 |
| Database | ralph |
| User | ralph |
| Password | ralph |

---

## Key V3.4.3 Changes

### 1. Parallel Workers
- Multi-process execution via coordinator
- 5 workers = ~9x throughput improvement
- Graceful shutdown with signal handling
- Worker health monitoring

### 2. Tiered Evaluation
- Quick backtest first (no robustness)
- Only run robust backtest if Sharpe > 0.5
- Saves ~200% compute on low-potential strategies

### 3. Reduced Latency
- Sleep reduced from 100ms to 10ms
- Periodic bandit sync (every 100 runs)
- Database connection pool increased (5→20)

### 4. Database Indexes
- Added indexes on `strategy_type_id`, `instrument_id`, `created_at`
- Added `worker_id` column to track which worker found strategy

## Key V3.3 Changes (Inherited)

### 1. Apex Potential Score
- Continuous score (0-300) instead of binary pass/fail
- Formula: `phase1_pr90*100 + phase2_pr90*100 + phase3_pr365*100`
- Enables gradient-based optimization

### 2. Phase 3 Updated
- Now tests $800 mini-cycles (not $3,200 survival)
- 8 days minimum, 30% consistency rule
- More realistic for income phase validation

### 3. Production Build
- Dashboard runs as production build (`bun run build && bun run start`)
- Fixes 400 errors on JavaScript chunks
- Faster page loads

### 4. Data Lake
- All trades saved to Parquet files
- Location: `data/results/{YYYY}/{MM}/{DD}/{run_id}.parquet`
- Enables re-scoring without re-running backtests

---

## Operational Commands

### Check Status
```bash
ssh dora

# Check all services
ps aux | grep -E '(python3 -m src.main|bun run|next-server)' | grep -v grep

# Check database
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c 'SELECT COUNT(*) FROM runs;'

# Check API
curl http://localhost:4000/api/stats
```

### View Logs
```bash
# Engine
ssh dora "tail -f ~/live/ralph-trades-v3/engine/engine.log"

# API
ssh dora "tail -f ~/live/ralph-trades-v3/api/api.log"

# Dashboard
ssh dora "tail -f ~/live/ralph-trades-v3/dashboard/dashboard.log"
```

### Restart Services
```bash
# Restart Engine (Parallel Mode - Recommended)
ssh dora "pkill -f 'python3 -m src'; cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate && POSTGRES_PASSWORD='ralph' nohup python3 -m src.coordinator --workers 5 > engine.log 2>&1 &"

# Restart Engine (Single Worker - Legacy)
ssh dora "pkill -f 'python3 -m src.main'; cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate && POSTGRES_PASSWORD='ralph' nohup python3 -m src.main > engine.log 2>&1 &"

# Restart API
ssh dora "pkill -f 'bun run src/index.ts'; cd ~/live/ralph-trades-v3/api && nohup ~/.bun/bin/bun run src/index.ts > api.log 2>&1 &"

# Rebuild and Restart Dashboard
ssh dora "pkill -f 'next-server'; cd ~/live/ralph-trades-v3/dashboard && rm -rf .next && ~/.bun/bin/bun run build && nohup ~/.bun/bin/bun run start > dashboard.log 2>&1 &"
```

**Note:** Use full path `~/.bun/bin/bun` for non-login SSH shells.

---

## Backfill Commands

If `apex_potential_score` is NULL for existing runs:
```sql
UPDATE runs SET apex_potential_score = 
  COALESCE(apex_phase1_pr90, 0) * 100 + 
  COALESCE(apex_phase2_pr90, 0) * 100 + 
  COALESCE(apex_phase3_pr365, 0) * 100
WHERE apex_potential_score IS NULL;
```

---

## Next Steps

1. Run parallel mode for 24+ hours to verify stability
2. Monitor worker CPU distribution across 6 cores
3. Review winners quality with higher throughput
4. Add Telegram notifications (see V4_ROADMAP.md)
5. Integrate real backtest data (DataBento)

---

## Files & Locations

| Component | Local Path | VPS Path |
|-----------|------------|----------|
| Project Root | `~/live/ralph-trades-v3/` | `~/live/ralph-trades-v3/` |
| Engine | `engine/` | Synced via Syncthing |
| API | `api/` | Synced via Syncthing |
| Dashboard | `dashboard/` | Synced via Syncthing |
| Database | N/A | PostgreSQL 16 |
| Data Lake | `data/results/` | Synced via Syncthing |

---

**Deployment completed:** 2026-01-24  
**Next review:** 2026-01-25
