# Infrastructure & Deployment Guide

**Current Architecture (As of Jan 2026)**

This document clarifies the distinction between the **Local Development Environment** and the **Production VPS (`dora`)**.

## 🌍 Environments

### 1. Local Development (`/Users/jdrolls/live/ralph-trades-v3`)
*   **Purpose:** Coding, git management, script editing.
*   **Sync:** Files are synced to VPS via Syncthing.
*   **Database:** NO local database running by default.
*   **Execution:** Do **not** run the engine or heavy scripts here. Dependencies are not guaranteed.

### 2. Production VPS (`dora`)
*   **Path:** `/home/administrator/live/ralph-trades-v3`
*   **Purpose:** Running the Engine, API, Dashboard, and Database.
*   **Database:** **Native PostgreSQL 16** (Service).
    *   *Correction:* Previous documentation mentioned Docker. The VPS runs Native Postgres.
    *   **Port:** 5432 (Localhost access only).
    *   **User/Pass:** `ralph` / `ralph`
*   **Runtime:**
    *   **Python:** Virtual environment at `engine/.venv`.
    *   **JS/TS:** Bun is NOT installed globally. Node.js is used for Next.js.

## 🛠 Common Operations

### Connecting to VPS
```bash
ssh dora
cd live/ralph-trades-v3
```

### Managing Services
The API and Dashboard are managed via **Systemd User Services**:

```bash
# Status
systemctl --user status ralph-api
systemctl --user status ralph-dashboard

# Start/Stop
systemctl --user start ralph-api ralph-dashboard
systemctl --user stop ralph-api ralph-dashboard

# Logs
journalctl --user -u ralph-api -f
```

### Running the Engine
The engine is currently run as a background process (detached), not a systemd service.

**Start Engine:**
```bash
cd engine
source .venv/bin/activate
nohup python3 -m src.main > engine.log 2>&1 &
```

**Stop Engine:**
```bash
pkill -f "src.main"
```

**Monitor Engine:**
```bash
tail -f engine/engine.log
```

### Database Management
Since Postgres is native, use `psql` directly:

```bash
# Connect
psql -U ralph -d ralph

# Run SQL Script
psql -U ralph -d ralph < scripts/some_script.sql
```

## ⚠️ "Gotchas" to Avoid

1.  **Do NOT use Docker commands on VPS.**
    *   `docker-compose` is not installed/configured for the app stack.
    *   Use `systemctl` for app services and `psql` for DB.

2.  **Do NOT run Python scripts locally if they need DB access.**
    *   Scripts like `reset_db.py` expect `localhost:5432`.
    *   Run them on the VPS: `ssh dora "cd ... && python3 ..."`

3.  **Bun vs Node:**
    *   The `api` and `dashboard` folders have `package.json`.
    *   On VPS, use `npm` or `node` if `bun` is missing.
