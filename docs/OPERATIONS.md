# Ralph Trades V3.8 - Operations Guide

## Process Management

### VPS Services

| Service | Command | Port | Log Location |
|---------|---------|------|--------------|
| **Coordinator** | `python3 -m src.coordinator --workers 4` | N/A | `/tmp/ralph-coordinator.log` |
| **API** | `bun run src/index.ts` | 4000 | `/tmp/ralph-api.log` |
| **Dashboard** | `bun run server.ts` | 3000 | (Next.js logs) |

### Starting Services (Correct Order)

```bash
# 1. Clear Python cache (important after code changes!)
find ~/live/ralph-trades-v3/engine -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null

# 2. Kill existing processes
pkill -9 -f 'python.*src.coordinator'
pkill -9 -f 'python.*src.main'
pkill -f 'bun.*index.ts'

# 3. Start coordinator (spawns workers automatically)
cd ~/live/ralph-trades-v3/engine
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' nohup python3 -m src.coordinator --workers 4 > /tmp/ralph-coordinator.log 2>&1 &

# 4. Start API
cd ~/live/ralph-trades-v3/api
nohup ~/.bun/bin/bun run src/index.ts > /tmp/ralph-api.log 2>&1 &
```

### CRITICAL: Coordinator vs Main

- **`src.coordinator --workers 4`**: Multi-process mode with 2 discovery + 2 refinement workers
- **`src.main`**: Single-process mode (for debugging only)
- **Always use coordinator in production** - workers are spawned as child processes
- **After code changes**: Must kill ALL coordinator workers (they cache old code)

### Verifying Services

```bash
# Check all Python processes (should see coordinator + 4-5 workers)
ps aux | grep python | grep -v grep | grep -v unattended

# Check API is running
curl -s http://localhost:4000/api/leaderboard?limit=1 | jq '.pagination.total'

# Check coordinator log for errors
tail -100 /tmp/ralph-coordinator.log | grep -E 'error|exception|failed'
```

---

## Deployment Checklist

After making code changes:

### Pre-Deploy (Local Testing)

1. [ ] **API changes**: Run API locally and test affected endpoints
   ```bash
   cd api
   DATABASE_URL='postgresql://ralph:ralph@69.30.247.103:5432/ralph' bun run src/index.ts
   # Test: curl 'http://localhost:4000/api/leaderboard?limit=3' | jq
   ```

2. [ ] **Dashboard changes**: Run dashboard locally
   ```bash
   cd dashboard && bun run dev
   # Test: Open http://localhost:3000, verify changes work
   ```

3. [ ] **TypeScript**: No type errors
   ```bash
   cd api && bun run tsc --noEmit
   cd dashboard && bun run tsc --noEmit
   ```

4. [ ] **Python changes**: Run Python syntax check
   ```bash
   cd engine && python3 -m py_compile src/main.py src/coordinator.py
   ```

### Deploy Steps

5. [ ] Sync files to VPS: `rsync -avz ... dora:~/live/ralph-trades-v3/`
6. [ ] Clear Python cache on VPS
7. [ ] Kill ALL coordinator workers (not just main process)
8. [ ] Restart coordinator
9. [ ] Restart API if API code changed
10. [ ] Verify with test query
11. [ ] Check logs for errors

---

## Common Issues

### "Winners showing 0 trades/day"
- Check if `trades_per_tradeable_day` is NULL in database
- API uses COALESCE with fallback - if NULL, falls back to calculated value
- Run audit script to disqualify non-compliant winners

### "Changes not taking effect"
- Coordinator workers cache Python modules at startup
- MUST kill all workers and restart, not just main process
- Clear `__pycache__` directories

### "Unconsumed column names" error
- ORM model is out of sync with database schema
- Add missing columns to `engine/src/database/models.py`
- See DATABASE_REFERENCE.md for current schema
