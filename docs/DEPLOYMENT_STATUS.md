# Ralph Trades V3 - Deployment Status

**Last Updated:** 2026-01-22 02:10 UTC  
**Status:** ✅ OPERATIONAL

---

## Current Performance

| Metric | Value |
|--------|-------|
| Total Runs | 825+ |
| Passed Filters | 158+ |
| Winners (DSR Validated) | 141+ |
| Pass Rate | 19.2% |
| Win Rate (after DSR) | 17.1% |
| Runtime | ~3 minutes |
| Speed | ~4.5 runs/second |

---

## Services Running on VPS (69.30.247.103)

| Service | Status | Port | PID | Log File |
|---------|--------|------|-----|----------|
| PostgreSQL | ✅ Running | 5432 | System | `/var/log/postgresql/` |
| Ralph Engine | ✅ Running | N/A | Check with `ps aux \| grep python3` | `/tmp/ralph-engine.log` |
| Hono API | ✅ Running | 4000 | Check with `ps aux \| grep bun` | `/tmp/ralph-api.log` |
| Next.js Dashboard | ✅ Running | 3000 | Check with `ps aux \| grep next` | `/tmp/ralph-dashboard.log` |

---

## Access URLs

| Service | URL | Status |
|---------|-----|--------|
| Dashboard | http://69.30.247.103:3000 | ✅ Accessible |
| API | http://69.30.247.103:4000 | ✅ Accessible |
| API Health | http://69.30.247.103:4000/health | ✅ Returns `{"status":"ok"}` |
| API Stats | http://69.30.247.103:4000/api/stats | ✅ Returns live data |

---

## Known Issues

### 1. Dashboard Shows 0s on First Load
**Issue:** Dashboard API calls may fail on first load due to environment variable not being picked up by Next.js dev server.

**Workaround:** Refresh the page or restart dashboard with:
```bash
ssh dora "pkill -f 'next dev' && cd ~/live/ralph-trades-v3/dashboard && NEXT_PUBLIC_API_URL='http://69.30.247.103:4000' ~/.bun/bin/bun run dev > /tmp/ralph-dashboard.log 2>&1 &"
```

**Permanent Fix:** Build production version instead of dev server (Phase 8).

### 2. Winners Table Has Numpy Serialization Warnings
**Issue:** Log shows `TypeError: Object of type int64 is not JSON serializable` but data is actually being saved correctly.

**Impact:** None - data saves successfully, just noisy logs.

**Fix:** Already implemented `convert_numpy_types()` function, but some edge cases remain.

---

## Database Schema

**Tables:** 12  
**Instruments:** 17  
**Strategy Types:** 5  
**Regimes:** 4  

**Key Tables:**
- `runs` - Every backtest execution (825+ rows)
- `winners` - DSR-validated strategies (141+ rows)
- `bandit_weights` - Thompson Sampling state
- `optimizer_state` - Bayesian optimizer checkpoints
- `regime_history` - Daily regime classifications

---

## Operational Commands

### Check Status
```bash
# SSH to VPS
ssh dora

# Check all services
ps aux | grep -E '(python3 -m src.main|bun run|next dev)' | grep -v grep

# Check database
PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph -c 'SELECT COUNT(*) FROM runs;'

# Check API
curl http://localhost:4000/api/stats
```

### View Logs
```bash
# Engine logs
ssh dora "tail -f /tmp/ralph-engine.log"

# API logs
ssh dora "tail -f /tmp/ralph-api.log"

# Dashboard logs
ssh dora "tail -f /tmp/ralph-dashboard.log"
```

### Restart Services
```bash
# Restart Engine
ssh dora "pkill -f 'python3 -m src.main' && cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate && POSTGRES_PASSWORD='ralph_v3_secret' nohup python3 -m src.main > /tmp/ralph-engine.log 2>&1 &"

# Restart API
ssh dora "pkill -f 'bun run src/index.ts' && cd ~/live/ralph-trades-v3/api && DATABASE_URL='postgres://ralph:ralph_v3_secret@localhost:5432/ralph' nohup ~/.bun/bin/bun run src/index.ts > /tmp/ralph-api.log 2>&1 &"

# Restart Dashboard
ssh dora "pkill -f 'next dev' && cd ~/live/ralph-trades-v3/dashboard && NEXT_PUBLIC_API_URL='http://69.30.247.103:4000' nohup ~/.bun/bin/bun run dev > /tmp/ralph-dashboard.log 2>&1 &"
```

---

## Next Steps

1. **Monitor for 24 hours** - Let the engine run and collect data
2. **Review winners** - Check if strategies make sense
3. **Phase 6** - Add Telegram notifications (see V4_ROADMAP.md)
4. **Phase 7** - Add research module when spaces exhausted (see V4_ROADMAP.md)
5. **Production Build** - Build Next.js for production instead of dev server

---

## Files & Locations

| Component | Local Path | VPS Path |
|-----------|------------|----------|
| Project Root | `~/live/ralph-trades-v3/` | `~/live/ralph-trades-v3/` |
| Documentation | `docs/` | Synced via Syncthing |
| Engine | `engine/` | Synced via Syncthing |
| API | `api/` | Synced via Syncthing |
| Dashboard | `dashboard/` | Synced via Syncthing |
| Database | N/A | `/var/lib/postgresql/16/main/` |

---

**Deployment completed:** 2026-01-22  
**Next review:** 2026-01-23
