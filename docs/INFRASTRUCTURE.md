# Infrastructure & Deployment Guide

**Current Architecture (V3.11.0 - February 2026)**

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

**Engine (Single Worker - Legacy, discovery only):**
```bash
cd engine
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' python3 -m src.main
```

**Engine (Coordinator - Recommended, auto-refinement):**
```bash
cd engine
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' python3 -m src.coordinator --workers 4
```

### Production Services (systemd)

**V3.10.1 Update:** Production uses systemd services, NOT nohup. This ensures auto-restart on crash and boot.

#### systemd Services

| Service | Level | File | Port |
|---------|-------|------|------|
| `ralph-engine.service` | **system** | `/etc/systemd/system/ralph-engine.service` | N/A |
| `ralph-api.service` | user | `~/.config/systemd/user/ralph-api.service` | 4000 |
| `ralph-dashboard.service` | user | `~/.config/systemd/user/ralph-dashboard.service` | 3000 |

**Note:** The engine uses a **system-level** service (requires sudo), while API/Dashboard use user-level services.

#### Managing Services

```bash
# Engine (system-level - requires sudo)
sudo systemctl status ralph-engine
sudo systemctl restart ralph-engine
sudo systemctl stop ralph-engine
journalctl -u ralph-engine -f  # View logs

# API/Dashboard (user-level)
systemctl --user status ralph-api
systemctl --user restart ralph-api
systemctl --user stop ralph-api
journalctl --user -u ralph-api -f  # View logs
```

#### Changing Worker Count

The engine worker count is configured in TWO places (both must match):

1. **systemd service file** (`/etc/systemd/system/ralph-engine.service`):
   ```bash
   sudo sed -i 's/--workers [0-9]/--workers 5/g' /etc/systemd/system/ralph-engine.service
   sudo systemctl daemon-reload
   sudo systemctl restart ralph-engine
   ```

2. **mode.json** (`engine/state/mode.json`):
   ```bash
   cat > ~/live/ralph-trades-v3/engine/state/mode.json << 'EOF'
   {
     "mode": "discovery",
     "discovery_workers": 5,
     "refinement_workers": 0,
     "auto_robustness": true
   }
   EOF
   ```

The coordinator reads mode.json every 10 seconds and adjusts workers dynamically.

#### Current Configuration (V3.10.1)

- **Workers:** 5 (optimal for 11GB RAM - leaves ~6GB free for API/system)
- **Memory per worker:** ~1.2GB
- **Total engine memory:** ~6GB

### Legacy Background Processes (NOT recommended)

For debugging only - use systemd in production:
```bash
# Dashboard
nohup ~/.bun/bin/bun run start > dashboard.log 2>&1 &

# API
nohup ~/.bun/bin/bun run src/index.ts > api.log 2>&1 &

# Engine (Single Worker - Legacy, discovery only)
POSTGRES_PASSWORD='ralph' nohup python3 -m src.main > engine.log 2>&1 &

# Engine (Coordinator - Recommended, auto-refinement)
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

**V3.6.1 Update:** Dashboard now uses relative URLs with Next.js rewrites. The `NEXT_PUBLIC_API_URL` environment variable is no longer needed for production.

For local development without rewrites:
```bash
# Set in dashboard/.env.local (local dev only)
NEXT_PUBLIC_API_URL=http://localhost:4000
```

In production, API calls go through Next.js rewrites (`/api/*` → `localhost:4000/api/*`).

## Cloudflare Tunnel (External Access)

The dashboard is exposed to the internet via Cloudflare Tunnel, not direct port exposure.

**Public URL:** `https://ralph.rhds.dev`

### How It Works

```
Internet → Cloudflare → cloudflared (VPS) → localhost:3000 (Dashboard)
                                          ↓
                          Next.js rewrites → localhost:4000 (API)
```

1. **Cloudflare Tunnel** routes `ralph.rhds.dev` to VPS port 3000 (Dashboard only)
2. **Next.js rewrites** proxy `/api/*` requests to localhost:4000 (Hono API)
3. **API runs internally** on port 4000, never exposed to internet directly

### Configuration Files

**Cloudflare Tunnel Config** (`~/.cloudflared/config.yml` on VPS):
```yaml
tunnel: 9a77d8e7-7451-4fe7-b5b3-ac9cea95d93e
credentials-file: /home/administrator/.cloudflared/9a77d8e7-7451-4fe7-b5b3-ac9cea95d93e.json
ingress:
  - hostname: ralph.rhds.dev
    service: http://localhost:3000
  - service: http_status:404
```

**Next.js Rewrites** (`dashboard/next.config.js`):
```javascript
async rewrites() {
  return [
    {
      source: '/api/:path*',
      destination: 'http://localhost:4000/api/:path*',
    },
  ]
}
```

### Managing the Tunnel

```bash
# Check tunnel status
ssh dora "systemctl status cloudflared"

# Restart tunnel
ssh dora "sudo systemctl restart cloudflared"

# View tunnel logs
ssh dora "journalctl -u cloudflared -f"
```

### Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| Dashboard shows "Engine Stopped" | API not running or Next.js not rebuilt | Rebuild dashboard, restart API |
| 404 on `/api/*` routes | Next.js running in dev mode or old build | Run `bun run build` then `bun run start` |
| Site unreachable | Cloudflared service down | `sudo systemctl restart cloudflared` |

---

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
