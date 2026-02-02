# AI Agent Starting Prompt - Ralph Trades V3

**Use this prompt when handing off Ralph Trades V3 to a new AI agent:**

---

I'm taking over development of **Ralph Trades V3**, a self-learning strategy discovery engine with Apex Trader Funding integration.

## Current State

- **Version:** 3.4.3 (Parallel Performance Edition)
- **Status:** Production - Coordinator + 5 workers running on VPS
- **VPS:** dora (69.30.247.103)
- **SSH:** `ssh dora` (configured in ~/.ssh/config)

## Quick Health Check (Run First!)

```bash
# Check if coordinator is running (should see 6 processes: 1 coord + 5 workers)
ssh dora "ps aux | grep coordinator | grep -v grep | wc -l"

# Check run rate (should be 30-60 runs/min)
ssh dora "PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \"SELECT COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '1 minute';\""

# Check winner rate
ssh dora "PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \"SELECT COUNT(*) FROM runs WHERE failure_reason IS NULL AND run_timestamp > NOW() - INTERVAL '1 hour';\""
```

## What I've Read

I've reviewed the following documentation:
1. `docs/PROJECT_OVERVIEW.md` - Complete architecture and concepts
2. `docs/RUNBOOK.md` - **Operations playbook (START HERE for ops)**
3. `docs/DATABASE_REFERENCE.md` - Schema and common queries
4. `docs/KNOWN_ISSUES.md` - Bugs and their fixes
5. `docs/PLAN_v3-4-3.md` - V3.4.3 implementation details

## What I Understand

Ralph V3 is a machine learning-powered strategy discovery engine that:
- Uses **Thompson Sampling** for strategy selection
- Uses **Bayesian Optimization** for parameter search
- Runs **5 parallel workers** via a coordinator process
- Uses **tiered evaluation** (quick filter → robust → Apex)
- Evaluates strategies against Apex Trader Funding Phase 1, 2, 3 requirements
- Stores all results in PostgreSQL

**Key V3.4.3 Features:**
- Parallel workers (5x throughput)
- Tiered evaluation (3.5x compute savings)
- Constrained parameter ranges (tp_ticks: 4-200, sl_ticks: 4-100)
- 1,180+ winners/hour production rate

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                    RALPH V3.4.3 PARALLEL                        │
├─────────────────────────────────────────────────────────────────┤
│                                                                 │
│   ┌─────────────────────────────────────────────────────────┐   │
│   │                     COORDINATOR                         │   │
│   │   - Spawns/monitors 5 workers                           │   │
│   │   - Handles graceful shutdown                           │   │
│   └─────────────────────────────────────────────────────────┘   │
│                              │                                  │
│        ┌─────────┬───────────┼───────────┬─────────┐            │
│        ▼         ▼           ▼           ▼         ▼            │
│   ┌────────┐ ┌────────┐ ┌────────┐ ┌────────┐ ┌────────┐        │
│   │Worker 1│ │Worker 2│ │Worker 3│ │Worker 4│ │Worker 5│        │
│   │ Bandit │ │ Bandit │ │ Bandit │ │ Bandit │ │ Bandit │        │
│   │Optimize│ │Optimize│ │Optimize│ │Optimize│ │Optimize│        │
│   └────┬───┘ └────┬───┘ └────┬───┘ └────┬───┘ └────┬───┘        │
│        └──────────┴──────────┼──────────┴──────────┘            │
│                              ▼                                  │
│                    ┌─────────────────┐                          │
│                    │   PostgreSQL    │                          │
│                    │  (pool_size=20) │                          │
│                    └─────────────────┘                          │
└─────────────────────────────────────────────────────────────────┘
```

## Key Commands

### Start Engine
```bash
ssh dora
cd ~/live/ralph-trades-v3/engine
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' nohup python3 -m src.coordinator --workers 5 > /tmp/ralph-coordinator.log 2>&1 &
```

### Stop Engine
```bash
ssh dora "pkill -f coordinator"
```

### View Logs
```bash
ssh dora "tail -f /tmp/ralph-coordinator.log"
```

### Database Access
```bash
ssh dora "PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph"
```

## CRITICAL: Workers Cache Data

**Workers cache instruments and parameter schemas at startup.** After ANY change to:
- `instruments` table (e.g., disabling an instrument)
- `strategy_types.parameter_schema` (e.g., changing ranges)

You MUST:
1. Kill coordinator: `pkill -f coordinator`
2. If schema change: `TRUNCATE optimizer_state`
3. Restart coordinator

See `docs/RUNBOOK.md` for full procedures.

## Database Quick Reference

| Query | Command |
|-------|---------|
| Total runs | `SELECT COUNT(*) FROM runs;` |
| Winners | `SELECT COUNT(*) FROM runs WHERE failure_reason IS NULL;` |
| Failure breakdown | `SELECT failure_reason, COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '10 min' GROUP BY 1 ORDER BY 2 DESC;` |
| Active instruments | `SELECT id, active FROM instruments ORDER BY active DESC;` |

See `docs/DATABASE_REFERENCE.md` for full schema and queries.

## Known Issues

1. **Currency futures disabled** - 6E, 6J, 6A, M6E have wrong tick dynamics for current params
2. **Workers don't hot-reload** - Must restart after DB changes
3. **numpy serialization** - Fixed in V3.4.3, but if you see it, pull latest code

See `docs/KNOWN_ISSUES.md` for full list and fixes.

## Key Files

| File | Purpose |
|------|---------|
| `engine/src/coordinator.py` | Parallel worker coordinator |
| `engine/src/main.py` | Main engine with RalphEngine class |
| `engine/src/core/apex.py` | Apex phase simulation |
| `engine/src/learning/bayesian.py` | Bayesian optimizer |
| `engine/src/config.py` | Configuration and env vars |
| `docs/RUNBOOK.md` | Operations playbook |
| `docs/DATABASE_REFERENCE.md` | Schema reference |
| `docs/KNOWN_ISSUES.md` | Bug tracker |

## Current Metrics (as of 2026-01-25)

| Metric | Value |
|--------|-------|
| Total Runs | 20,000+ |
| Total Winners | 1,700+ |
| Runs/hour | 3,500+ |
| Winners/hour | 1,180+ |
| CPU Utilization | 100% |
| Active Workers | 5 |
| Active Instruments | 13 |
| No-trades Rate | ~29% |

## How I'll Proceed

1. **First:** Run health check to verify system is running
2. **If issues:** Check `docs/KNOWN_ISSUES.md` before debugging
3. **For operations:** Use `docs/RUNBOOK.md` procedures
4. **For DB queries:** Use `docs/DATABASE_REFERENCE.md`
5. **After changes:** Commit, push, and update docs

## VPS Credentials

| Field | Value |
|-------|-------|
| Host | dora (69.30.247.103) |
| SSH | `ssh dora` |
| DB Host | localhost:5432 |
| DB Name | ralph |
| DB User | ralph |
| DB Password | ralph |

---

**Ready to assist. What would you like me to work on?**
