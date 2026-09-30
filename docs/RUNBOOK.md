# Ralph Trades V3 - Operations Runbook


This runbook documents operational procedures for Ralph Trades V3. Use this as the primary reference for starting, stopping, monitoring, and troubleshooting the system.

---

## Quick Reference

| Action | Command |
|--------|---------|
| SSH to VPS | `ssh ralph-live` (money path) · `ssh ralph-discovery` (engine) |
| Check if running | `ps aux \| grep coordinator \| grep -v grep` |
| **Health Check** | See "Health Check" below |
| **Timer smoke-audit** | **Scheduled** — `ralph-timer-smoke-audit.timer`, daily 12:20 UTC on BOTH boxes, `--telegram`, FAIL pages at WARNING (#1421). Manual re-run: `bash scripts/smoke-audit-timers.sh {live\|discovery}`. See [TIMER_SMOKE_AUDIT.md](TIMER_SMOKE_AUDIT.md) |
| Start engine | `systemctl --user start ralph-engine` |
| Stop engine | `systemctl --user stop ralph-engine` |
| **Atomic Restart** | See "Atomic Restart" below |
| View engine logs | `journalctl --user -u ralph-engine -f` |
| Check API | `systemctl --user status ralph-api` |
| Start API | `systemctl --user start ralph-api` |
| DB connect | `PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph` |

### Dashboard Metrics Explained

The dashboard shows two different run counters:

| Metric | Meaning | Why It Changes |
|--------|---------|----------------|
| **Total Runs** | All-time cumulative count | Always increases |
| **+X today** | Rolling 24-hour window | Decreases if recent throughput is lower than 24h ago |

**Note:** The "+X today" counter is a rolling 24-hour window, not a calendar day. It shows runs from `NOW() - 24 hours` to `NOW()`. If throughput drops (e.g., from 300 to 30 runs/hour), the counter will decrease as high-throughput hours roll out of the window.

### Health Check (Run This First)

Before investigating any performance issue, verify system health:

```bash
# Check process count (should be 13: 1 coordinator + 5 eval + 7 PA)
# V5.1.3: Worker count is dynamic (memory-aware scaling may adjust)
ssh ralph-discovery "ps aux | grep coordinator | grep -v grep | wc -l"

# Check cgroup memory (should be < 24 GB budget)
ssh ralph-discovery "awk '{printf \"%.1f GB\n\", \$1/1024/1024/1024}' /sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/ralph-engine.service/memory.current"

# Check recent throughput (should be ~150-250 runs/hour with 12 workers)
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"SELECT DATE_TRUNC('hour', run_timestamp) as hour, COUNT(*) as runs FROM runs WHERE run_timestamp > NOW() - INTERVAL '3 hours' GROUP BY hour ORDER BY hour DESC;\""

# Check API is responding
ssh ralph-live "curl -s http://localhost:4000/api/stats | jq '{total_runs, runs_today}'"
```

**If process count varies:** V5.1.3 memory-aware scaling adjusts worker count automatically. Check `memory_pressure` or `memory_headroom` log entries in `engine.log`.

**If throughput is <100 runs/hour:** Check for errors in logs

### Dark-Follower Copier Liveness

`ralph-dark-follower-liveness.timer` runs on `ralph-live` and pages when a
copy-trade follower has a fresh NinjaTrader snapshot but no same-session mirror
fills after its master has filled. The default threshold is **one matched master
fill**; thin-volume sessions must not wait for a second fill before declaring the
copier dark. `DARK_FOLLOWER_MIN_MASTER_FILLS` remains available as an explicit
override.

```bash
ssh ralph-live "systemctl --user status ralph-dark-follower-liveness.timer"
ssh ralph-live "cd ~/live/ralph-trades-v3 && engine/.venv/bin/python3 scripts/dark_follower_liveness.py"
```

After repairing NinjaTrader copier mappings, confirm positions are flat before
re-arming the mappings, then run the monitor once. A healthy monitor run may
still report a dark follower until a new mirrored fill proves the copier path is
working; do not treat configuration presence alone as recovery evidence.

### Atomic Restart (Recommended for AI Agents)

Use separate SSH commands — chaining with `&&` fails because `systemctl stop` can timeout on long-running engines, causing exit 255:

```bash
# Step 1: Stop (may take 60-90s, systemd handles SIGKILL on timeout)
ssh ralph-discovery "systemctl --user stop ralph-engine"

# Step 2: Start
ssh ralph-discovery "systemctl --user start ralph-engine"

# Step 3: Verify (wait for workers to fork)
sleep 10 && ssh ralph-discovery "ps aux | grep coordinator | grep -v grep | wc -l"
# Expect: 17 (1 coordinator + 16 workers)
```

Expected output: `17` (1 coordinator + 16 workers)

### Post-Restart Verification Checklist

After any restart, verify these items:

```bash
# 1. Check processes running (should see coordinator + workers)
ssh ralph-discovery "ps aux | grep coordinator | grep -v grep | wc -l"
# Expected: 17 (1 coordinator + 16 workers)

# 2. Check strategy count loaded
ssh ralph-discovery "tail -50 ~/live/ralph-trades-v3/engine/engine.log | grep loaded_strategy_types"
# Expected: loaded_strategy_types count=15 (or current count)

# 3. Check runs are executing
ssh ralph-discovery "tail -20 ~/live/ralph-trades-v3/engine/engine.log | grep run_started"
# Expected: Recent run_started entries

# 4. Check for errors
ssh ralph-discovery "tail -50 ~/live/ralph-trades-v3/engine/engine.log | grep -i error"
# Expected: No critical errors

# 5. Check for duplicate services (CRITICAL - prevents zombie issue)
ssh ralph-discovery "sudo systemctl status ralph-engine 2>/dev/null | head -3 || echo 'System service not found (good)'"
# Expected: "System service not found" OR "inactive (dead)"
```

---

## Starting Engine

**User-level Systemd (Standard Method)**
```bash
ssh ralph-discovery "systemctl --user restart ralph-engine"
```

**Manual Fallback (if systemd fails)**
```bash
# Kill stray coordinators first, then let systemd start cleanly
ssh ralph-discovery 'pkill -u root -f "src.coordinator"; true'
ssh ralph-discovery 'systemctl --user start ralph-engine'
```

> **⚠️ NEVER use `nohup` to start the engine manually** — processes started outside systemd escape
> cgroup tracking and will NOT be killed by future `systemctl stop` or `restart` commands,
> causing zombie accumulation (13 coordinators = load avg 22+, dashboard timeouts). This occurred
> on 2026-04-16. The service now has `ExecStartPre` to clean up strays, but the safest path is
> always `systemctl --user restart ralph-engine`.
>
> **Also NEVER** use system-level systemd (`sudo systemctl`) for ralph-engine — a disabled system
> service exists at `/etc/systemd/system/ralph-engine.service`. Always use `systemctl --user`.

**Note:** User-level systemd does NOT require a password. Current config: 12 workers.

---

## Stopping Engine

```bash
ssh ralph-discovery "systemctl --user stop ralph-engine"
```

---

## Checking Engine Health

```bash
# Check if running
ssh ralph-discovery "systemctl --user status ralph-engine | head -10"

# Check logs (recent)
ssh ralph-discovery "journalctl --user -u ralph-engine --since '5 minutes ago' | tail -30"

# Check for errors
ssh ralph-discovery "journalctl --user -u ralph-engine --since '5 minutes ago' | grep -i 'error\|exception' | head -10"

# Check run completion rate
ssh ralph-discovery "journalctl --user -u ralph-engine --since '1 minute ago' | grep 'run_completed' | wc -l"
```

---

## Common Troubleshooting

### "Dimensions of point ... and space ... do not match"

**Cause:** Stale optimizer states with old parameter schemas.

**Fix:**
```bash
# Cross-host: the engine runs on ralph-discovery, but the DB (and psql) live on ralph-live.
# TRUNCATE on ralph-live directly (-h 127.0.0.1); stop/start the engine on ralph-discovery.
ssh ralph-discovery "systemctl --user stop ralph-engine"
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c 'TRUNCATE optimizer_state;'"
ssh ralph-discovery "systemctl --user start ralph-engine"
```

### Bandit Weights Not Recording (0 rows)

**Check:** `SELECT COUNT(*) FROM bandit_weights;`

**Possible causes:**
1. Dimension mismatch errors preventing runs from completing (see above)
2. Bandit success criteria not matching any runs (check thresholds in main.py)

### Strategy Distribution Heavily Skewed

**Check:**
```sql
SELECT strategy_type_id, COUNT(*) as runs
FROM runs WHERE run_timestamp > NOW() - INTERVAL '1 hour'
GROUP BY strategy_type_id ORDER BY runs DESC;
```

If one strategy has >50% of runs:
1. Check bandit weights: `SELECT * FROM bandit_weights ORDER BY total_wins DESC;`
2. If heavily skewed, consider: `TRUNCATE bandit_weights;`

### Postgres `idle in transaction` lock pile-up (DDL on live tables hangs)

**Symptom:** an `ALTER TABLE live_strategies` / `CREATE TRIGGER` / migration hangs
indefinitely and the live executor stalls behind it. Root cause is usually a leaked
backend sitting `idle in transaction` holding an `AccessShareLock` the DDL's
`ACCESS EXCLUSIVE` request queues behind (and that pending request then blocks every
reader/writer behind it). See GOTCHAS #95 for the full apply procedure.

**Find the holder:**
```sql
SELECT pid, state, now()-state_change AS idle_for, left(query,60)
FROM pg_stat_activity
WHERE state = 'idle in transaction'
ORDER BY idle_for DESC;
```
`SELECT pg_terminate_backend(<pid>)` any long idle-in-transaction holder — its
uncommitted work rolls back (for diagnostic tables like `winner_score_history` that
is harmless and recomputes on the next refresh).

**Root fixes (shipped in #533) — producer hygiene is the cure, the timeout is a backstop:**
1. **Producer hygiene (the fix)** — the `winner_score_history` writers no longer hold a
   transaction open across backtest compute: `refresh_winner_scores.py` computes ALL
   scores before opening the persist transaction (and SAVEPOINTs each winner), and
   `bulk_refresh_winners.py` commits per-winner so the connection returns to `idle`
   (not `idle in transaction`) during each backtest. **Standing invariant for any new
   backtest-driven scorer:** load → compute with NO DB session open → persist in a
   short transaction (or commit per-winner). Never hold a transaction across compute.
2. **Server-side backstop (defense-in-depth)** — `idle_in_transaction_session_timeout
   = '30min'` on the dora Postgres auto-rolls-back any session left idle inside a
   transaction. Per-idle-gap timer; never touches `active` backtests/scorers. 30min
   (not 10min) clears any legitimate single-backtest idle gap with margin while still
   killing the 55-min abandoned-leak class. Apply (after market close) with
   `scripts/ops_2026-06-09_idle_in_transaction_timeout.sql`. Verify: a fresh
   `psql -c "SHOW idle_in_transaction_session_timeout;"` returns `30min`.
   **Not yet hardened:** `edge_validate.py` (live P1 cron) and `firm_score_worker.py`
   still hold `idle in transaction` across a backtest and rely on the backstop until a
   follow-up refactors them to precompute-then-persist.

### Flat-book Postgres restart (e.g. enabling pg_stat_statements, #1824)

`shared_preload_libraries` changes require a full postgres restart, which is
forbidden while any `live_positions` row has `closed_at IS NULL` — a restart
severs the live executor's connections. The book reliably flattens during the
21:00–22:00 UTC futures maintenance halt (verified 6 consecutive days as of
#1824); that is the window for this procedure.

```bash
# 1. Gate pre-check (must print 0; the script re-checks it itself anyway):
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -tA \
  -c 'SELECT count(*) FROM live_positions WHERE closed_at IS NULL;'"

# 2. Run the gated, idempotent enabler ON ralph-live (sudo channel):
ssh ralph-live "cd ~/live/ralph-trades-v3 && bash scripts/enable_pg_stat_statements.sh"

# 3. Evidence follow-up (weekly; stats reset on every restart). The file is
#    piped on stdin — gotcha #99: the postgres OS user cannot read /home/ubuntu.
ssh ralph-live "sudo -n -u postgres psql -d ralph -X -v ON_ERROR_STOP=1 \
  -f - < ~/live/ralph-trades-v3/scripts/collect_pg_workload_evidence.sql"
```

Exit codes: `0` ok/no-op · `2` gate blocked (open positions — try again in the
next maintenance window) · `3` gate/query failure (fail closed, nothing
changed) · `4` restart/readiness failure · `5` verification failure. Any
non-zero exit means NO silent degradation — inspect before retrying. Never
edit `postgresql.auto.conf` or restart postgres by hand to work around a
refusal. See DATABASE_REFERENCE.md "Workload Observability & Memory Tuning
Rationale" for the evidence cadence and the memory-tuning rules.

---

## Configuration Caching Behavior

**CRITICAL:** Workers cache configuration at startup. Changes to `config.py` or environment variables require a FULL restart of the engine.

### What Gets Cached at Startup

| Item | Location | Restart Required? |
|------|----------|-------------------|
| `winner_min_profit_factor` | `config.py` | **Yes** |
| `engine_min_sharpe` | `config.py` | **Yes** |
| Phase weights | `config.py` | **Yes** |
| Exploration settings | `config.py` | **Yes** |
| Instruments list | Database | **Yes** |
| Strategy definitions | Database | **Yes** |
| Parameter schemas | Database | **Yes** + TRUNCATE `optimizer_state` |

### Verifying Config is Active

After a restart, check if the new config is in use:

```bash
# Check config value in Python
ssh ralph-discovery "cd ~/live/ralph-trades-v3/engine && .venv/bin/python3 -c 'from src.config import get_settings; s = get_settings(); print(f\"winner_min_profit_factor = {s.winner_min_profit_factor}\")'"

# Check failure reasons in recent runs (should NOT show old thresholds)
ssh ralph-live "PGPASSWORD='ralph' psql -h 127.0.0.1 -U ralph -d ralph -c \"SELECT failure_reason, COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '5 minutes' GROUP BY failure_reason LIMIT 10;\""
```

### Common Mistake

If you see old threshold values in failure reasons (e.g., `min 1.2` after changing to 1.05), the old config is still cached. Full restart required:

```bash
pkill -9 -f 'src.coordinator' && sleep 2 && \
cd ~/live/ralph-trades-v3/engine && \
nohup .venv/bin/python -m src.coordinator --workers 16 > engine.log 2>&1 &
```

---

## Database Quick Reference (for Migrations)

When writing SQL migrations, use the **actual column names** from the schema:

| Table | Column | NOT this |
|-------|--------|----------|
| `strategy_types` | `parameter_schema` | ~~param_schema~~ |
| `runs` | `run_timestamp` | ~~created_at~~ |
| `winners` | `created_at` | ~~run_timestamp~~ |

### Run a Migration

```bash
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -f ~/live/ralph-trades-v3/scripts/migrate_XXX.sql"
```

### Check Current Strategy Count

```bash
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c 'SELECT COUNT(*) FROM strategy_types WHERE active = true'"
```

---

## V3.14.4+ Deployment Notes (Current - User-Level Systemd)

**V3.14.4 changed to USER-LEVEL systemd only.** The system-level service is DISABLED.

### Service Architecture (V4.0.4+)

| Service | Type | Workers | Memory | Control |
|---------|------|---------|--------|---------|
| `ralph-engine.service` | **user** | 16 | ~28GB | `systemctl --user` |
| `ralph-api.service` | user | N/A | ~60MB | `systemctl --user` |
| `ralph-dashboard.service` | user | N/A | ~200MB | `systemctl --user` |
| `ralph-live.service` | **system** | 1 | ~200MB | `sudo systemctl` |

> **⚠️ WARNING:** A system-level `ralph-engine.service` exists but is **DISABLED**. Do NOT use `sudo systemctl` for ralph-engine - it causes duplicate processes.
>
> **⚠️ NOTE:** `ralph-live.service` is the **only** service that requires `sudo`. See "Live Executor Service" section for details.

### Starting/Stopping Services

```bash
# Engine (user-level - NO sudo)
systemctl --user start ralph-engine
systemctl --user stop ralph-engine
systemctl --user restart ralph-engine
systemctl --user status ralph-engine

# API (user-level)
systemctl --user start ralph-api
systemctl --user restart ralph-api

# Dashboard (user-level)
systemctl --user start ralph-dashboard
```

### Viewing Logs

```bash
# Engine logs (user-level)
journalctl --user -u ralph-engine -f

# API logs
journalctl --user -u ralph-api -f

# Last 100 lines
journalctl --user -u ralph-engine -n 100
```

### Changing Worker Count (V3.14.4+)

Worker count is in THREE places - all must match:

```bash
# 1. Update USER-LEVEL systemd service file
nano ~/.config/systemd/user/ralph-engine.service
# Change: --workers 16 to desired count
systemctl --user daemon-reload

# 2. Update API defaults (for dashboard controls)
# Edit api/src/index.ts: refinement/start and refinement/stop endpoints

# 3. Update mode.json (coordinator reads this every 10s)
cat > ~/live/ralph-trades-v3/engine/state/mode.json << 'EOF'
{
  "mode": "discovery",
  "discovery_workers": 16,
  "refinement_workers": 0,
  "auto_robustness": true
}
EOF

# 4. Restart
systemctl --user restart ralph-engine
```

---

## Verifying Refinement Mode (V3.14.6+)

After enabling refinement mode, verify workers are claiming unique winners:

```bash
# Check in_progress count matches refinement workers
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"SELECT refinement_status, COUNT(*) FROM winners GROUP BY refinement_status ORDER BY 1;\""

# Expected output in refinement mode (4 discovery + 12 refinement):
#  completed   |   123
#  in_progress |    12   <- Should match refinement_workers
#  pending     |   350

# If in_progress << refinement_workers, check for race condition (fixed in V3.14.6)
```

> **V4.0.3 Note:** Stale `in_progress` records are now cleaned up automatically. On startup, the coordinator resets ALL `in_progress` → `pending` (orphans from previous run). A periodic watchdog (every 30 min) also resets records stuck for >4 hours. Manual cleanup via dashboard toggle is no longer needed.

### Refinement Health Check

```bash
# Full refinement health check
ssh ralph-live "curl -s 'http://localhost:4000/api/refinement/stats' | jq ."

# Check which winners are being refined
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"SELECT name, strategy_type_id, instrument_id FROM winners WHERE refinement_status = 'in_progress';\""
```

---

## V3.10.0 Deployment Notes (Triple Bottleneck Optimization)

V3.10 adds Numba indicator library, Apex early-exit, and prepares for data preloading.

### Key Changes from V3.9

| Feature | V3.9 | V3.10 | Notes |
|---------|------|-------|-------|
| Backtest loop | Numba JIT | Numba JIT | Unchanged |
| Indicators | Pandas | Numba JIT | 3x faster signal generation |
| Apex eval | Full always | Early-exit | <1s for losers, 35s for winners |
| Data preloading | N/A | Disabled* | *See Known Issue below |

### Clean Restart Procedure (CRITICAL)

**V3.10.2+ uses systemd.** Always use this procedure:

```bash
ssh ralph-discovery

# 1. Stop the engine cleanly via systemd
systemctl --user stop ralph-engine
sleep 3

# 2. Verify nothing is running
ps aux | grep -E 'coordinator|src.main' | grep -v grep

# 3. Start fresh
systemctl --user start ralph-engine

# 4. Verify workers started (should see 1 coord + 16 workers)
sleep 5 && ps aux | grep coordinator | wc -l
```

**Legacy method (only for debugging outside systemd):**
```bash
pkill -f coordinator && pkill -f 'src.main'
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' python3 -m src.coordinator --workers 16
```

### Expected Run Times (V3.10)

| Scenario | Duration | Description |
|----------|----------|-------------|
| Early exit (loser) | 400ms - 800ms | Phase 1 PR < 10%, skip full Apex |
| Medium run | 4s - 12s | Passes Phase 1, runs full backtest |
| Full Apex winner | 30s - 50s | Passes all phases, full evaluation |

### V3.10 Known Issue: Preloading Disabled

Data preloading (`DataLoader(preload=True)`) is currently disabled because it conflicts with multiprocessing:
- Each worker tried to preload 26 instruments (~3GB each)
- Caused OOM and process conflicts

**Workaround:** Engine uses on-demand parquet cache loading (same as V3.9).

**Future fix:** Move preloading to coordinator.py before spawning workers, or use shared memory.

---

## V3.9.0 Deployment Notes (Numba JIT)

V3.9 introduces Numba JIT compilation for 40x faster backtests. Special deployment steps required:

### First-Time V3.9 Deployment

```bash
ssh ralph-discovery
cd ~/live/ralph-trades-v3

# 1. Stop engine via systemd
systemctl --user stop ralph-engine

# 2. CRITICAL: Clear parquet caches to rebuild with session close flags
rm -f engine/data/nt_exports/cache/*.parquet

# 3. Start engine (first load will be slow - building caches)
systemctl --user start ralph-engine

# 4. Monitor cache building (takes ~5-10 minutes for all 27 instruments)
journalctl --user -u ralph-engine -f | grep -E 'parquet_cache_saved|computing_session_close'
```

### Expected First-Run Behavior (V3.9)

| Phase | Duration | Reason |
|-------|----------|--------|
| First load per instrument | ~12s | Computing session close flags |
| Numba JIT compilation | ~1.4s | First run only, then cached |
| Steady-state runs | ~0.5-2s | Most runs sub-second |
| Apex simulation runs | ~3-10s | When strategy passes filters |

### Cache Race Condition (Known Issue)

Multiple workers may rebuild the same instrument cache simultaneously on first deploy. This wastes CPU but doesn't cause errors. Caches converge after ~10-15 minutes.

---

## CRITICAL: main.py vs coordinator

**ALWAYS use the coordinator for production.** The engine has TWO entry points with different behaviors:

| Entry Point | Command | Behavior |
|-------------|---------|----------|
| **Coordinator** (production) | `python -m src.coordinator` | Reads `mode.json`, spawns discovery AND refinement workers |
| **Main.py** (debug only) | `python src/main.py` | Discovery only, ignores `mode.json` |

### When to use each:

- **Coordinator:** Normal operation, refinement mode, parallel workers
- **Main.py:** Single-worker debugging, or with `--refine` flag for dedicated refinement

### Common mistake:
Starting with `python src/main.py` will run discovery only. The dashboard may show "Refinement Mode" with pending winners, but NO refinement will happen because main.py ignores `mode.json`.

---

## Mode Configuration (Refinement vs Discovery)

The coordinator reads `engine/state/mode.json` to determine worker allocation:

```json
{
  "mode": "refinement",
  "discovery_workers": 4,
  "refinement_workers": 12
}
```

### Mode Options (16-worker configuration):

| Mode | Discovery | Refinement | Use Case |
|------|-----------|------------|----------|
| `discovery` | 16 | 0 | Initial exploration |
| `refinement` | 4 | 12 | Validating pending winners |

> **⚠️ IMPORTANT:** Worker counts are set in THREE places that must stay in sync:
> 1. **Systemd service:** `~/.config/systemd/user/ralph-engine.service` (`--workers 16`)
> 2. **API defaults:** `api/src/index.ts` (refinement: 4+12, discovery: 16)
> 3. **mode.json:** Written by API when dashboard buttons are clicked
>
> If you change the total worker count, update BOTH the systemd service AND the API defaults.

### Switching Modes:

The dashboard can update `mode.json`. The coordinator checks this file every 10 seconds and adjusts workers automatically - no restart required.

### Manual Mode Change:

```bash
# Set refinement mode with 4 discovery, 12 refinement workers
echo '{"mode": "refinement", "discovery_workers": 4, "refinement_workers": 12}' > \
  ~/live/ralph-trades-v3/engine/state/mode.json
```

---

## Starting the Engine

### Production Start (V3.10.2 with systemd)

**Use systemd for production.** Manual nohup is deprecated.

```bash
ssh ralph-discovery

# Standard start (16 workers)
systemctl --user start ralph-engine

# Check it's running
systemctl --user status ralph-engine
journalctl --user -u ralph-engine -f
```

**For local development/debugging only:**
```bash
cd ~/live/ralph-trades-v3/engine
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' python3 -m src.coordinator --workers 16
```

### Verify Start

```bash
# Check processes (should see 1 coordinator + 16 workers)
ps aux | grep coordinator | grep -v grep

# Check logs
journalctl --user -u ralph-engine -n 50

# Check run rate (wait 1 minute first)
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "SELECT COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '1 minute';"
```

---

## Stopping the Engine

### Graceful Stop (Recommended)

```bash
systemctl --user stop ralph-engine
```

This sends SIGTERM to the coordinator, which:
1. Stops accepting new work
2. Waits for workers to finish current run
3. Saves optimizer states to database
4. Exits cleanly

### Force Stop (if graceful fails)

```bash
systemctl --user kill ralph-engine
# Or directly:
pkill -9 -f coordinator
pkill -9 -f 'src.main'
```

---

## Restarting Workers

**CRITICAL:** Workers cache instruments, strategies, and parameter schemas at startup. After ANY database change to these tables, you MUST restart:

### After Changing `instruments` Table

```bash
# Example: Disable an instrument
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "UPDATE instruments SET active = false WHERE id = '6E.v.0';"

# MUST RESTART - workers cache active instruments!
systemctl --user restart ralph-engine
```

### After Changing `strategy_types` Table

```bash
# Example: Update parameter schema
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "UPDATE strategy_types SET parameter_schema = ... WHERE id = 'orb';"

# Clear optimizer state (old bounds are cached in Bayesian models)
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "TRUNCATE optimizer_state;"

# MUST RESTART
systemctl --user restart ralph-engine
```

### After Code Changes

```bash
# If you changed Python files, workers need restart
# After syncing files:
systemctl --user restart ralph-engine
```

---

## Monitoring

### Real-Time Stats

```bash
# Runs per minute
watch -n 10 'PGPASSWORD="ralph" psql -h localhost -U ralph -d ralph -c \
  "SELECT COUNT(*) as runs_last_min FROM runs WHERE run_timestamp > NOW() - INTERVAL '\''1 minute'\'';"'

# Winners per hour
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "SELECT COUNT(*) as winners_last_hour FROM runs 
   WHERE run_timestamp > NOW() - INTERVAL '1 hour' 
   AND failure_reason IS NULL;"
```

### Failure Distribution

```bash
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "SELECT failure_reason, COUNT(*) FROM runs 
   WHERE run_timestamp > NOW() - INTERVAL '10 minutes' 
   GROUP BY 1 ORDER BY 2 DESC LIMIT 10;"
```

### No-Trades Rate by Strategy

```bash
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "SELECT strategy_type_id, 
          COUNT(*) as runs,
          COUNT(*) FILTER (WHERE failure_reason = 'No trades generated') as no_trades,
          ROUND(100.0 * COUNT(*) FILTER (WHERE failure_reason = 'No trades generated') / COUNT(*), 1) as pct
   FROM runs 
   WHERE run_timestamp > NOW() - INTERVAL '10 minutes' 
   GROUP BY 1 ORDER BY 4 DESC;"
```

### CPU and Memory

```bash
htop  # Interactive
top -bn1 | head -15  # One-shot
```

### Database Connections

```bash
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "SELECT count(*) FROM pg_stat_activity WHERE datname = 'ralph';"
```

---

## Common Issues

### Issue: Workers Not Picking Up DB Changes

**Symptom:** Changed `instruments.active` or `strategy_types.parameter_schema` but old values still used.

**Cause:** Workers cache these at startup.

**Fix:** Restart coordinator (see "Restarting Workers" above).

### Issue: "No trades generated" Rate Too High

**Symptom:** >30% of runs fail with "No trades generated"

**Diagnostic:**
```bash
# Check which instruments are problematic
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "SELECT instrument_id, 
          ROUND(100.0 * COUNT(*) FILTER (WHERE failure_reason = 'No trades generated') / COUNT(*), 1) as no_trades_pct
   FROM runs WHERE run_timestamp > NOW() - INTERVAL '10 minutes' 
   GROUP BY 1 ORDER BY 2 DESC;"
```

**Common Causes:**
1. Currency futures (6E, 6J, etc.) have different tick dynamics - disable them
2. Parameter schema ranges too wide - Bayesian explores unrealistic values
3. Specific strategy+instrument combos don't work

### Issue: Coordinator Crashes with JSON Serialization Error

**Symptom:** Log shows `Object of type int64 is not JSON serializable`

**Cause:** numpy types from scikit-optimize not converted before DB save.

**Fix:** Fixed in V3.4.3 commit `21f1d34`. If you see this, pull latest code and restart.

### Issue: Low Run Rate

**Symptom:** <30 runs/minute with 16 workers

**Diagnostic:**
```bash
# Check if workers are actually running
ps aux | grep coordinator | wc -l  # Should be 17 (1 coord + 16 workers)

# Check logs for errors
tail -100 /tmp/ralph-coordinator.log | grep -i error
```

**Common Causes:**
1. Only coordinator running, workers crashed - check logs
2. Database contention - check `pg_stat_activity`
3. Data loading bottleneck - first few minutes are slower

---

## Database Operations

### Disable an Instrument

```bash
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "UPDATE instruments SET active = false WHERE id = 'INSTRUMENT_ID';"
# THEN RESTART WORKERS
```

### Update Parameter Schema

```bash
# Example: Tighten tp_ticks range for orb strategy
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c "
UPDATE strategy_types 
SET parameter_schema = jsonb_set(
  parameter_schema, 
  '{tp_ticks}', 
  '{\"max\": 100, \"min\": 8, \"type\": \"int\", \"description\": \"Take profit in ticks\"}'::jsonb
)
WHERE id = 'orb';"

# Clear optimizer state so it learns new bounds
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c "TRUNCATE optimizer_state;"

# THEN RESTART WORKERS
```

### Check Active Instruments

```bash
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "SELECT id, symbol, active FROM instruments ORDER BY active DESC, id;"
```

### Restrict to Specific Instruments (Temporary)

When you only have data for certain instruments, temporarily disable the others:

```bash
# 1. Backup current active state
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"
CREATE TABLE IF NOT EXISTS instruments_active_backup AS SELECT id, symbol, active FROM instruments;\""

# 2. Deactivate all, then activate only the ones with data
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"
UPDATE instruments SET active = FALSE;
UPDATE instruments SET active = TRUE WHERE symbol IN ('NQ', 'MNQ', 'ES', 'MES', 'YM', 'MYM', 'RTY');\""

# 3. Verify
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"
SELECT id, symbol FROM instruments WHERE active = TRUE ORDER BY symbol;\""

# 4. RESTART ENGINE (workers cache instruments at startup)
ssh ralph-discovery "systemctl --user restart ralph-engine"
```

### Restore All Instruments

When you have data for all instruments again:

```bash
# Option 1: Restore from backup table
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"
UPDATE instruments i SET active = b.active FROM instruments_active_backup b WHERE i.id = b.id;\""

# Option 2: Activate all
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"
UPDATE instruments SET active = TRUE;\""

# RESTART ENGINE
ssh ralph-discovery "systemctl --user restart ralph-engine"
```

**Current State (as of 2026-02-15):**
All 38 instruments are active after V4.0.1 dedup fix. Instruments use `.v.0` suffix IDs (e.g., `YM.v.0`, `SIL.v.0`) with `tradovate_symbol` set for API data fetching. Currency futures (6A, 6C, 6J, M6E, 6B, 6S) may still have high no-trades rates — monitor and disable if needed.

### Check Parameter Schemas

```bash
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "SELECT id, 
          parameter_schema->'tp_ticks'->>'max' as tp_max,
          parameter_schema->'sl_ticks'->>'max' as sl_max
   FROM strategy_types;"
```

### Clear Corrupted Optimizer States (V3.8.1)

If the engine is throwing errors about invalid timeframes or parameters:

```bash
# Check for corrupted optimizer states
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c "
SELECT COUNT(*) as corrupted_count FROM optimizer_state 
WHERE best_params::text LIKE '%\"base_timeframe\": null%' 
   OR best_params::text LIKE '%\"base_timeframe\": \"undefined\"%';"

# Clear corrupted entries (preserves valid states)
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c "
UPDATE optimizer_state SET best_params = NULL, observations = '[]', version = 0
WHERE best_params::text LIKE '%\"base_timeframe\": null%' 
   OR best_params::text LIKE '%\"base_timeframe\": \"undefined\"%';"

# Nuclear option: clear ALL optimizer states (forces fresh learning)
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c "TRUNCATE optimizer_state;"

# THEN RESTART WORKERS
```

---

## Deployment Checklist

**Deploy is git-only (issue #743).** Code reaches dora through a committed git ref — never rsync, never Syncthing. When deploying code changes:

1. [ ] Land the change through the normal worktree → PR → merge flow (so it is on `origin/main`)
2. [ ] Pull on each deploy target: `ssh ralph-live "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"` (money path) and, for engine changes, `ssh ralph-discovery "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"`
3. [ ] If schema changes: run SQL migrations
4. [ ] If schema changes: `TRUNCATE optimizer_state`
5. [ ] If Python deps changed: `cd engine && source .venv/bin/activate && pip install -e ".[dev]"`
6. [ ] **Rebuild & restart API**: `ssh ralph-live "cd ~/live/ralph-trades-v3 && bash deploy-api.sh"` (or `systemctl --user restart ralph-api`)
7. [ ] **Rebuild & restart dashboard**: `ssh ralph-live "cd ~/live/ralph-trades-v3 && bash deploy-dashboard.sh"` (includes `bun run build`)
8. [ ] Restart engine if Python code changed: `systemctl --user restart ralph-engine`
9. [ ] If live executor code changed: `ssh ralph-live 'sudo -n /usr/bin/systemctl restart ralph-live'` (NOPASSWD works over SSH — use bare unit name, full path)
10. [ ] Verify engine: `ps aux | grep coordinator | grep -v grep | wc -l` → expect 17
11. [ ] Verify dashboard: visit ralph.rhds.dev and check version/features
12. [ ] Verify API: `curl -s http://localhost:4000/api/stats | head`

**CRITICAL deploy notes:**
- **dora's git remote is `git@github.com:jdrolls/ralph-trades-v3.git` (SSH).** dora authenticates as `jdrolls` with its own SSH key and `git pull --ff-only origin main` works end-to-end. (Historical: dora's remote used to point at `apexedgeagency` over HTTPS with no credentials, so `git pull` failed and deploys went via rsync/Syncthing — that is the broken model #743 retired. If `git pull` ever fails again, check `git remote -v` is the SSH `jdrolls` URL before reaching for any workaround.)
- **`.env` is host-local and never propagated** — dora has its own production credentials (Tradovate API keys, etc.). `.env` is gitignored, so a `git pull` never touches it.
- `bun` is NOT in PATH for non-interactive SSH — use `export PATH=$HOME/.bun/bin:$PATH` first
- Dashboard changes are NOT visible until `bun run build` AND `systemctl --user restart ralph-dashboard` (handled by `deploy-dashboard.sh`)
- **`--ff-only` guarantees** the box fast-forwards to the merged commit and never creates a divergent merge on the prod checkout. If it refuses, the prod checkout carries uncommitted/divergent code — `ssh ralph-live "cd ~/live/ralph-trades-v3 && git status"` (or `ssh ralph-discovery ...` for the engine box) and salvage before forcing anything.

---

## Useful One-Liners

```bash
# Total runs all-time
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c "SELECT COUNT(*) FROM runs;"

# Total winners all-time
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c "SELECT COUNT(*) FROM runs WHERE failure_reason IS NULL;"

# Recent winners with details
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
  "SELECT strategy_type_id, instrument_id, sharpe_ratio, net_profit 
   FROM runs WHERE failure_reason IS NULL 
   ORDER BY run_timestamp DESC LIMIT 10;"

# Check for any errors in last 100 log lines
journalctl --user -u ralph-engine -n 100 | grep -iE 'error|exception|fail'
```

---

## Emergency Procedures

### Reset Thompson Sampling Bandit (Restore Exploration)

If the bandit has over-converged on one strategy/instrument (all winners are the same type):

```bash
# 1. Stop engine
ssh ralph-discovery "systemctl --user stop ralph-engine"

# 2. Check current bandit state (look for high alpha values)
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"
SELECT strategy_type_id, instrument_id, alpha, beta, total_trials 
FROM bandit_weights ORDER BY alpha DESC LIMIT 10;\""

# 3. Backup and reset to uniform priors
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"
CREATE TABLE IF NOT EXISTS bandit_weights_backup_\$(date +%Y%m%d) AS SELECT * FROM bandit_weights;
UPDATE bandit_weights SET alpha = 1.0, beta = 1.0, total_trials = 0, total_wins = 0;\""

# 4. Mark winners as validated (prevents auto-refinement triggering)
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"
UPDATE winners SET robustness_validated = TRUE WHERE robustness_validated = FALSE;\""

# 5. Set discovery mode
ssh ralph-discovery "cat > ~/live/ralph-trades-v3/engine/state/mode.json << 'EOF'
{
  \"mode\": \"discovery\",
  \"discovery_workers\": 16,
  \"refinement_workers\": 0,
  \"auto_robustness\": false
}
EOF"

# 6. Restart
ssh ralph-discovery "systemctl --user start ralph-engine"

# 7. Verify diversity (wait 60 seconds, then check)
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"
SELECT strategy_type_id, COUNT(DISTINCT instrument_id) as instruments, SUM(total_trials) as trials
FROM bandit_weights WHERE total_trials > 0 GROUP BY strategy_type_id ORDER BY trials DESC;\""
```

**When to reset:**
- Leaderboard shows 90%+ winners are same strategy type
- Only 1-3 instruments being tested despite many active
- You want to explore new strategy/instrument combinations

**Backup tables:**
- `bandit_weights_backup_YYYYMMDD` - Created automatically by reset procedure

---

### Complete System Reset

If everything is broken:

```bash
# 1. Kill everything
systemctl --user stop ralph-engine
pkill -9 -f coordinator
pkill -9 -f 'src.main'

# 2. Clear optimizer state (fresh start)
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c "TRUNCATE optimizer_state;"

# 3. Verify database is healthy
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c "SELECT 1;"

# 4. Start fresh
systemctl --user start ralph-engine
```

### Rollback to Single Worker Mode

If parallel mode has issues:

```bash
systemctl --user stop ralph-engine
cd ~/live/ralph-trades-v3/engine
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' python3 -m src.main
```

---

## Environment Reference

Since the dora split (#808) the workload runs on two boxes:

| Component | ralph-live (money path) | ralph-discovery (research) |
|-----------|-------------------------|----------------------------|
| Role | Executor, API, dashboard, Postgres, IBKR gateway, NT webhook, cloudflared, money-path timers | Discovery `ralph-engine` (coordinator + 16 workers), scoring, FT pipeline, nightly batch |
| SSH alias / user | `ssh ralph-live` / `ubuntu` | `ssh ralph-discovery` / `root` |
| Tailscale IP | 100.92.182.40 | 100.127.125.6 |
| Public IP (fallback) | 135.148.42.225 | 159.195.139.71 |
| Region | US (Ashburn/Hillsboro) | EU (Netcup) |
| Project Path | ~/live/ralph-trades-v3 (`/home/ubuntu/...`) | ~/live/ralph-trades-v3 (`/root/...`) |
| Python venv | engine/.venv | engine/.venv |
| DB Host | 127.0.0.1:5432 (Postgres local) | localhost:5432 via `ralph-db-tunnel` → ralph-live |
| DB Name / User / Password | ralph / ralph / ralph | ralph / ralph / ralph (through the tunnel) |
| systemd scope | `ralph-live.service` = system (journal readable **without** sudo); api/dashboard/webhook = ubuntu `--user` | `ralph-engine` + timers = root `--user` |
| Sudo | restart-only sudoers rule for `ralph-live` | root |

> **Legacy dora box** (retired; kept powered as the Phase-4/5 rollback baseline until Phase 6):
> 38.247.148.8, DatabaseMart, 16c/32GB/400GB, Tailscale 100.82.174.29. Reach via `ssh dora-legacy`.
> The interim `ssh dora`→ralph-live alias stays until Gate 5 sign-off (#808).

### Engine Configuration (V3.14+)

| Setting | Value |
|---------|-------|
| Total Workers | 16 |
| Discovery Workers (discovery mode) | 16 |
| Discovery Workers (refinement mode) | 4 |
| Refinement Workers | 12 |
| Memory Limit | ~26 GB |
| Throughput | ~800+ runs/hour |

> **Note:** API defaults for worker counts are in `api/src/index.ts`. Keep these in sync with total workers.

---

## Systemd Service Management

The engine runs as a systemd service with `Restart=always`. This means:
- Killing processes manually will cause them to respawn in 10 seconds
- Must use `systemctl stop` to properly stop the engine
- Must use `systemctl disable` to prevent auto-start on boot

### Properly Stopping the Engine

```bash
# Stop AND prevent restart (for maintenance/upgrades)
systemctl --user stop ralph-engine
systemctl --user disable ralph-engine

# Just stop (will restart on reboot)
systemctl --user stop ralph-engine
```

### Re-enabling After Maintenance

```bash
systemctl --user enable ralph-engine
systemctl --user start ralph-engine
```

### Service File Location

`~/.config/systemd/user/ralph-engine.service`

Key settings:
- `Restart=always` - Auto-restart on crash
- `RestartSec=10` - Wait 10s before restart
- `MemoryMax=20G` - Memory limit
- `Nice=5` - Lower priority than system processes

### Unit-Install Drift Detection

The daily health check compares declared timers in
`scripts/systemd/UNITS_MANIFEST.tsv` with the user-systemd units actually enabled
on the box. A unit merged into the repository but never installed is otherwise
silently inert: `ralph-weekend-refresh-catchup.timer` was the worked example in
#1275 / #1199.

Manifest rows declare one target: `discovery`, `live`, `both`, `none`,
`system:live`, or `system:discovery`.
Every `*.timer` in `scripts/systemd/` must have exactly one manifest row;
`scripts/check-units-manifest.sh` enforces that contract bidirectionally.
`none` is the deliberate-inert classification and must include a stated reason,
never omission. Run `bash scripts/__tests__/health_check_unit_drift.test.sh` to
cover the contract, including mutation cases.

**`system:*` — SYSTEM-scope units (#1421).** `ralph-live.service` and
`cloudflared.service` install to `/etc/systemd/system` by hand with `sudo`, so the
autodeploy user-unit rail **skips them entirely** — it must not even install them
inert, because a user-scope copy of a system unit is a second, independently
startable instance of the same job (for the executor, a second money-path
executor). They are also the sole exception to the `%h` rule: under the system
manager `%h` expands to `/root` regardless of `User=`, so they carry absolute
paths, and the checker pins those paths to the named box's HOME
(`system:live` → `/home/ubuntu`, `system:discovery` → `/root`). That pin is what
caught `ralph-live.service` still shipping pre-split `/home/administrator` paths.

**No unit file may live outside `scripts/systemd/`.** There is no location
allowlist — a unit the rail must not touch says so with a `none` or `system:*`
box, not by sitting in another directory where nothing owns it.

On the target box, install a missing unit with:

```bash
systemctl --user daemon-reload && systemctl --user enable --now <unit>
```

### Payout-Eligibility Failure Visibility

`ralph-payout-eligibility.service` runs on `ralph-live`. Since #1224, a normal
unfiltered run that evaluates zero `pa_active`/`funded` accounts exits non-zero;
an explicit `--account-id` diagnostic remains allowed to return an empty result.
The unit's `ExecStopPost=` calls the shared `notify-unit-failure.sh` observer, so
DB failures, per-account calculation failures, notification failures, and the
empty-population condition produce a CRITICAL alert instead of stopping at a
journal line.

```bash
ssh ralph-live "systemctl --user status ralph-payout-eligibility.timer ralph-payout-eligibility.service"
ssh ralph-live "journalctl --user -u ralph-payout-eligibility.service --since '24 hours ago' --no-pager"
```

Do not replace `ExecStopPost=` with `OnFailure=` without also adding and deploying
the companion failure unit; the current autodeploy smoke audit cannot register an
undeclared companion unit.

### Daily Full-Population Winner Refresh

`ralph-weekend-refresh.timer` belongs to the **ralph-discovery user-systemd
instance** (root's `systemctl --user`), not the money-path host and not system
systemd. Since #1343 it runs **daily at 23:30 UTC** (after the 23:15 parquet
sync lands the day's bars) and refreshes the full winner population —
**including archived winners** by default (`WEEKEND_REFRESH_INCLUDE_ARCHIVED=true`);
a dead strategy coming back to life is exactly the regime signal the daily
recency series exists to catch. The unit filenames keep the historical
`weekend-` prefix to avoid churning the smoke-audit registry and deploy rail.

```bash
# Run these on ralph-discovery.
systemctl --user status ralph-weekend-refresh.timer
systemctl --user list-timers ralph-weekend-refresh.timer
journalctl --user -u ralph-weekend-refresh.service --since "7 days ago"

# Manual full sweep. The service owns engine stop/restart and both batch locks.
systemctl --user start ralph-weekend-refresh.service
systemctl --user status ralph-weekend-refresh.service

# Catch-up retries run Saturday and Sunday at 14:00 UTC.
systemctl --user status ralph-weekend-refresh-catchup.timer
systemctl --user list-timers ralph-weekend-refresh-catchup.timer
journalctl --user -u ralph-weekend-refresh-catchup.service --since "7 days ago"
systemctl --user start ralph-weekend-refresh-catchup.service
systemctl --user status ralph-weekend-refresh-catchup.service
```

The wrapper first queries the exact `--all` cohort and inspects every cohort
`*_stitched.parquet` with the engine venv. Missing, unreadable, or less-than-60-day
instruments are excluded individually; their winners are not passed to the scorer.
The wrapper fails before the engine is queried or stopped when no instruments
survive, exclusions exceed the configured ceiling, the newest readable cohort file
is at least 48 hours old, or no cohort parquet is readable. Spans below the
300-day target are loud warnings but do not block the sweep. Exclusions are named
in the log and STARTING/Complete Telegrams. There is no IBKR gateway/backfill call
on discovery.

The refresh is intentionally unbounded. On ralph-discovery with the engine
paused and 12 workers it takes about **40 minutes** for the full population
(measured 2026-07-29: 20,421 winners in 39m39s, ~520/min; the old **26–33 hour**
figure was the pre-split dora box contending with the engine — expect times in
that range again only if the sweep ever has to share cores with a running
engine). The wrapper watchdog logs processed/total, rate,
and ETA every poll, sends heartbeats at a lower cadence, and sends one stall alert
per episode when no weekly score commit arrives within the threshold. A failed
watchdog query is loud but never kills the refresh. Because the refresh is waited on rather
than run in the foreground, a `systemctl --user stop ralph-weekend-refresh.service` mid-run is
safe: the wrapper catches SIGTERM promptly, stops the scorer, and restarts `ralph-engine` on
its way out. A successful sweep alone writes
`engine/state/.weekend_winner_refresh_completed` for the surviving cohort; the
daily health check does not enforce the 90% population floor until that marker
exists. The catch-up service skips quietly before taking locks or touching the
engine when that marker is newer than 96 hours.

**Coverage reporting (issue #1342).** Since #1282 the sweep *excludes* short-history
instruments instead of aborting, so "completed" no longer implies "full population".
Both the STARTING and the finishing notification now state `Instruments covered X of Y`,
the excluded instruments with their reasons, and the winner count actually refreshed
(counted from `winner_score_history`, reported as `unknown` if that count cannot be
measured rather than inferred from a zero exit). A sweep that skipped anything is
headlined **PARTIAL**, never "COMPLETE — full population", and the completion marker
now carries that verdict as JSON instead of being an empty touch-file. Every run also
appends two rows — one at preflight (written *before* the exclusion ceiling can abort,
so an aborted sweep still records what it dropped) and one at the outcome — to
`engine/state/weekend_refresh_coverage.jsonl`, keyed by a shared `run_id`. That ledger
is the answer to "why is this winner's score stale":

```bash
ssh ralph-discovery "cd ~/live/ralph-trades-v3 && \
  jq -r 'select(.phase==\"outcome\") | \"\\(.recorded_at) \\(.outcome) covered=\\(.instruments_covered)/\\(.instruments_total) refreshed=\\(.winners_refreshed) excluded=\\([.excluded[].symbol]|join(\",\"))\"' \
  engine/state/weekend_refresh_coverage.jsonl | tail -5"
```

Override the path with `WEEKEND_REFRESH_COVERAGE_LEDGER` if needed.

### Regime transitions — which winners stopped working, and which started again (#1343)

The sweep's *point* is not the current score, it is the transition. Two views over
the append-only `winner_score_history` answer it:

```bash
# One winner's recency series, newest first.
PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c "
  SELECT computed_at::date, recent_score, recent_net_profit, recent_total_trades, regime_state
  FROM winner_recency_timeline WHERE winner_id = '<uuid>'
  ORDER BY computed_at DESC LIMIT 30;"

# Everything that flipped in the last week, across the whole population.
PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c "
  SELECT w.name, t.transition, t.transition_at::date,
         t.from_recent_net_profit, t.to_recent_net_profit, t.to_recent_total_trades
  FROM winner_regime_transitions t JOIN winners w ON w.id = t.winner_id
  WHERE t.transition_at > now() - interval '7 days'
  ORDER BY t.transition_at DESC;"
```

**The verdict is net dollars over a 10-trade floor, never the score band.** Both
directions of that trap are live on prod: `Cosmic Defender-daad` scored 21.5 (the
"critical" band) at **+$2,775 over 349 trades** and was correctly kept, while
`Phantom Hawk` scored 0.0 at **−$3,321 over 116 trades** and was correctly killed.
A 0.0 over four trades is a thin sample — `insufficient`, not `not_working`.
Observations that cannot arbitrate (`insufficient`, `unmeasured`) are **skipped**
rather than treated as a state, so one quiet day cannot manufacture a
`working → insufficient → working` pair of phantom transitions.

**Read `recent_net_profit`, never `net_profit`.** The bare
`net_profit` / `total_trades` / `win_rate` / `data_days` columns are FRESH-window
figures despite their names, and the fresh window's span is not constant — the same
winner carries `data_days` 481 on one row and 28 on another when the cache span
degrades. Comparing those across rows produces garbage. The `recent_*` columns
(added 2026-07-30) are the only trailing-30-day figures.

**History starts 2026-07-30.** The 83k pre-existing rows retain `recent_score` but
no 30-day dollars, so they read as `unmeasured`. No backfill is possible —
synthesizing them from the fresh-window columns is exactly the bug above.

**Retention policy (AC9): keep everything, revisit at 25 GB.** Measured
2026-07-29: 83,555 rows occupy 20 MB total (11 MB heap + 8 MB index) = **245
bytes/row**; the five new columns add ~20 bytes → ~265. At 28,014 winners × daily
that is **10.2M rows and ~2.7 GB per year**, against 113 GB free on ralph-live
(42% used). Full retention is affordable for well over a decade, and since
transition detection needs the *whole* series, aggregation would defeat the
feature. No pruning job is scheduled. Revisit only if the table passes 25 GB, and
then downsample the *interior* of quiet runs (keep every row within 7 days of a
transition) rather than truncating by age, which would silently erase old regimes.
Issue #1705 telemetry archival (`nt_tick_heartbeats` / `nt_account_snapshots`) does
**not** apply to this table — see `docs/DATABASE_REFERENCE.md` (High-volume NT telemetry).

Under the daily cadence the Sat/Sun 14:00 catch-up timers are a deep-failure
net, not a routine participant: every successful daily sweep refreshes the
completion marker, so the catch-up's 96-hour skip guard keeps it inert until
**four consecutive daily runs have failed**. The daily timer itself is the
first-line retry (a failed Tuesday sweep is retried Wednesday 23:30). A
catch-up that actually *does* work therefore means the sweep has been failing
for days — check `journalctl --user -u ralph-weekend-refresh.service` before
assuming it is routine. The engine-start reconciler
(`coordinator-market-schedule.sh`) defers to the sweep lock while a sweep is
in flight, so a mid-sweep reconciler fire logs a defer line instead of
resurrecting the engine (#1343).

| Environment variable | Default | Purpose |
|---|---:|---|
| `WEEKEND_REFRESH_MAX_EXCLUDED_PCT` | `25` | Abort when excluded **winners** exceed this integer percentage of the stale population. Measured in winners, not instrument roots — roots hold wildly unequal populations (ES and NQ alone are ~2,600 of ~20,000), so a root-share ceiling would pass a sweep that skipped most of the population and then write a completion marker as if it were full. If the sizing query fails the sweep **aborts** before the engine is touched — a ceiling that cannot measure must not let the run proceed, and the Sat/Sun catch-up retries. |
| `WEEKEND_REFRESH_TIMEOUT` | `0` | `0` is unbounded; a non-zero value restores the `timeout` escape hatch. |
| `WEEKEND_REFRESH_WATCHDOG_INTERVAL_SECONDS` | `300` | Progress-poll interval; `0` disables the watchdog. |
| `WEEKEND_REFRESH_HEARTBEAT_INTERVAL_SECONDS` | `3600` | Minimum interval between watchdog heartbeat Telegrams. |
| `WEEKEND_REFRESH_STALL_MINUTES` | `45` | Alert when no weekly score commit has occurred for this long. |

After a completed sweep, verify freshness coverage and payload-table size from
an authenticated `psql` session:

```sql
SELECT
  COUNT(DISTINCT w.id) FILTER (
    WHERE wft.computed_at >= NOW() - INTERVAL '8 days'
  ) AS fresh_non_archived,
  COUNT(DISTINCT w.id) AS total_non_archived,
  ROUND(
    100.0 * COUNT(DISTINCT w.id) FILTER (
      WHERE wft.computed_at >= NOW() - INTERVAL '8 days'
    ) / NULLIF(COUNT(DISTINCT w.id), 0),
    1
  ) AS coverage_pct
FROM winners w
LEFT JOIN winner_fresh_trades wft ON wft.winner_id = w.id
WHERE w.status != 'archived';

SELECT
  COUNT(*) AS payload_rows,
  pg_size_pretty(pg_total_relation_size('winner_fresh_trades')) AS total_size;
```

---

## Database Backup & Restore

Canonical procedure: **[BACKUP_RESTORE.md](BACKUP_RESTORE.md)** (issue #1707).

A full `pg_dump` of `ralph` to live disk is **not** the recovery path. `runs` is regenerable and huge; the irreplaceable money-path tables are dumped nightly, copied off-host, and proven by a weekly isolated docker restore. **Never restore onto production port 5432.**

### Operator cheat sheet

| Action | Command |
|--------|---------|
| Nightly dump (timer) | `ralph-db-backup.timer` — 06:00 UTC on ralph-live |
| Off-host copy | `scripts/sync-money-path-backup-offhost.sh` (called by the dump; dest = ralph-discovery `/root/ralph-backups/money-path`) |
| Weekly restore drill | `ralph-db-restore-drill.timer` — Sunday 07:00 UTC; docker on `127.0.0.1::<ephemeral>`, never 5432 |
| Inventory (read-only) | `bash scripts/inventory-money-path-state.sh --out /tmp/mp-inventory.json` |
| Provider snapshots | `bash scripts/check-provider-backup-coverage.sh` |
| Manual dump | `systemctl --user start ralph-db-backup.service` |
| Manual drill | `systemctl --user start ralph-db-restore-drill.service` |

RPO = 24h (daily logical dump). RTO = measured by the drill report (`rto_seconds`). WAL/`archive_mode` is **not** enabled on prod — see BACKUP_RESTORE.md.

---

## Deploy Scripts (V4.0.4+)

Two convenience scripts for restarting API and dashboard services after a `git pull` deploy:

### deploy-api.sh
Kills the existing API process and restarts it. No build step needed (Bun runs TypeScript directly).

```bash
ssh ralph-live "cd ~/live/ralph-trades-v3 && bash deploy-api.sh"
```

### deploy-dashboard.sh
Kills the existing dashboard process, runs `bun run build` (~60s), then starts the production server.

```bash
ssh ralph-live "cd ~/live/ralph-trades-v3 && bash deploy-dashboard.sh"
```

**Note:** These scripts are alternatives to `systemctl --user restart ralph-api/ralph-dashboard`. Use them when you need to ensure the old process is killed before starting fresh.

---

## Live Executor Service (V4.1.4+)

The live executor runs enabled strategies against CrossTrade/NinjaTrader in real-time, using IBKR for market data.

### Service Details

| Property | Value |
|----------|-------|
| Service | `ralph-live.service` |
| Type | **System-level** (requires `sudo`) |
| Installed at | `/etc/systemd/system/ralph-live.service` (copied by hand with `sudo`) |
| Repo source | `scripts/systemd/ralph-live.service`, manifest box `system:live` (moved from `engine/` by #1421) |
| Entry point | `python -m src.live` |
| User | `ubuntu` (was `administrator` pre-split; the repo copy still said `administrator` until #1421) |
| Restart | `on-failure`, RestartSec=30 |
| Logs | **journalctl** (not a log file — migrated from live-executor.log on 2026-04-24) |

> **⚠️ CRITICAL:** Unlike all other ralph services (engine, API, dashboard) which are **user-level**, `ralph-live.service` is a **system-level** service. You MUST use `sudo systemctl` (not `systemctl --user`).

### Commands

```bash
# Restart over SSH — NOPASSWD is configured for allowed verbs (restart, start, stop, is-active, show)
# Use bare unit name — NO .service suffix (sudoers matches exact string "ralph-live")
ssh ralph-live 'sudo -n /usr/bin/systemctl restart ralph-live'

# Check status (use is-active, not status — status requires tty)
ssh ralph-live 'sudo -n /usr/bin/systemctl is-active ralph-live'

# View recent logs (journalctl — NOT live-executor.log, which is stale since 2026-04-24)
ssh ralph-live 'journalctl -u ralph-live --since today --no-pager | tail -30'

# Check heartbeat (should show loop_age < 30s)
ssh ralph-live 'journalctl -u ralph-live --since "5 minutes ago" --no-pager | grep executor_heartbeat | tail -3'
```

> **NOPASSWD sudoers note:** Allowed verbs over SSH are `is-active`, `show`, `restart`, `start`, `stop`.
> Must use `/usr/bin/systemctl` (full path) and bare unit name `ralph-live` (not `ralph-live.service`).
> The old `echo "password" | sudo -S` pattern is no longer needed.

### When to Restart

- **NOT** for enabling/disabling/changing `live_strategies` rows — the executor hot-reloads them every 60s. See "Deploying / Changing `live_strategies`" below. Restarting to "apply a deploy" is unnecessary and risky near the open (cold-start serial bar-load can stall the watchdog).
- After deploying code changes to `engine/src/live/`
- If the executor exits cleanly with 0 enabled strategies
- If heartbeat `loop_age` exceeds 300s (watchdog should auto-restart, but check)

### Deploying / Changing `live_strategies` (hot-reload — NO restart) (#442)

**Doctrine: to activate or change a `live_strategies` row, INSERT/UPDATE the row with `is_enabled` and let the 60s hot-reload pick it up. Do NOT restart `ralph-live`. Do NOT mass-disable rows on a running executor.**

The executor hot-reloads `live_strategies` every 60s (`engine/src/live/executor.py` — `self._reload_interval = 60.0` at line 481; `_maybe_reload_strategies()` at line 814, fired from the tick loop at line 6496). A `ralph-live` restart is therefore never required to apply a deploy, and is actively risky near the open:

- **Restart-to-deploy is unnecessary AND risky near the open.** Cold-start does a serial bar-load (≈ N_instruments × 80s); the watchdog `WATCHDOG_STALL_SECONDS` must exceed it or the executor SIGTERMs itself mid-load into a silent restart loop (see `feedback_executor_watchdog_vs_barload`, PR #380).
- **Mass-disabling rows on a running executor is dangerous.** The 60s reload triggers a mass-resubscribe that can hang the executor when required IBKR market-data lines exceed the line limit (~10–11) — bench competes with live for lines and there is no priority (2026-06-01 Sunday-open IBKR incident, see `knowledge_ibkr_gateway_incident`).

**Deploy procedure:**

```sql
-- Activate / change a strategy: INSERT or UPDATE with is_enabled, then WAIT 60s.
-- Always scope UPDATEs (never an unfiltered live_strategies UPDATE — see gotcha #93
-- and feedback_no_unfiltered_live_strategies_updates; an unfiltered flip killed ~24h of
-- coverage on 2026-05-25).
UPDATE live_strategies SET is_enabled = true WHERE sim_account_id IN (...);
```

**Hot-reload verification log sequence** (journalctl, within ~60s of the DB change):

```bash
ssh ralph-live 'journalctl -u ralph-live --since "2 minutes ago" --no-pager | grep -E "strategy_change_detected|follower_accounts_loaded|contract_resolved|strategies_reloaded"'
```

Expect, in order:
1. `strategy_change_detected: added=[...] removed=[...]` (executor.py:837)
2. `follower_accounts_loaded: strategy_id=... sim=... followers=...` (executor.py:695)
3. `contract_resolved_crosstrade: strategy_id=... instrument=... nt_symbol=... account=...` (executor.py:751)
4. `strategies_reloaded: total=N added_instruments=... removed_instruments=...` (executor.py:1135)

Then assert the DB enabled-count matches the heartbeat `strategies=N`:

```bash
# DB count
cat /tmp/q.sql | ssh ralph-live 'PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph'   # SELECT count(*) FROM live_strategies WHERE is_enabled=true;
# Heartbeat
ssh ralph-live 'journalctl -u ralph-live --since "5 minutes ago" --no-pager | grep executor_heartbeat | tail -1'   # strategies=N must equal the DB count
```

> **Mass-disable guard (optional, not yet built):** a runtime warn/block on bulk `is_enabled=false` flips against a running executor is tracked as a follow-up — it ties into the #381 audit canary and the unfiltered-UPDATE guardrail. Until it ships, this doctrine + gotcha #93 are the controls.

### Watchdog & Heartbeat (V4.1.4)

The executor has an independent watchdog task (`_watchdog_loop`) that runs as a separate asyncio task from the main trading loop:

1. **Heartbeat** — logs `executor_heartbeat: strategies=N loop_age=Xs` every 30s
2. **IBKR keepalive** — touches IBKR bar buffers each heartbeat to prevent event loop stalls
3. **Stall detection** — if main loop hasn't iterated in 5 minutes, sends SIGKILL (systemd restarts in 30s)
4. **Bar staleness detection (V4.1.5)** — checks for instruments with no bar update in 5 min, auto-resubscribes

The system heartbeat timer also probes CrossTrade `/positions`. Two
consecutive failures produce one urgent Telegram page; continued failures are
deduplicated, and the first successful probe sends recovery. This check is
alert-only and never restarts NinjaTrader or `ralph-live` while broker position
state is unknown. State persists under `engine/state/ralph-live-heartbeat-crosstrade`.

The `loop_age` field shows seconds since the main loop last completed an iteration. Normal is 1-2s. If you see `loop_age` climbing past 30s, the main loop is lagging (likely CrossTrade API slowness or ib_async issues).

### Signal Pipeline Diagnostics (V4.1.5)

The executor logs `signal_pipeline` every 5 minutes showing why signals were or weren't generated:

```
signal_pipeline: total=39 session_blocked=0 risk_blocked=7 pause_blocked=0 cooldown_blocked=0 checked=32 has_position=0 no_signal=30 signal_found=2
```

| Field | Meaning |
|-------|---------|
| `total` | Total enabled strategies |
| `session_blocked` | Blocked by session window (outside RTH or near close) |
| `risk_blocked` | Entry stopped by a positive configured per-seat daily loss limit, `max_positions`, a lifecycle/settlement hold, operator disable, or another evidenced entry gate. Check `risk_block_breakdown` for the exact reason; max drawdown and fleet limits are diagnostic only. |
| `pause_blocked` | In failure pause (3+ consecutive order rejections) |
| `cooldown_blocked` | Within 15s trade cooldown |
| `checked` | Made it to `generate_signal()` |
| `has_position` | Already in a position (flat-position gate) |
| `no_signal` | Strategy evaluated but no entry condition |
| `signal_found` | Entry signal generated and order placed |

**Troubleshooting with pipeline log:**
- `risk_blocked = total` → Read `risk_block_breakdown` before acting; this count alone does not identify a shared cause.
- `session_blocked = total` → Outside trading hours or wrong day. Check VPS clock.
- `checked = N` but `signal_found = 0` for extended periods → Bars may be stale. Check for `ibkr_stale_bars_detected` in logs.
- No `signal_pipeline` logs at all → Main loop not running. Check heartbeat.

### Global Risk Limits

Configured in `.env` on VPS:

| Setting | Default | Current | Purpose |
|---------|---------|---------|---------|
| `RALPH_LIVE_MAX_GLOBAL_POSITIONS` | 10 | **200** | Legacy fleet-position threshold for observation only; does not veto configured entries. |
| `RALPH_LIVE_GLOBAL_DAILY_LOSS_LIMIT` | 5000 | 5000 | Legacy aggregate P&L threshold for observation only; does not shut off configured entries. |

These fleet thresholds remain visible in risk telemetry. Entry authority comes from the configured per-seat limit, lifecycle and operator state, session and position behavior, and actual broker restrictions.

### Behavior

1. Connects to IBKR Gateway for market data (1m bars, all subscribed instruments)
2. Loads all enabled strategies from `live_strategies JOIN winners`
3. Reconciles DB position state with CrossTrade positions
4. Runs strategies with their **original discovery parameters** (faithful execution)
5. Generates signals on a 1-second tick loop
6. Places orders via CrossTrade webhook (semicolon-delimited key=value pairs)
7. Detects fills via CrossTrade REST API position queries

### Default Session Windows

Strategies with NULL `session_start`/`session_end` in DB default to **RTH: 09:30-16:00 ET**. Outside this window, `can_enter()` returns False and no signals are generated. Session flatten fires at 15:59 ET for any open positions.

### Score & Parameter Semantics

| Field | Use | Example |
|-------|-----|---------|
| `w.apex_potential_score` | Display score (preferred) | 219.5 |
| `r.optimization_score` | Pre-refinement discovery score | 70.6 |
| `w.parameters` | Original discovery params (used by executor) | `{sl_ticks:5, tp_ticks:72}` |
| Refined params | Stored on refined_run, NOT used by executor | `{sl_ticks:6, tp_ticks:50}` |

---

## V4.0 Deployment Notes (Live Trading + Tradovate)

V4.0 adds Tradovate integration, live trading, performance monitoring, and daily data refresh.

### New Services (V4.0)

| Service | Schedule | Purpose |
|---------|----------|---------|
| ~~`ralph-data-refresh.timer`~~ | ~~23:00 UTC~~ | **RETIRED (issue #371)** — Tradovate REST fetch had no market-data entitlement; wrote 0 bars nightly. Bars now come from IBKR via `ralph-daily-ibkr-backfill.timer`. |
| `ralph-winner-reeval.timer` | 23:30 UTC (6:30 PM ET) | Re-evaluate winners for degradation |

> **`ralph-data-refresh.timer` is RETIRED (issue #371, Option A, 2026-06-05).** The
> Tradovate `getchart` REST call returned `OperationNotSupported` / `mode: None`
> on a free TRIAL login with no market-data entitlement — 0 usable bars every
> run, firing a `🚨 data_refresh FAILED` Telegram alert nightly. Nothing consumed
> the `<sym>_1m.parquet` it (didn't) write; the real bar source is IBKR/NT
> stitched parquet. Unit files were removed from the repo and the timer disabled
> on dora (`systemctl --user disable --now ralph-data-refresh.timer`). Do NOT
> restore it without a paid Tradovate market-data subscription. For bar recovery
> use `python3 scripts/ibkr_backfill.py --days 90` (see PARQUET_CACHE.md).

```bash
# Check timers are active and when they last ran
systemctl --user list-timers --all

# Manual winner re-evaluation
systemctl --user start ralph-winner-reeval.service
```

**Note:** No bars will be returned on weekends (Sat/Sun). Futures markets run Sunday 6PM ET through Friday 5PM ET.

### Tradovate API Auth

- Auth endpoint: `https://demo.tradovateapi.com/v1/auth/accesstokenrequest`
- **Google OAuth accounts MUST set a separate Tradovate password** — Google password won't work with the API
- Credentials are in `engine/.env` (NEVER commit to git)
- Environment: `demo` for paper trading, `live` for real money

### Live Trading Safety

```bash
# Check live trading status (should be disabled by default)
grep RALPH_LIVE_TRADING_ENABLED ~/live/ralph-trades-v3/engine/.env

# Enable for paper trading (demo only!)
sed -i 's/RALPH_LIVE_TRADING_ENABLED=false/RALPH_LIVE_TRADING_ENABLED=true/' ~/live/ralph-trades-v3/engine/.env
systemctl --user restart ralph-engine
```

### V4.0 Database Tables

| Table | Purpose |
|-------|---------|
| `winner_performance` | Daily re-evaluation metrics |
| `sim_accounts` | Tradovate SIM accounts |
| `live_strategies` | Enabled strategies with risk config |
| `live_orders` | Order history |
| `live_positions` | Position tracking |
| `live_fills` | Fill details |

### V4.0 API Endpoints

All live trading endpoints are at `/api/live/*`. Key endpoints:
- `GET /api/live/status` — Overall status
- `GET /api/live/strategies` — Enabled strategies
- `POST /api/live/strategies/:winnerId/enable` — Enable a winner
- `GET /api/live/winners-available` — All winners eligible for live

---

## V3.14.0 Deployment Notes (Fractional Contract Sizing)

V3.14 adds contract size as a Bayesian hyperparameter to improve strategy diversity.

### The Problem Solved

104/106 winners were from `mr` (mean reversion). Other strategies had massive drawdowns ($350K-$417K) exceeding Apex's $2,500 limit.

### The Solution

Trade smaller contract sizes (0.1-2.0 contracts):
- 0.1 contracts = 1 micro = $0.52 fee/trade
- 0.5 contracts = 5 micros = $2.60 fee/trade
- 1.0 contracts = 1 full = $1.55 fee/trade

### Configuration

```env
# V3.14: Contract Size Exploration
RALPH_CONTRACT_SIZE_EXPLORATION=true
RALPH_CONTRACT_SIZES=0.1,0.2,0.5,1.0,2.0
```

### Database Migration

```bash
PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f scripts/migrate_v3-14_contract_size.sql
```

### Retrospective Analysis Script

Analyzes existing high-drawdown runs at smaller contract sizes:

```bash
cd ~/live/ralph-trades-v3/engine
source .venv/bin/activate

# Dry run first
python ../scripts/retrospective_contract_sizing.py --dry-run --limit 100

# Full run with parallel workers
python ../scripts/retrospective_contract_sizing.py --limit 5000 --workers 5
```

### Results from V3.14 Retrospective

| Strategy | Winners Found |
|----------|---------------|
| mr | 8 |
| donchian | 5 |
| trend | 4 |
| orb | 3 |
| **Total** | **20** |

---

## V4.1 Live Trading Operations

### Live Executor Management
```bash
# Live executor is SYSTEM-LEVEL — use sudo -n (NOPASSWD configured for restart/start/stop/is-active/show)
# ALWAYS use bare unit name (ralph-live, NOT ralph-live.service) and full systemctl path
ssh ralph-live 'sudo -n /usr/bin/systemctl restart ralph-live'
ssh ralph-live 'sudo -n /usr/bin/systemctl is-active ralph-live'

# Check executor process
ssh ralph-live "ps aux | grep 'src.live' | grep -v grep"

# View logs (journalctl — live-executor.log is stale since 2026-04-24 systemd migration)
ssh ralph-live 'journalctl -u ralph-live --since today --no-pager | tail -30'

# Check recent signals and rejections
ssh ralph-live 'journalctl -u ralph-live --since "1 hour ago" --no-pager | grep -E "executing_signal|order_rejected"'
```

### CrossTrade Troubleshooting

CrossTrade is the primary order execution broker (V4.1). Webhook-based, cloud-routed.

**Test CrossTrade connectivity:**
```bash
# Check API (should return 200 with positions array)
source ~/live/ralph-trades-v3/engine/.env
curl -s 'https://app.crosstrade.io/v1/api/positions' \
  -H "Authorization: Bearer $CROSSTRADE_SECRET_KEY"
```

**Common issues:**
- `"Market data unavailable for '{INSTRUMENT}'"` — NinjaTrader needs an open chart for that instrument. Open a chart in the NinjaTrader sim account.
- DNS resolution failures — transient VPS networking issue. Executor auto-retries with backoff.
- `?account=` filter is BROKEN on CrossTrade REST API — executor filters client-side. Don't rely on server filtering.
- `cancelallorders` webhook command is GLOBAL — cancels ALL orders on ALL accounts, not per-account.

**Webhook format (semicolon-delimited key=value):**
```
key={secret};command=place;account=SimRalph-1;instrument=MES 06-26;action=buy;qty=1;order_type=market;tif=day;take_profit=16ticks;stop_loss=32ticks;
```

**Manual test trade:**
```bash
source ~/live/ralph-trades-v3/engine/.env
curl -s -X POST "$CROSSTRADE_WEBHOOK_URL" \
  -H 'Content-Type: text/plain' \
  -d "key=$CROSSTRADE_SECRET_KEY;command=place;account=SimRalph-2;instrument=NG 05-26;action=buy;qty=1;order_type=market;tif=day;take_profit=20ticks;stop_loss=10ticks;"
```

### Health Check Script (V4.1)

`scripts/live-trading-check.sh` runs every 30 min via cron. Checks:
- IB Gateway container + port 4001
- Live executor service (ralph-live) via sudo systemctl
- IBKR bars loaded per instrument
- CrossTrade API connectivity (Bearer auth)
- NinjaTrader market data rejections (detects "Market data unavailable" pattern)
- High rejection rate (>10 in 30 min)
- Engine service + throughput (runs/hour)
- API and dashboard services (via process check, not systemctl)
- Open positions and per-strategy P&L
- Stale strategies (no trades in 3 days)

**Cron schedule:**
```
# Every 30 min Mon-Fri
1,31 * * * 1-5 ~/live/ralph-trades-v3/scripts/live-trading-check.sh
# Sunday evening (market open prep)
1,31 22-23 * * 0 ~/live/ralph-trades-v3/scripts/live-trading-check.sh
# Pre-market hard gates (12:30 UTC) — issue #202
30 12 * * 1-5 ~/live/ralph-trades-v3/scripts/live-trading-check.sh
# Full report at 9 AM ET
0 13 * * 1-5 ~/live/ralph-trades-v3/scripts/live-trading-check.sh --report
# Post-market audit invocation (22:00 UTC) — issues #202, #204
0 22 * * 1-5 ~/live/ralph-trades-v3/scripts/live-trading-check.sh
```

**Auto-fixes:** Restarts ralph-live, ralph-api, ralph-dashboard, ib-gateway container if down. `ralph-engine` is restarted only when it is not intentionally paused; if `engine/state/mode.json` has `auto_robustness=false` and `refinement_workers=0`, discovery is considered intentionally down and the health check must not restart it.
**Manual-fix alerts:** NinjaTrader data subscriptions (open charts), CrossTrade auth failures.

#### Pre-market hard gates (12:30 UTC, issue #202)

The 12:30 UTC weekday invocation runs additional gates that, on FAIL, write a CRITICAL line to `/tmp/ralph-health.log`, send a Telegram alert, append a `result=fail` row to `logs/audit-runs.jsonl`, and exit non-zero so a paired wrapper can refuse to enable trading.

| Gate | Verdict | Trigger |
|---|---|---|
| **Gate 1** | FAIL | Zero `live_strategies` rows where `is_enabled = TRUE` |
| **Gate 1** | WARN | Enabled count dropped >50% vs. last `audit-runs.jsonl` row mentioning `<N> strategies` |
| **Gate 2** | NOTE | Enabled strategies have NULL `session_start` or `session_end`; executor/runtime defaults them to RTH `09:30–16:00 ET`, so this is not a hard blocker. Use explicit sessions later for instruments where RTH is wrong (CL/GC/ZF/6B). |
| **Gate 3** | WARN | All enabled strategies have NULL or >7d-old `last_signal_time` **and** there are zero `live_orders` in the last 7 days (suspicious bulk redeploy without warmup) |
| **Gate 4** | FAIL | No `*_<YYYYMMDD>.parquet` in `engine/data/daily_bars/` for prior business day **AND** prior session had `live_orders > 0` |
| **Gate 4** | FAIL | No prior-day parquet **AND** prior session had zero `live_orders` **AND** a date-bounded prior-business-day `ralph-live` journal restart appears **AND** no newer daily-bars exist (silent-zombie signature) |
| **Gate 4** | NOTE | No prior-day parquet, but newer daily-bars exist; historical silent day is already recorded and should not block today. |
| **Gate 5** | always | At 22:00 UTC, ALWAYS invokes `post_market_audit.py --skip-nt-csv --date <today>` regardless of trade count — see "Post-market audit-trigger contract" below |
| **Gate 8** | CRITICAL / WARN | An enabled strategy older than three days has no signal attempt in five days. Non-bench rows are CRITICAL; explicit `role='bench'` rows are WARN. See the cause-specific recovery contract below. |
| **Gate 8** | FAIL | The database query fails; inability to measure signal liveness is not a clean result. |

Override knobs (operator-initiated only):
- `RALPH_INVOCATION_PHASE_OVERRIDE=pre_market|post_market|other` — force a specific phase regardless of clock (for tests; do not set in cron)
- `RALPH_HEALTH_LOG=/path/to/log` — redirect the CRITICAL log
- `RALPH_AUDIT_LOG=/path/to/jsonl` — redirect the audit-runs log
- `RALPH_SKIP_POST_MARKET_AUDIT=1` — skip Gate 5 audit invocation (maintenance windows only)

Simulation tests for the pre-market gates live at `scripts/test_live_trading_check.sh` and use a stub-harness PATH (psql, curl, docker, etc. are mocked) so the gate logic can be exercised without a database. Run with `bash scripts/test_live_trading_check.sh` — tests cover the FAIL paths for Gates 1 and 4, Gate 2's note-only behavior, the healthy-state path, and the `phase=other` no-fire path.

Gate 8 measures the latest signal attempt as
`GREATEST(live_strategies.last_signal_time, newest live_orders.created_at)`.
`last_signal_time` advances only after a successful send, while `live_orders`
records rejected attempts too. Read the emitted `cause` before acting:

- `cause=no_signal` means there is no order row, or the newest order filled and
  the strategy has since gone silent. Follow the subscription path: inspect
  `ensure_subscriptions_gap_detected`, restart `ralph-live`, and only replace the
  strategy if the signal path remains dead.
- `cause=order_send_failed` means a signal was generated but its newest order did
  not fill. Inspect CrossTrade/NT reachability and `order_rejected` logs. Do not
  disable or replace the strategy on this branch; the persisted order proves the
  signal generator is alive.

#### Rotating copy-path canary (#1268, #1427, #1428)

The weekday 12:45 UTC `ralph-copy-path-canary.timer` is operator-armed and the
wrapper additionally requires `COPY_PATH_CANARY_ENABLED=1`; otherwise it places
no orders. When armed, it selects a leader/follower route and the seat's live
instrument, then verifies an enabled copier tab for the exact master, follower,
and current contract before ordering. `SKIP_NO_COPIER_ROUTE` and
`SKIP_ROUTE_UNVERIFIABLE` place zero orders and page at WARNING because the route
was not tested.

Fill detection reads webhook-written `nt_executions` rows and does not wait for
the later reconciler classification. A late leader row becomes
`LAYER1_NO_LEADER_FILL_OBSERVED` (WARNING); a second read still finding no row is
a real Layer-1 alarm. After every entry attempt, flatten verification settle-polls
CrossTrade positions and independently accepts `nt_executions` netting only when
the window is non-empty and all sides are recognized. Failure of both surfaces is
SYSTEM-CRITICAL. Final flatness is not a successful receipt by itself: after the
exit, the canary also requires quantity-complete source and follower entry/exit
legs, no direct follower fallback flatten, and realized-P&L divergence within the
instrument's pessimistic round-trip slippage budget. A partial/missing mirror exit
is `FAIL_MIRROR_PARITY` even if both accounts are later flat. `orders_placed`
includes both entry and flatten orders.

Follower rows from the canary are reclassified as `copy_path_canary_mirror` so
the post-market copy-parity audit excludes them. Tagging refuses ambiguous routes,
zero-order runs, or row counts above the leader fill count; a refusal stays visible
as a WARNING rather than hiding a possibly genuine live mirror.

```bash
ssh ralph-live "systemctl --user status ralph-copy-path-canary.timer"
ssh ralph-live "tail -50 ~/live/ralph-trades-v3/engine/copy_path_canary.log"
```

#### Post-market audit-trigger contract (issues #202, #204)

**The post-market audit fires Mon-Fri at 22:00 UTC unconditionally on market days, regardless of trade count.** This replaces the prior implicit short-circuit where a zero-trade day produced no audit row, no `audit-runs.jsonl` entry, and no forensic record (Friday 2026-05-08 incident).

The contract has three independent layers:

1. **Ralph audit producer** — `scripts/live-trading-check.sh` Section 9 detects `INVOCATION_PHASE=post_market` and runs `post_market_audit.py --skip-nt-csv --date <today>` via the engine venv. A successful invocation writes a `post_market_reverse_check source=cron` row; it deliberately does not impersonate the forensic consumer.

2. **DORA forensic consumer** — the `post-market-audit` workflow consumes the audit artifact, performs the forensic/auto-filing steps, and writes the canonical `post_market source=cron` row.

3. **Mac-side reverse check (defense-in-depth)** — `scripts/audit_reverse_check.sh` runs daily at 22:30 UTC (16:30 MDT during DST) via the DORA cron `ralph-audit-reverse-check`. It SSHes to ralph-live, runs `audit_runs_today.sh post_market today cron`, and alerts via Pulse/Telegram if no forensic-consumer `source=cron` entry exists for today's UTC date. Neither the producer's `source=nightly-batch` row nor the health check's `post_market_reverse_check` row satisfies this check (#1396), so a healthy producer can no longer mask a failed DORA consumer/auto-filer.

Reading the audit log:
```bash
# Did the post-market audit run today?
ssh ralph-live '~/live/ralph-trades-v3/scripts/audit_runs_today.sh post_market today'
# Forensic consumer only (the reverse-check contract):
ssh ralph-live '~/live/ralph-trades-v3/scripts/audit_runs_today.sh post_market today cron'
# Last 7 days of all check runs
ssh ralph-live '~/live/ralph-trades-v3/scripts/audit_runs_today.sh all 7'
```

The audit artifact's authoritative Category F/I verdict count is the anchored
`AUDIT_CAT_F_COUNT=<n>` line emitted from the final category rollup. Consumers
must not count `F_BUG` or `CATEGORY F` prose across the whole artifact: degraded
rows intentionally retain their pre-downgrade explanation, and the legacy grep
inflated `cat_f` with those explanations (#1155). The wrapper prefers the
anchored token and emits a warning before using its legacy fallback for older
artifacts.

If the Mac-side reverse-check fires, the runbook is:
1. SSH to dora and run the helper manually — confirm the missing entry.
2. Check `journalctl -u cron` (or equivalent) for the dora-side 22:00 UTC run.
3. Check `/tmp/ralph-health.log` for any CRITICAL line at the 22:00 UTC mark.
4. If none, the cron itself failed — restart cron / re-deploy `live-trading-check.sh`.
5. Once recovered, manually re-run: `ssh ralph-live 'cd ~/live/ralph-trades-v3 && bash scripts/live-trading-check.sh'` with `INVOCATION_HOUR` close to 22 (or set `RALPH_INVOCATION_PHASE_OVERRIDE=post_market` for an out-of-window manual invocation).

### Forward-test bench coverage and capacity alarms (#1431, #1441, #1464)

The nightly `forward-test-bench-refresh` treats missing firm coverage as a
configuration alarm with exit code **7**, separate from systemic refresh errors.
The wrapper pages immediately, still runs catalog verification and the
evidence-velocity allocator, then exits 7. Other non-zero refresh exits abort the
downstream steps as before.

`bun scripts/refresh_bench.ts status` reports every held firm, including disabled
or missing `forward_test_config` rows. Its coverage verdicts are:

- `uncovered_held` — the firm holds a non-terminal account but has no config row,
  is disabled, or has zero target capacity; pages immediately.
- `bench_decayed` — the firm was seeded before but now has zero active bench rows;
  pages immediately and requires an explicit `enroll --first-run --confirm` repair.
- `never_seeded` — zero bench history; stays warning-only for 48 hours from the
  oldest held account, then pages. Unknown age fails loud.
- `ok` / `idle` — coverage exists, or the firm holds no non-terminal accounts.

The classifier is the sole writer of the coverage-gap paging channel. The
first-run enrollment guard may explain a skip in the journal, but it must not
bypass the `never_seeded` grace window or page a broader population.

A regime-capacity load failure remains fail-open: all instruments become
unmeasured and stay seatable. The refresh persists the consecutive-failure streak
at `$XDG_CACHE_HOME/ralph/regime_capacity_failures.json` (or
`~/.cache/ralph/regime_capacity_failures.json` when unset), includes it
ahead of the digest's truncated row-error list, and emits a dedicated WARNING at
three consecutive failed refreshes. A successful load resets the streak. Diagnose
the snapshot producer and cache source rather than treating the warning as an
enrollment failure; `REGIME_CAPACITY_FAILURE_STATE_PATH` is a test/diagnostic path
override, and an empty value disables persistence.

```bash
ssh ralph-discovery "cd ~/live/ralph-trades-v3 && bun scripts/refresh_bench.ts status"
ssh ralph-discovery "journalctl --user -u forward-test-bench-refresh --since today --no-pager"
```

### Enabled Live Strategies (Current)

| ID | Strategy | Instrument | Account | Contract Size |
|----|----------|------------|---------|---------------|
| 5 | Trend MTF | ES.v.0 → MES | SimRalph-1 | 0.5 (5x MES) |
| 7 | Grid Scalp | NG.v.0 | SimRalph-2 | 2.0 |
| 8 | Trend Crossover | YM.v.0 → MYM | SimRalph-3 | 0.5 (5x MYM) |
| 9 | Trend MTF | YM.v.0 | SimRalph-4 | 1.0 |

### Contract Roll Schedule

Executor uses NinjaTrader instrument format: `{BASE} {MM-YY}`.

- **Quarterly index futures** (ES, NQ, YM, RTY): Roll after 14th of delivery month (Mar/Jun/Sep/Dec)
- **Treasury futures** (ZN, ZB, ZF, ZT, UB): Use the Mar/Jun/Sep/Dec cycle,
  but roll after the 25th of the preceding month so the executor leaves the
  contract before its delivery window
- **Monthly** (NG, CL, HG, PL): Roll after 25th of the month BEFORE delivery
  - Example: NG April delivery expires ~March 27, so after March 25 use NG May (`NG 05-26`)

### Telegram Trade Notifications

The executor sends Telegram notifications on every trade execution with:
- Action (Buy/Sell), quantity, instrument
- Strategy name and ID
- Account name (e.g., SimRalph-2)
- TP/SL in ticks
- Order status

Config: `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in engine/.env.

## Silent Rejection Detection (V4.1.18 + V4.1.28, issue #102)

Three layers detect silent NinjaTrader / CrossTrade order rejections that
would otherwise leave Ralph blind to a position that can blow a real
prop-firm account.

### Layer 1 — Entry-rejection alerts (V4.1.18)

When CrossTrade returns `Rejected` for a bracket-send, `_notify_rejection_alert`
fires a Telegram alert on the **first rejection per day per strategy** (was 10+
before V4.1.18). 30-min cooldown after 3 consecutive failures prevents runaway
alert spam. Daily counter resets at session boundary.

### Layer 2 — Sim-vs-DB position reconcile (V4.1.18)

`_reconcile_positions()` runs every 300s during session hours. For each
active strategy it queries CrossTrade `/positions` for the **sim master
account** (the one Ralph sends brackets to) and compares net position to
`live_strategies.current_position`. Mismatch → `_notify_reconcile_mismatch`
Telegram alert (deduped 5 min per strategy). DB position auto-corrected
on the next pass; orphan positions on the sim are flattened automatically.

### Layer 3 — Sim-vs-Follower divergence (V4.1.28, NEW)

The sim master and the real prop-firm follower account are independent
failure domains. CrossTrade copy-trade replicates fills sim→follower, but
if a fast market move causes the follower's protective stop to be rejected
(e.g. the 2026-04-29 Bulenox incident: stop price below market), the sim
gets stopped out cleanly while the real account stays open with no stop.

`_check_follower_divergence` polls CT `/positions` (unfiltered, client-side
filter per gotcha #22), compares each follower in
`LiveStrategy.follower_accounts` to `strategy.current_position`, and
requires 2 consecutive divergent reads ~3s apart before reporting (anti-flap).

Two layers fire the check:
- **Post-bracket fast-poll:** `_post_bracket_follower_check` runs at +5s
  and +15s after every sim bracket fill (only for strategies with at
  least one follower). Catches near-instant copy-trade rejections.
- **Periodic reconcile:** appended to the end of the existing 300s
  `_reconcile_positions()` loop. Catches steady-state divergence from
  silent rejections of stops armed mid-position.

Telegram alerts deduped per `(strategy_id, follower_account)` via the
Postgres-backed `alert_dedup` table, 30-minute window (issue #224; was an
in-memory 300s window before that).
**CRITICAL** severity tag fires when sim is flat AND follower is non-zero
(= naked exposure on a real-money account).

### Optional — Auto-flatten on critical divergence

`RALPH_AUTO_FLATTEN_FOLLOWER_DIVERGENCE` env var (default `false`). When
`true`, the divergence handler arms the three-condition remediation gate
(issue #1475) on the sim-flat / follower-open scenario only — it does NOT
flatten on the first fired alert:

1. wait `ralph_copy_aware_flatten_settle_s` (default 15s), then reconfirm via
   `_check_follower_divergence` that the follower is still naked;
2. query CT `/orders` and refuse to flatten if any working order with remaining
   quantity exists on that instrument (the broker's bracket is mid-fill — gotcha #88);
3. only then call `ct_trader.flatten_position(follower, instrument)`.

Both no-op legs fail closed (a degraded re-read or an unreadable `/orders` sends
nothing). The CRITICAL naked-follower page still fires immediately — only the
flatten decision waits. Every outcome writes an `auto_flatten_attempt` row to
`nt_rejection_events` with the verdict in `action_taken`.

Postgres-backed `alert_dedup` applies with a **30-minute** window per
`(strategy_id, follower_account)` (issue #224 — the in-memory 300s window is
gone), so we never spam closeposition webhooks. Separate Telegram alert fires
after an actual flatten attempt so the operator sees Ralph took an action.

**First deploy ships alert-only.** Flip the flag after at least one
observed real divergence with correct alert + manual flatten outcome.

```bash
# Enable (after manual verification of the alert path)
echo 'RALPH_AUTO_FLATTEN_FOLLOWER_DIVERGENCE=true' >> engine/.env
sudo systemctl restart ralph-live
```

### CrossTrade timeout reconciliation and copy-aware flattening

A webhook timeout is an **unknown broker outcome**, not a rejection. Ralph does
not retry the order: it registers the send as pending from the pre-send timestamp
and lets the NT/CrossTrade reconciliation ladder either adopt the fill or discard
the never-executed order. A blind retry can double-fill a funded account.

When Ralph itself flattens a sim master after a naked-bracket, stop-rejection, or
orphan-reconcile event, copy-aware emergency flattening waits for the copier to
settle, checks each follower, and flattens only followers that remain open. This
is separate from the periodic divergence auto-flatten flag above and defaults on.

| Environment variable | Default | Purpose |
|---|---:|---|
| `RALPH_CROSSTRADE_WEBHOOK_TIMEOUT_S` | `15` | HTTP timeout; expiration enters reconciliation and never means rejected |
| `RALPH_CROSSTRADE_WEBHOOK_MAX_CONCURRENCY` | `8` | Maximum simultaneous entry webhook posts |
| `RALPH_CROSSTRADE_WEBHOOK_JITTER_MS` | `150` | Small entry-burst jitter; risk-reducing commands bypass it |
| `RALPH_COPY_AWARE_EMERGENCY_FLATTEN` | `true` | Reconcile followers after Ralph flattens their sim master |
| `RALPH_COPY_AWARE_FLATTEN_SETTLE_S` | `15` | Copier settlement window before follower re-check |

These settings are cached. After changing them, restart `ralph-live` and verify
the new process is healthy before treating the override as active.

### Audit trail — `nt_rejection_events`

All four alert paths write to `nt_rejection_events` for forensics. Failures
to write are caught with `log.warning` — trading paths never block on
audit writes. Migration: `engine/scripts/migrate_v4-1-28_rejection_events.sql`
(idempotent — `information_schema` guard).

```bash
# Recent events by type (last 7 days)
PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c "
SELECT event_type, COUNT(*) AS n, MAX(detected_at) AS last
FROM nt_rejection_events
WHERE detected_at > NOW() - INTERVAL '7 days'
GROUP BY event_type ORDER BY n DESC;
"

# Drill down on follower divergences this session
PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c "
SELECT strategy_id, sim_account, follower_account, instrument,
       sim_pos, follower_pos, action_taken, detected_at
FROM nt_rejection_events
WHERE event_type = 'follower_divergence'
  AND detected_at > NOW() - INTERVAL '24 hours'
ORDER BY detected_at DESC;
"

# Auto-flatten attempts (review before re-enabling auto-flatten)
PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c "
SELECT strategy_id, follower_account, instrument, follower_pos, action_taken, detected_at
FROM nt_rejection_events
WHERE event_type = 'auto_flatten_attempt'
ORDER BY detected_at DESC LIMIT 50;
"
```

### Manual override — flatten a follower yourself

If a Layer-3 alert fires CRITICAL and auto-flatten is disabled, the
fastest manual response is the CrossTrade `closeposition` webhook from
the Ralph CLI:

```bash
ssh ralph-live
cd ~/live/ralph-trades-v3
source engine/.venv/bin/activate
python3 -c "
import asyncio
from src.crosstrade.auth import CrossTradeAuth
from src.crosstrade.client import CrossTradeClient
from src.crosstrade.trading import CrossTradeTrader
async def main():
    t = CrossTradeTrader(CrossTradeClient(CrossTradeAuth()))
    ok = await t.flatten_position('BX103090-01', 'ES.v.0')  # ← edit account + instrument
    print('flattened:', ok)
asyncio.run(main())
"
```

Always verify on the broker UI afterward — `closeposition` is fire-and-forget.

---

## Full-universe discovery evidence refresh (#1952)

This is a **new unattended production DB write path**, but it is isolated from
the money path. `ralph-discovery-evidence-refresh` runs on `ralph-discovery`,
reads a successful IBKR cache-generation receipt, freezes the full mode-correct
winner inventory, replays it with bounded workers, and commits only append-only
discovery publication tables. One service login has only the
`ralph_discovery_publication_writer` NOLOGIN capability. A second credential has
only `ralph_discovery_retention_writer` and can target an older publication for
pruning after local SHA-256 and gzip verification. Neither has DML on
`live_strategies`, `prop_farm_accounts`, orders, positions, or executions.

The system-level `ralph-parquet-sync.service` is the primary trigger: only a
successful sync with a receipt whose partition hashes validate starts the root
user service. It retries bounded late-producer windows at 23:15, hourly through
03:15, then 06:15 and 09:15 UTC, and records a receipt-file marker only after
the consumer succeeds. Repeated syncs therefore do not repeat a completed
heavy run. The 00:30 UTC user timer is an inventory/catch-up trigger, not
evidence that data is ready. The consumer independently validates every receipt
hash, hard-links the validated generation into its run directory, and fails
closed on a partial transfer. `ralph-discovery-evidence-watchdog.timer` checks
positive publication liveness at 14:00 UTC.

### First install / migration (operator action)

The parquet bridge is intentionally a **system** unit on `ralph-discovery`; the
refresh and watchdog are **root user** units on `ralph-discovery`. Do not copy
the bridge into the user unit directory (that creates a second, unsupervised
sync rail), and do not install the refresh as a system service (its user-bus
and engine ownership boundary would be lost).

```bash
# ralph-discovery: install the system-scoped producer/sync bridge
ssh ralph-discovery 'cd ~/live/ralph-trades-v3 && sudo install -m 0644 scripts/systemd/ralph-parquet-sync.service /etc/systemd/system/ && sudo install -m 0644 scripts/systemd/ralph-parquet-sync.timer /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now ralph-parquet-sync.timer'

# ralph-discovery: install the root user refresh/watchdog rail
ssh ralph-discovery 'cd ~/live/ralph-trades-v3 && install -d -m 0755 ~/.config/systemd/user && install -m 0644 scripts/systemd/ralph-discovery-evidence-refresh.service scripts/systemd/ralph-discovery-evidence-refresh.timer scripts/systemd/ralph-discovery-evidence-watchdog.service scripts/systemd/ralph-discovery-evidence-watchdog.timer ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now ralph-discovery-evidence-refresh.timer ralph-discovery-evidence-watchdog.timer'

# Run once, as the database owner, before enabling DISCOVERY_REFRESH_PUBLISH=1.
# Never paste a production password into shell history.
ssh ralph-live 'cd ~/live/ralph-trades-v3 && psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f scripts/migrate_2026-09-16_1952_discovery_refresh_storage.sql'
```

Create two dedicated LOGIN roles with independent generated passwords, grant
one only `ralph_discovery_publication_writer` and the other only
`ralph_discovery_retention_writer`, and place their local tunnel DSNs in the
discovery host's root-only
`~/.config/ralph/discovery-refresh-writer.env` (mode `0600`) as
`DISCOVERY_PUBLISH_DATABASE_URL` and `DISCOVERY_RETENTION_DATABASE_URL`.
Neither URL is optional when `DISCOVERY_REFRESH_PUBLISH=1`. Do not reuse the
API, owner, or money-path login, and never print either DSN during verification.

Verify the migration's writer capability and both manager boundaries before
the first scheduled run. A missing migration or a bridge installed in the
wrong manager must fail closed; do not work around it by granting the refresh
service direct writes to money-path tables.

```bash
# Status and progress
ssh ralph-discovery 'systemctl --user status ralph-discovery-evidence-refresh --no-pager'
ssh ralph-discovery 'tail -n 50 ~/live/ralph-trades-v3/engine/discovery_refresh.log'
ssh ralph-discovery 'find ~/live/ralph-trades-v3/engine/state/discovery_refresh -name completion.json -printf "%T@ %p\n" | sort -n | tail'

# Shadow run: capture/artifacts only, no DB write
ssh ralph-discovery 'cd ~/live/ralph-trades-v3 && DISCOVERY_REFRESH_PUBLISH=0 bash scripts/discovery-refresh-wrapper.sh'

# Resume is automatic: use the same command. The frozen SQLite manifest resets
# interrupted processing leases and retains completed winner outcomes.
ssh ralph-discovery 'systemctl --user restart ralph-discovery-evidence-refresh'

# Inspect the latest append-only publication and run receipt
ssh ralph-live 'psql "$DATABASE_URL" -X -c "SELECT publication_id, candidate_count, as_of, published_at FROM discovery_evidence_publications ORDER BY published_at DESC LIMIT 3;"'
```

Failure/rollback:

1. Disable the writer without deleting evidence:
   `systemctl --user disable --now ralph-discovery-evidence-refresh.timer` on
   `ralph-discovery`, then stop `ralph-discovery-evidence-refresh.service` and
   verify that service is inactive. Disabling a timer does not stop an already
   running oneshot, whose process retains the writer-enabled environment it
   received at startup. Set `DISCOVERY_REFRESH_PUBLISH=0` in the authoritative
   root-only `/root/.config/ralph/discovery-refresh-writer.env`. The service
   loads that file after `engine/.env`, so changing only `engine/.env` does not
   reliably disable publication. Keep the writer file owned by root at mode
   `0600`, then run `systemctl --user daemon-reload` before any attended retry.
2. Leave the last good publication in place. The API continues serving it and
   reports honest freshness; failed/partial runs never become latest.
3. Fix the receipt, capacity, or replay failure and restart the service. Do not
   edit `progress.sqlite3`; the frozen manifest is the resume boundary.
4. For a source backfill, repair IBKR data on `ralph-live`, let
   `discovery_data_receipt.py` publish a new generation, run the system parquet
   sync, then start the refresh. Never waive `missing_market_sessions`.

Artifacts are `evidence.jsonl.gz` plus `publication-metadata.json` and
`completion.json` below `engine/state/discovery_refresh/<run-id>/`. Preserve at
least the current and previous successful run; verify gzip and the recorded
SHA-256 before restoring or using an artifact for audit.

The database keeps normalized rows for the current and previous successful
publication. Older immutable publication/attempt/commit metadata remains, with
an append-only `discovery_publication_archive_receipts` row pointing to the
artifact SHA-256. The discovery host retains every artifact for at least seven
days and at least seven completed publications (the count can be higher during
the age window). To
restore an archived publication for analysis, first compare `sha256sum` with
the archive receipt, run `gzip -t`, and read/reconstruct it from the exact
`source_revision` recorded in the publication; do not edit or reuse its old
publication ID. Pinned API reads return 410 and the checksum while it is outside
the hot tier.
