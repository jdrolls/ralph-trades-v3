# Infrastructure & Deployment Guide

**Current Architecture (V5.1.1 - March 2026)**

This document clarifies the distinction between the **Local Development Environment** and the **Production VPS boxes** — `ralph-live` (money path: live executor, API, dashboard, Postgres) and `ralph-discovery` (research: discovery engine + discovery timers).

## Environments

### 1. Local Development (`/Users/jdrolls/live/ralph-trades-v3`)
- **Purpose:** Coding, git management, script editing. Stays clean on `origin/main`; all work in worktrees off `origin/main` (at `~/ralph-worktrees/<branch>`).
- **Deploy to VPS:** git-only (issue #743) — **merge to `main` → `git pull --ff-only origin main` on each production box (`ralph-live` for money-path code, `ralph-discovery` for the engine) → restart services.** Syncthing is NOT in the ralph code path. (`~/live` is still Syncthing-mirrored to jarvis for backup, but that link never reaches the production boxes.)
- **Database:** NO local database running by default
- **Execution:** Do **not** run the engine here for production. Use VPS.

### 2. Production VPS boxes (`ralph-live` + `ralph-discovery`)

The old single `dora` VPS was split into two boxes (issue #808):

**`ralph-live` — the money path**
- **SSH:** `ssh ralph-live` — **user `ubuntu`**, Tailscale IP `100.92.182.40`
- **Path:** `/home/ubuntu/live/ralph-trades-v3` (i.e. `~/live/ralph-trades-v3`)
- **Purpose:** Live executor (`ralph-live.service`), API, Dashboard, `cloudflared`, IBKR gateway/backfill, money-path monitoring timers, and **the one Postgres DB**
- **Database:** Native PostgreSQL 16 (not Docker)
  - **Port:** 5432 (loopback only — reach it with `-h 127.0.0.1`)
  - **User:** `ralph`
  - **Password:** `ralph`

**`ralph-discovery` — research/discovery**
- **SSH:** `ssh ralph-discovery` — **user `root`**, Tailscale IP `100.127.125.6`
- **Path:** `/root/live/ralph-trades-v3` (i.e. `~/live/ralph-trades-v3`)
- **Purpose:** Discovery coordinator + 16 workers (`ralph-engine.service`, a root **user** unit) and the discovery timers (nightly-batch, winner-refresh, edge-validate, firm-score, ft-funnel, etc.). Reads/writes the ralph-live DB over the `ralph-db-tunnel`; pulls parquet bars from ralph-live via `ralph-parquet-sync`.
- **Runtime:**
  - **Python:** Virtual environment at `engine/.venv`
  - **Bun:** Installed at `~/.bun/bin/bun` (use full path in scripts)
  - **Node.js:** Also available for Next.js

## Common Operations

### Connecting to VPS
```bash
ssh ralph-live        # money path: executor, API, dashboard, DB
# ssh ralph-discovery # research: discovery engine + timers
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
POSTGRES_PASSWORD='ralph' python3 -m src.coordinator --workers 16
```

### Production Services (systemd)

**V3.10.1 Update:** Production uses systemd services, NOT nohup. This ensures auto-restart on crash and boot.

#### systemd Services

> **⚠️ V3.14.4 UPDATE:** All Ralph services now use **user-level** systemd only!
> The system-level `ralph-engine.service` at `/etc/systemd/system/` is **DISABLED**.
> Using it causes duplicate processes. See KNOWN_ISSUES.md for details.
>
> The discovery-engine unit is **box-managed** on `ralph-discovery`; the repository
> does not carry or install a copy of it. Repo-managed timer/service pairs under
> `scripts/systemd/` remain source-controlled and are installed by autodeploy when
> those files change.

| Service | Level | File | Port | Workers |
|---------|-------|------|------|---------|
| `ralph-engine.service` | **user** | `~/.config/systemd/user/ralph-engine.service` | N/A | 16 |
| `ralph-api.service` | user | `~/.config/systemd/user/ralph-api.service` | 4000 | - |
| `ralph-dashboard.service` | user | `~/.config/systemd/user/ralph-dashboard.service` | 3000 | - |
| ~~`ralph-data-refresh.timer`~~ | user | **RETIRED (issue #371)** — disabled/removed; Tradovate had no MD entitlement | N/A | - |
| `ralph-winner-reeval.timer` | user | `~/.config/systemd/user/ralph-winner-reeval.timer` | N/A | - |

**All services use `systemctl --user` (no sudo required).**

#### Managing Services

```bash
# Engine
systemctl --user status ralph-engine
systemctl --user restart ralph-engine
systemctl --user stop ralph-engine
journalctl --user -u ralph-engine -f  # View logs

# API
systemctl --user status ralph-api
systemctl --user restart ralph-api
journalctl --user -u ralph-api -f

# Dashboard
systemctl --user status ralph-dashboard
systemctl --user restart ralph-dashboard
journalctl --user -u ralph-dashboard -f
```

#### V4.0 Timers
```bash
# ralph-data-refresh.timer is RETIRED (issue #371) — disabled/removed on ralph-discovery.

# Winner re-evaluation (runs daily at 23:30 UTC)
systemctl --user status ralph-winner-reeval.timer
```

#### Changing Worker Count

The engine worker count is configured in the user-level systemd service:

```bash
# Edit the service file
nano ~/.config/systemd/user/ralph-engine.service
# Change: --workers 16 to desired count

# Reload and restart
systemctl --user daemon-reload
systemctl --user restart ralph-engine
```

**Current Configuration (V4.0):**
- **Workers:** 16 (optimal for 32GB RAM VPS)
- **Memory per worker:** ~1.5-2GB (including Numba JIT cache + data preload)
- **Total engine memory:** ~28GB peak (16 workers + data cache)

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
POSTGRES_PASSWORD='ralph' nohup python3 -m src.coordinator --workers 16 > engine.log 2>&1 &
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
Internet → Cloudflare Access (JWT mint) → cloudflared (VPS) → localhost:3000 (Dashboard)
                                                            ↓
                                            Next.js rewrites → localhost:4000 (API)
```

1. **Cloudflare Access** intercepts at the edge — login → email/PIN → mints `Cf-Access-Jwt-Assertion` header
2. **Cloudflare Tunnel** routes `ralph.rhds.dev` to VPS port 3000 (Dashboard only)
3. **Next.js middleware** at origin verifies the JWT (defense in depth — see below)
4. **Next.js rewrites** proxy `/api/*` requests to localhost:4000 (Hono API)
5. **API runs internally** on port 4000, never exposed to internet directly
6. **Loopback binding (defense in depth)** — `bun` binds API to `127.0.0.1:4000` (`api/src/index.ts` `Bun.serve` `hostname`); Next.js binds dashboard to `127.0.0.1:3000` (systemd `ExecStart -H 127.0.0.1`). Even if UFW is disabled or a routing misconfiguration occurs, the kernel refuses connections from non-loopback interfaces. cloudflared targets `localhost:3000` so the tunnel is unaffected.

## Dashboard Authentication (Cloudflare Access JWT)

`dashboard/src/middleware.ts` enforces auth in two modes, switched by `CF_ACCESS_ENABLED`:

1. **`CF_ACCESS_ENABLED=true` — JWT verification (production).**
   - Reads `Cf-Access-Jwt-Assertion` header (CF Access mints it after login).
   - Verifies signature against JWKS at `https://${CF_ACCESS_TEAM}.cloudflareaccess.com/cdn-cgi/access/certs` (cached by `jose.createRemoteJWKSet`).
   - Validates `iss`, `aud`, `exp`, and email allowlist.
   - No Basic-auth fallback when CF Access is enforcing.

2. **`CF_ACCESS_ENABLED=false` — transitional Basic auth.**
   - Validates `Authorization: Basic` against `RALPH_SITE_PASSWORD`.
   - **Defense in depth:** middleware refuses to authenticate if the password is empty or equals the legacy default `'ralphrocks'`.

### Required environment variables

On ralph-live's `~/.config/systemd/user/ralph-dashboard.service`:

```ini
Environment=CF_ACCESS_ENABLED=true
Environment=CF_ACCESS_TEAM=jdrolls
Environment=CF_ACCESS_AUD=<application-audience-tag-from-cloudflare-zero-trust>
Environment=CF_ACCESS_ALLOWED_EMAILS=jumpin.dinner.rolls@gmail.com
```

The same vars must be exported in the shell that runs `bun run build` (the prebuild guard at `dashboard/scripts/check-env.js` validates them before `next build` starts).

### Build-time guard

`dashboard/scripts/check-env.js` runs as the `prebuild` npm script and refuses to build when:
- `CF_ACCESS_ENABLED=true` but `CF_ACCESS_TEAM` or `CF_ACCESS_AUD` is unset
- `RALPH_SITE_PASSWORD` equals `'ralphrocks'` (any environment)
- `NODE_ENV=production` and `RALPH_SITE_PASSWORD` is unset or < 16 chars (Basic-auth mode only)
- `NODE_ENV=production` and `RALPH_API_INTERNAL_SECRET` is unset or < 32 chars (always — API auth boundary, see below)

### Verification probes

```bash
# Edge: should redirect to CF Access login
curl -sI https://ralph.rhds.dev/   # → HTTP/2 302, location=jdrolls.cloudflareaccess.com/cdn-cgi/access/login/...

# Origin direct (bypasses CF): should reject with 401 when no JWT
ssh ralph-live 'curl -sI http://127.0.0.1:3000/'   # → HTTP/1.1 401 Unauthorized

# Origin with bogus JWT: should also reject with 401
ssh ralph-live "curl -sI -H 'Cf-Access-Jwt-Assertion: bogus' http://127.0.0.1:3000/"
```

### Reference

- CF Access app: Cloudflare Zero Trust → Applications → "Ralph Dashboard" (Self-hosted, scoped to `ralph.rhds.dev`)
- Issue + PR: closed P0 issue #19 via PR #45 (2026-04-27)

## API Authentication (internal bearer)

The Hono API at `api/src/index.ts` rejects mutating requests (`POST/PUT/PATCH/DELETE`) without `Authorization: Bearer $RALPH_API_INTERNAL_SECRET`. Read-only `GET`s and `/health` are unauthenticated except the two FindStrategy canonical reads: exact `GET /api/discovery/shortlist` and exact `GET /api/opportunities` require `Authorization: Bearer $RALPH_FINDSTRATEGY_READ_SECRET`. The shared internal bearer is deliberately rejected on those two routes; every other opportunities route remains internal-bearer-only.

### How requests are authenticated end-to-end

```
Browser ─[CF Access JWT]─▶ ralph.rhds.dev ─▶ Next.js (port 3000)
                                              │
                                              ├─ middleware.ts verifies JWT
                                              └─ for /api/* paths, replaces
                                                 Authorization with
                                                 "Bearer $RALPH_API_INTERNAL_SECRET"
                                                 ▼
                            next.config.js rewrite ─▶ http://localhost:4000 (Hono API)
                                                      │
                                                      └─ middleware checks bearer,
                                                         401 if missing/wrong on
                                                         POST/PUT/PATCH/DELETE
```

The browser never sees the secret. Direct hits to `localhost:4000` (e.g., from a leaked-port scenario) lack the bearer and 401 on mutation.

### Required environment variables

Add to **both** services on ralph-live:

`~/.config/systemd/user/ralph-api.service`:
```ini
Environment=RALPH_API_INTERNAL_SECRET=<32+ char hex>
Environment=RALPH_FINDSTRATEGY_READ_SECRET=<different 32+ char hex; same value in dashboard unit>
Environment=RALPH_OPERATOR_SIGNING_SECRET=<different 32+ char random value>
Environment=NODE_ENV=production
```

`~/.config/systemd/user/ralph-dashboard.service`:
```ini
Environment=RALPH_API_INTERNAL_SECRET=<same value as ralph-api>
Environment=RALPH_FINDSTRATEGY_READ_SECRET=<same value as ralph-api>
Environment=RALPH_OPERATOR_SIGNING_SECRET=<same operator-signing value as ralph-api>
```

The same `RALPH_API_INTERNAL_SECRET` and `RALPH_FINDSTRATEGY_READ_SECRET` must also be exported in the shell that runs `bun run build` for the dashboard. The dashboard holds both server-side credentials because it already proxies API calls with the stronger internal bearer; it injects the scoped bearer only for the two exact FindStrategy GET paths. Neither secret is exposed to the browser or copied into engine `.env`.

### Build-time guard

`dashboard/scripts/check-env.js` refuses to build a production bundle unless the internal and FindStrategy read secrets are distinct values of at least 32 characters.

### Runtime guard (API)

`api/src/index.ts` `process.exit(1)` at startup in production if either required secret is unset, weak, or equal. Systemd will keep restarting until you fix it — that's intentional, the alternative is silent unauthenticated production.

### Verification probes

```bash
# Mutating with no auth — should 401
ssh ralph-live "curl -s -X POST http://127.0.0.1:4000/api/engine/mode -H 'content-type: application/json' -d '{}'"
# → {"error":"unauthorized"}

# Mutating with bogus bearer — should 401
ssh ralph-live "curl -s -X POST http://127.0.0.1:4000/api/engine/mode -H 'authorization: Bearer wrong' -H 'content-type: application/json' -d '{}'"
# → {"error":"unauthorized"}

# Read-only — should still 200 (unauthenticated GETs are intentional)
ssh ralph-live "curl -s http://127.0.0.1:4000/api/health"
# → {"status":"ok",...}
```

### Rotating the shared internal secret

1. Generate: `openssl rand -hex 32`
2. Update both systemd unit env directives
3. Reload + restart both services in this order (API first so the dashboard never sees a window where it knows the new secret but the API still wants the old):
   ```bash
   ssh ralph-live 'systemctl --user daemon-reload && \
             systemctl --user restart ralph-api && \
             systemctl --user restart ralph-dashboard'
   ```
4. Re-run the verification probes above.

### Rotating the FindStrategy read secret

This credential authorizes only exact `GET /api/discovery/shortlist` and exact `GET /api/opportunities`; it is distinct from the dashboard's stronger shared internal bearer. The dashboard retains a server-side copy solely to inject this scoped value for those two exact paths.

```bash
# The value is supplied through stdin and is never placed in the SSH command.
openssl rand -hex 32 | bash scripts/install-findstrategy-read-secret.sh
# Check a protected candidate without changing either unit or restarting services.
bash scripts/install-findstrategy-read-secret.sh --check < /path/to/protected-secret-file
```

The installer atomically updates `ralph-api.service` and `ralph-dashboard.service`, runs `systemctl --user daemon-reload`, restarts the API, then calls the canonical dashboard deploy script so the new server-side middleware credential is compiled into the dashboard artifact. It never changes `engine/.env`.

### Issue + PR

Closes P0 issue #21 (2026-04-27 audit).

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
# Check tunnel status (cloudflared runs on ralph-live)
ssh ralph-live "systemctl status cloudflared"

# Restart tunnel
ssh ralph-live "sudo systemctl restart cloudflared"

# View tunnel logs
ssh ralph-live "journalctl -u cloudflared -f"
```

### Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| Dashboard shows "Engine Stopped" | API not running or Next.js not rebuilt | Rebuild dashboard, restart API |
| 404 on `/api/*` routes | Next.js running in dev mode or old build | Run `bun run build` then `bun run start` |
| Site unreachable | Cloudflared service down | `sudo systemctl restart cloudflared` |

---

## CrossTrade Integration (V4.1)

CrossTrade replaces Tradovate for order execution. Cloud-routed webhooks — works from any network.

- **Webhook URL**: Configured in `.env` as `CROSSTRADE_WEBHOOK_URL`
- **Auth**: Static Bearer token (`CROSSTRADE_SECRET_KEY`) — no expiry
- **Signal format**: Semicolon-delimited key=value pairs (NOT JSON)
- **NinjaTrader**: Data subscriptions require open charts per instrument per sim account
- **Sim accounts**: SimRalph-1 through SimRalph-5 (SimRalph-1 copy-trades to Apex PA)
- **REST API quirk**: `/positions?account=X` filter is broken — executor filters client-side

### Live Executor Service

The live executor (`ralph-live.service`) is a **system-level** service requiring `sudo`:

```bash
# Manage (requires sudo)
sudo systemctl restart ralph-live
sudo systemctl stop ralph-live

# Check status (no tty needed)
ps aux | grep src.live
tail ~/live/ralph-trades-v3/engine/live-executor.log
```

Key files: `engine/src/crosstrade/` (auth, client, trading), `engine/src/live/executor.py`

---

## "Gotchas" to Avoid

1. **Do NOT use Docker commands on VPS**
   - No Docker is configured for the app stack
   - Use native PostgreSQL and process management

2. **Do NOT run Python scripts locally if they need DB access**
   - Scripts expect `localhost:5432` (ralph-live: local Postgres; ralph-discovery: `ralph-db-tunnel`)
   - Run them on the box: `ssh ralph-live "cd ... && python3 ..."` (money-path DB) or `ssh ralph-discovery` for engine scripts

3. **Always rebuild dashboard after code changes**
   - Production builds cache aggressively
   - Delete `.next` and rebuild

4. **Use full bun path in SSH commands**
   - `~/.bun/bin/bun` not just `bun`
