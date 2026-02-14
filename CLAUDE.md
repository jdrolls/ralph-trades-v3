# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Quick Start

**Read [AGENTS.md](AGENTS.md) first** - It's the authoritative 600-line entry point with complete context on V3.15 features, architecture, and common tasks.

## Build & Run Commands

### Engine (Python 3.11+)
```bash
cd engine
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Run locally (single worker, debug)
python -m src.main

# Run production (16 parallel workers)
python -m src.coordinator --workers 16

# Run tests
pytest tests/
```

### API (Bun + Hono)
```bash
cd api
bun install
bun run dev      # Development (port 4000, watch mode)
bun run start    # Production
```

### Dashboard (Next.js 14)
```bash
cd dashboard
bun install
bun run dev      # Development (port 3000)
bun run build    # Production build
bun run lint     # ESLint
```

### Docker (local dev)
```bash
docker-compose up -d postgres    # Database only
docker-compose up                # All services
```

## Architecture

```
Engine (Python) ──writes──> PostgreSQL <──reads── API (Bun/Hono) <──fetches── Dashboard (Next.js)
     │                          │
     └── state/status.json      └── winners, runs, bandit_weights, optimizer_state
```

**Three-tier system:**
1. **Engine** - ML-powered discovery loop with 16 parallel workers. Thompson Sampling selects strategy+instrument, Bayesian Optimization suggests parameters, Apex Simulator validates against funded trading rules.
2. **API** - All routes in `api/src/index.ts`. Reads from PostgreSQL, returns JSON.
3. **Dashboard** - Polls API every 30-60s. Route components in `dashboard/src/app/`.

## Key Directories

| Path | Purpose |
|------|---------|
| `engine/src/main.py` | Discovery loop (101KB - read carefully) |
| `engine/src/coordinator.py` | Parallel worker management |
| `engine/src/strategies/` | 15 strategy implementations |
| `engine/src/learning/` | Thompson Sampling, Bayesian, Regime Detection |
| `engine/src/core/apex.py` | Apex phase simulator |
| `api/src/index.ts` | All 20+ REST endpoints (69KB) |
| `docs/` | Full documentation (start with INDEX.md) |

## VPS Operations

```bash
# SSH access
ssh dora

# Engine control (user-level systemd - NO sudo)
systemctl --user start ralph-engine
systemctl --user stop ralph-engine
systemctl --user restart ralph-engine
journalctl --user -u ralph-engine -f

# Health check (should show 17: 1 coordinator + 16 workers)
ps aux | grep coordinator | grep -v grep | wc -l

# Database
PGPASSWORD=ralph psql -h localhost -U ralph -d ralph
```

## Critical Gotchas

1. **DB Schema Sync** - Strategy `parameter_schema` in database must match Python code. After any schema change:
   ```bash
   TRUNCATE optimizer_state;
   systemctl --user restart ralph-engine
   ```

2. **System vs User Systemd** - A system-level `ralph-engine.service` exists but is DISABLED. Always use `systemctl --user` (no sudo). If you see 30+ processes instead of 17, check: `sudo systemctl status ralph-engine`

3. **Config Caching** - Workers cache settings at startup. Changes to `config.py` or environment variables require a FULL restart.

4. **Atomic Restart** - Kill zombies and start fresh:
   ```bash
   systemctl --user stop ralph-engine && pkill -9 -f 'src.coordinator' 2>/dev/null; sleep 3 && systemctl --user start ralph-engine
   ```

## Deployment

```bash
# Sync local to VPS
rsync -avz --exclude 'node_modules' --exclude '.venv' --exclude '.next' --exclude '.git' \
  ~/live/ralph-trades-v3/ dora:~/live/ralph-trades-v3/

# Deploy all
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy.sh all"
```

## Documentation Index

| Document | Purpose |
|----------|---------|
| [AGENTS.md](AGENTS.md) | **Start here** - Full context for AI agents |
| [docs/INDEX.md](docs/INDEX.md) | Documentation navigation hub |
| [docs/EXTENDING.md](docs/EXTENDING.md) | Adding strategies (single-TF, multi-TF) |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | Operations playbook |
| [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md) | Bug tracker with fixes |
| [docs/DATABASE_REFERENCE.md](docs/DATABASE_REFERENCE.md) | Schema reference |
