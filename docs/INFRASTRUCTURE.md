# Infrastructure & Deployment Guide

**Current Architecture (V3.4.3 - January 2026)**

This document clarifies the distinction between the **Local Development Environment** and the **Production VPS (`dora`)**.

## Environments

### 1. Local Development (`/Users/jdrolls/live/ralph-trades-v3`)
- **Purpose:** Coding, git management, script editing
- **Sync:** Files synced to VPS via Syncthing
- **Database:** NO local database running by default
- **Execution:** Do **not** run the engine here for production. Use VPS.

### 2. Production VPS (`dora`)
- **IP:** 69.30.247.103
- **Path:** `/home/administrator/live/ralph-trades-v3`
- **Purpose:** Running the Engine, API, Dashboard, and Database
- **Database:** Native PostgreSQL 16 (not Docker)
  - **Port:** 5432 (localhost access only)
  - **User:** `ralph`
  - **Password:** `ralph`
- **Runtime:**
  - **Python:** Virtual environment at `engine/.venv`
  - **Bun:** Installed at `~/.bun/bin/bun` (use full path in scripts)
  - **Node.js:** Also available for Next.js

## Common Operations

### Connecting to VPS
```bash
ssh dora
cd live/ralph-trades-v3
```

### Running Services

**Dashboard (Production Build):**
```bash
cd dashboard
~/.bun/bin/bun run build      # Build production bundle
~/.bun/bin/bun run start      # Start production server (port 3000)
```

**API:**
```bash
cd api
~/.bun/bin/bun run src/index.ts   # Start API (port 4000)
```

**Engine (Single Worker - Legacy):**
```bash
cd engine
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' python3 -m src.main
```

**Engine (Parallel Workers - V3.4.3 Recommended):**
```bash
cd engine
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' python3 -m src.coordinator --workers 5
```

### Background Processes (Production)

Use `nohup` for persistent services:
```bash
# Dashboard
nohup ~/.bun/bin/bun run start > dashboard.log 2>&1 &

# API
nohup ~/.bun/bin/bun run src/index.ts > api.log 2>&1 &

# Engine (Single Worker - Legacy)
POSTGRES_PASSWORD='ralph' nohup python3 -m src.main > engine.log 2>&1 &

# Engine (Parallel Workers - V3.4.3 Recommended)
POSTGRES_PASSWORD='ralph' nohup python3 -m src.coordinator --workers 5 > engine.log 2>&1 &
```

### Database Management
```bash
# Connect
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph

# Run SQL Script
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph < scripts/some_script.sql
```

## Important Notes

### Bun Path
Non-login SSH shells don't have `~/.bun/bin` in PATH. Always use full path:
```bash
# WRONG (fails in scripts/SSH)
bun run build

# CORRECT
~/.bun/bin/bun run build
```

### Dashboard Production Build
Always build before running in production:
```bash
rm -rf .next                    # Clear old build
~/.bun/bin/bun run build        # Create production build
~/.bun/bin/bun run start        # Run production server
```

Running `bun run dev` in production causes 400 errors on JS chunks.

### Environment Variables
Dashboard requires `NEXT_PUBLIC_API_URL` at BUILD time:
```bash
# Set in dashboard/.env.local
NEXT_PUBLIC_API_URL=http://69.30.247.103:4000
```

## "Gotchas" to Avoid

1. **Do NOT use Docker commands on VPS**
   - No Docker is configured for the app stack
   - Use native PostgreSQL and process management

2. **Do NOT run Python scripts locally if they need DB access**
   - Scripts expect `localhost:5432`
   - Run them on VPS: `ssh dora "cd ... && python3 ..."`

3. **Always rebuild dashboard after code changes**
   - Production builds cache aggressively
   - Delete `.next` and rebuild

4. **Use full bun path in SSH commands**
   - `~/.bun/bin/bun` not just `bun`
