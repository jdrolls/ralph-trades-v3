# Ralph Trades V3 - Deployment Status

**Last Updated:** 2026-01-23 10:00 UTC  
**Status:** ✅ OPERATIONAL (V3.3.0 Robustness Upgrade)

---

## Current Performance

**Status: Fresh Start (V3.3 Reset)**

| Metric | Value |
|--------|-------|
| Total Runs | 0 |
| Passed Filters | 0 |
| Winners (DSR Validated) | 0 |
| Pass Rate | N/A |
| Win Rate (after DSR) | N/A |
| Runtime | ~3 minutes |
| Speed | ~4.5 runs/second |

---

## Services Running on VPS (69.30.247.103)

| Service | Status | Port | PID | Log File |
|---------|--------|------|-----|----------|
| PostgreSQL | ✅ Running | 5432 | System | `/var/log/postgresql/` |
| Ralph Engine | ✅ Running | N/A | Check with `ps aux \| grep python3` | `/tmp/ralph-engine.log` |
| Hono API | ✅ Running | 4000 | Systemd (`ralph-api`) | `journalctl --user -u ralph-api` |
| Next.js Dashboard | ✅ Running | 3000 | Systemd (`ralph-dashboard`) | `journalctl --user -u ralph-dashboard` |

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

### 1. NaN Handling in JSON
**Status:** ✅ RESOLVED (V3.2.4)
**Details:** Fixed serialization issues with NaN values in the API response.

### 2. Dashboard 0s on Load
**Status:** ✅ RESOLVED (V3.3)
**Details:** Environment variables are now properly handled by systemd service.

---

## Database Schema

**Tables:** 12  
**Instruments:** 17  
**Strategy Types:** 5  
**Regimes:** 4  

**Key Tables:**
- `runs` - Every backtest execution
- `winners` - DSR-validated strategies (Robustness First)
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
ps aux | grep -E '(python3 -m src.main)' | grep -v grep
systemctl --user status ralph-api
systemctl --user status ralph-dashboard

# Check database
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c 'SELECT COUNT(*) FROM runs;'

# Check API
curl http://localhost:4000/api/stats
```

### View Logs
```bash
# Engine logs
ssh dora "tail -f /tmp/ralph-engine.log"

# API logs
ssh dora "journalctl --user -u ralph-api -f"

# Dashboard logs
ssh dora "journalctl --user -u ralph-dashboard -f"
```

### Restart Services
```bash
# Restart Engine (Manual nohup)
ssh dora "pkill -f 'python3 -m src.main' && cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate && POSTGRES_PASSWORD='ralph' nohup python3 -m src.main > /tmp/ralph-engine.log 2>&1 &"

# Restart API (Systemd)
ssh dora "systemctl --user restart ralph-api"

# Restart Dashboard (Systemd)
ssh dora "systemctl --user restart ralph-dashboard"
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

**Deployment completed:** 2026-01-23  
**Next review:** 2026-01-24
