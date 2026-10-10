# IBKR Data Integration — Implementation Plan

**Status:** DEPLOYED — IBKR live data active, historical backfill script ready, weekly cron scheduled
**Created:** 2026-02-19
**Updated:** 2026-03-15 (V5.1: Added historical backfill for engine data)
**Branch:** main

---

## Background

Tradovate's demo API returns `"Symbol is inaccessible"` for all instruments on both the REST
`md/getchart` endpoint and the WebSocket MD endpoint. This is a fundamental demo limitation —
programmatic market data requires a CME ILS sub-vendor license (~$290-500/month).

**Solution:** Decouple data from execution.
- **Interactive Brokers** → market data only (~$10/month)
- **Tradovate demo** → order execution only (API works, already built)
- **NinjaTrader + Apex Trade Copier** → mirrors Tradovate demo trades to Apex funded accounts

---

## Final Architecture

```
IBKR Live Account ($10/mo CME data)
        │  ib_async (Python)
        ↓
IB Gateway (Docker, headless, localhost:4001)
        │
        ↓
Ralph Python Executor (VPS, ralph-live.service)
  └─ IBKRFeed: fetches 500 bars, streams updates
  └─ Strategy: generates signal
  └─ Tradovate API: places order on demo account
                          │
                          ↓
              NinjaTrader (running locally)
              └─ Connected to Tradovate demo account
              └─ Connected to Apex accounts
              └─ Apex Trade Copier: mirrors every fill
                          │
                          ↓
              Apex Trader Funding accounts (PA)
```

---

## V5.1: Historical Backfill for Engine Data

IBKR is now also used for **historical data backfill** for the discovery engine (not just live trading). This replaces the Tradovate demo API which can't serve historical bars for many instruments (ZS, ZL, ZW, ZC, ZM, MET, 6S).

### Scripts

| Script | Purpose |
|--------|---------|
| `scripts/ibkr_backfill.py` | Fetches 1-year of 1-min bars from IB Gateway, saves to parquet cache |
| `scripts/sunday-ibkr-backfill.sh` | Cron wrapper: waits for gateway, backfills, and re-enables instruments; discovery-host data-ready sync pauses/restores the active engine after receipt validation |

### Usage

```bash
# One-time backfill for specific instruments
cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate
python3 ../scripts/ibkr_backfill.py --instruments ZS.v.0,ZC.v.0,6S --days 365

# Full backfill of all instruments
python3 ../scripts/ibkr_backfill.py --wait-for-gateway

# Re-enable disabled instruments after backfill
python3 ../scripts/ibkr_backfill.py --reenable ZS,ZC,6S
```

**Canonical IDs matter:** pass Ralph instrument IDs where they have `.v.0` suffixes. `--instruments NQ,ZN` returns `No IBKR mapping`; `--instruments NQ.v.0,ZN.v.0` resolves the contracts and writes fresh `cache/NQ_stitched.parquet` / `cache/ZN_stitched.parquet`. Verify the actual cache end timestamp after every backfill:

```bash
cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate
python3 - <<'PY'
import pandas as pd
for sym in ['NQ', 'ZN']:
    df = pd.read_parquet(f'data/nt_exports/cache/{sym}_stitched.parquet')
    print(sym, df.index.min(), df.index.max(), len(df))
PY
```

### Weekly Cron

```
# Sunday 22:30 UTC (5:30 PM MT / 6:30 PM ET)
30 22 * * 0 /home/administrator/live/ralph-trades-v3/scripts/sunday-ibkr-backfill.sh
```

Waits for IB Gateway (up to 30 min), backfills all instruments, and re-enables ZS/ZL/ZW/ZC/ZM/MET/6S. The discovery-host data-ready sync pauses and restores the active engine after validating the receipt.

### Instrument Map

The backfill script has a complete mapping of all 38 Ralph instruments to IBKR symbols. Key differences from Tradovate symbols:

| Ralph | IBKR | Exchange | Note |
|-------|------|----------|------|
| 6E.v.0 | EUR | CME | IBKR uses currency code |
| 6J.v.0 | JPY | CME | IBKR uses currency code |
| 6A.v.0 | AUD | CME | IBKR uses currency code |
| 6B | GBP | CME | IBKR uses currency code |
| 6C.v.0 | CAD | CME | IBKR uses currency code |
| 6S | CHF | CME | IBKR uses currency code |
| MNG.v.0 | QG | NYMEX | Different symbol |

---

## Prerequisites (Jonathan — do before implementation)

### Step 1: Subscribe to CME Market Data in IBKR ✅ DONE

1. Log into IBKR Client Portal: https://clientportal.gw.ibkr.com
2. Go to **Settings → Account Settings → Market Data Subscriptions**
3. Subscribe to: **"US Securities Snapshot and Futures Value Bundle"**
   - Cost: ~$10/month non-professional
   - Covers: CME, CBOT, NYMEX, COMEX (all instruments Ralph trades)
4. Select **Non-Professional** when prompted
5. Activation takes a few minutes to a few hours

### Step 2: Add IBKR Credentials to VPS .env

SSH into VPS (`ssh ralph-live`) and add to `~/live/ralph-trades-v3/engine/.env`:

```bash
IBKR_USERNAME=your_ibkr_username
IBKR_PASSWORD=your_ibkr_password
```

> ⚠️ Never commit `.env` — VPS has its own credentials, excluded from rsync by default.

---

## Implementation (DORA builds this after prerequisites complete)

### Files to Create / Modify

| File | Action | What |
|------|--------|------|
| `engine/src/tradovate/ibkr_feed.py` | **Create** | IBKR market data client |
| `engine/src/live/executor.py` | **Edit** | Swap `MarketDataWebSocket` → `IBKRFeed` |
| `engine/pyproject.toml` | **Edit** | Add `ib_async` dependency |

### VPS Infrastructure

| Item | Action |
|------|--------|
| Docker | Install if not present |
| IB Gateway container `ib-gateway` (`heshiming/ibga`, pinned digest) | `scripts/ib-gateway/run-ib-gateway.sh` — see § IB Gateway (ibga) deployment on ralph-live |
| `ralph-ib-gateway-firewall.service` (system) | Install by hand; keeps API/VNC ports to lo + tailscale0 |
| `ralph-ib-gateway-guard.timer` (user) | Installed by autodeploy; build-floor / firewall / config pager |

*(Historical plan — `gnzsnz/ib-gateway` + `ralph-ibgw.service` — was never what ran in production; superseded by #2167.)*

---

## ibkr_feed.py — Design Spec

**Class:** `IBKRFeed(ib: IB)`

**Interface** (drop-in replacement for `md_websocket.py`):

```python
class IBKRFeed:
    def set_instruments(self, instrument_ids: list[str]) -> None
    async def connect(self) -> None          # runs indefinitely, reconnects on drop
    def get_bars(self, instrument_id: str, limit: int = 500) -> pd.DataFrame
    def is_ready(self, instrument_id: str) -> bool
    async def stop(self) -> None
```

**Instrument ID → IBKR contract mapping:**

| Ralph ID | IBKR Future | Exchange |
|----------|-------------|----------|
| `ES.v.0` | `Future('ES')` | CME |
| `NQ.v.0` | `Future('NQ')` | CME |
| `YM.v.0` | `Future('YM')` | CBOT |
| `RTY.v.0` | `Future('RTY')` | CME |
| `GC.v.0` | `Future('GC')` | NYMEX |
| `SI.v.0` | `Future('SI')` | NYMEX |
| `PL.v.0` | `Future('PL')` | NYMEX |
| `CL.v.0` | `Future('CL')` | NYMEX |
| `NG.v.0` | `Future('NG')` | NYMEX |
| `ZC.v.0` | `Future('ZC')` | CBOT |
| `ZS.v.0` | `Future('ZS')` | CBOT |
| `ZW.v.0` | `Future('ZW')` | CBOT |
| `6E.v.0` | `Future('EUR')` | CME |
| `6J.v.0` | `Future('JPY')` | CME |
| `ZN.v.0` | `Future('ZN')` | CBOT |
| `ZB.v.0` | `Future('ZB')` | CBOT |

**Bar fetching strategy:**
- `reqHistoricalData(..., keepUpToDate=True)` — fetches historical bars AND streams new bars
- 500 1-minute bars on startup per instrument
- `is_ready()` returns True once historical load completes
- Bar buffer: same pattern as `md_websocket.py` (max 2000 bars per instrument)
- DataFrame columns: `timestamp`, `open`, `high`, `low`, `close`, `volume`

**Reconnection:**
- Exponential backoff (2s → 60s max) on IB Gateway connection loss
- Re-qualifies contracts and re-subscribes after reconnect
- Logs: `ibkr_connecting`, `ibkr_connected`, `ibkr_bars_loaded`, `ibkr_reconnecting`

---

## IB Gateway (ibga) deployment on ralph-live

> Replaces the long-dead `gnzsnz/ib-gateway` + `ralph-ibgw.service` setup that
> used to be documented here (issue #2167). Nothing in this section is
> installed by autodeploy except `ralph-ib-gateway-guard.timer`.

**What runs:** container `ib-gateway`, image `heshiming/ibga` pinned by digest,
`--network host`, `--restart unless-stopped`. ibga drives the IB Gateway GUI
headlessly (Xvfb + jauto) and handles TOTP 2FA. Everything lives in
`scripts/ib-gateway/`:

| File | Role |
|------|------|
| `run-ib-gateway.sh` | The ONE way the container is (re)created; refuses unless `firewall.sh --check` passes. `--dry-run`, `--preflight`, `--reapply-options`, `--allow-market-hours` |
| `ib-gateway.env` | Non-secret env (repo-tracked, docker env-file format — not shell-sourceable) |
| `ibga-entrypoint.sh` | In-container entrypoint: loads the secrets file, then `exec /opt/ibga/manager.sh` |
| `upgrade-ib-gateway.sh` | Upgrade / `--rollback <dir>` / `--status` of the installed Gateway build |
| `firewall.sh` | Applies / `--check`s the `RALPH-IBG` iptables + ip6tables rules |
| `ib-gateway-guard.sh` | Hourly pager for build floor, firewall, and container config drift |

**Volumes:** `/home/ubuntu/ib-gateway/program` → `/home/ibg` (the installed
Gateway + cached installer), `/home/ubuntu/ib-gateway/settings` →
`/home/ibg_settings` (jts.ini, logs, ibga markers). Both owned by uid 2000
(`ibg` inside the container).

**Ports (host network):** ibga's socat listens on `IBG_PORT=14001` → gateway
API `9000`; x11vnc `5900`; noVNC `5800`. `ralph-ibkr-portbridge.service`
(system unit, socat `127.0.0.1:4001` → `127.0.0.1:14001`) is what the live
executor and NinjaTrader's ssh tunnel use.

**Read-only API.** `IB_READONLY=yes` — no Ralph client places IBKR orders
(executor clientId 10 = market data, backfill 50, NinjaTrader 60 with
`CanManageOrders=false`, certify script `readonly=True`). ibga accepts
`y`/`yes`/`true`; any other value, *including unset*, makes it UNCHECK
"Read-Only API" (before #2167 the API was read-write for exactly that reason).
ibga's option check (Read-Only API, socket port, logoff time, API log) only
runs while `settings/skip_option_check2` is absent and writes that marker after
its first pass — so a changed option needs `run-ib-gateway.sh --reapply-options`,
which deletes the marker before starting. Upgrade and rollback always do this.

### Secrets

`IB_USERNAME`, `IB_PASSWORD`, `TOTP_KEY`, `IBGA_VNC_PASSWORD` live ONLY in
`/etc/ralph/ib-gateway.secrets` — root:root `0400`, docker env-file format
(`KEY=value`, value literal, no quotes). It is bind-mounted read-only at
`/run/secrets/ib-gateway.env` and loaded by `ibga-entrypoint.sh` (via
`sudo cat`; `ibg` has passwordless sudo inside the image), so
`docker inspect ib-gateway` shows no secret value. The entrypoint and
`run-ib-gateway.sh` both fail closed on a missing file, loose mode, non-root
owner, malformed or duplicate line, or a missing/empty required key — naming
keys, never values. Create it once (values never echoed):

```bash
sudo install -d -m 0755 /etc/ralph
sudo sh -c 'umask 077; grep -E "^(IB_USERNAME|IB_PASSWORD|TOTP_KEY)=" /home/ubuntu/ib-gateway.env > /etc/ralph/ib-gateway.secrets'
# x11vnc only uses the first 8 characters of a VNC password
sudo sh -c 'umask 077; printf "IBGA_VNC_PASSWORD=%s\n" "$(openssl rand -base64 6)" >> /etc/ralph/ib-gateway.secrets'
sudo chown root:root /etc/ralph/ib-gateway.secrets && sudo chmod 0400 /etc/ralph/ib-gateway.secrets
scripts/ib-gateway/run-ib-gateway.sh --preflight
# once the new container is verified, retire the old plaintext env file:
shred -u /home/ubuntu/ib-gateway.env
```

### Firewall

Host networking binds 14001/9000/5900/5800 on `0.0.0.0`, and ufw is inactive
on ralph-live — before #2167 the API and an unauthenticated VNC session were
reachable from the internet. `firewall.sh` keeps exactly this, IPv4 + IPv6:

```
-N RALPH-IBG
-A RALPH-IBG -i lo -j RETURN
-A RALPH-IBG -i tailscale0 -j RETURN
-A RALPH-IBG -j DROP
-I INPUT 1 -p tcp -m multiport --dports 14001,9000,5900,5800,4001 -j RALPH-IBG
```

It is idempotent and repairs without an open window (builds `RALPH-IBG-NEW`,
repoints the jump, then renames). `--check` exits 1 if the chain differs, the
jump is missing/duplicated, or any rule other than tailscaled's `-j ts-input`
precedes it. iptables rules do not survive a reboot, so the system unit
`ralph-ib-gateway-firewall.service` (manifest `system:live`) applies them at
boot before `docker.service`, and is **fail-closed**: its `[Install]` carries
`RequiredBy=docker.service`, so if the rules cannot be applied docker does not
start (on ralph-live docker hosts only ib-gateway and the rustdesk relay). The
flip side of `Requires=`: `systemctl stop|restart ralph-ib-gateway-firewall`
also stops/restarts docker — re-apply rules with `sudo bash
scripts/ib-gateway/firewall.sh` instead. **Installed by hand, BEFORE the
container is recreated** (`run-ib-gateway.sh` refuses to run while
`firewall.sh --check` fails) — the autodeploy rail skips `system:*` rows:

```bash
sudo install -m 0644 scripts/systemd/ralph-ib-gateway-firewall.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now ralph-ib-gateway-firewall.service
sudo bash scripts/ib-gateway/firewall.sh --check
ls /etc/systemd/system/docker.service.requires/   # ralph-ib-gateway-firewall.service
```

VNC/noVNC remain reachable over Tailscale (`100.92.182.40:5900`), now with
`IBGA_VNC_PASSWORD`.

### (Re)create the container

```bash
cd ~/live/ralph-trades-v3
scripts/ib-gateway/firewall.sh --check                    # must pass first (see § Firewall)
scripts/ib-gateway/run-ib-gateway.sh --dry-run            # inspect the command (no secrets in it)
scripts/ib-gateway/run-ib-gateway.sh --reapply-options    # market closed; refuses while CME Globex is open
docker inspect ib-gateway --format '{{range .Config.Env}}{{println .}}{{end}}'   # no IB_PASSWORD/TOTP_KEY
scripts/ib-gateway/upgrade-ib-gateway.sh --status
```

The script copies `ibga-entrypoint.sh` to `/home/ubuntu/ib-gateway/ralph-entrypoint.sh`
(a `git pull` does not change the running gateway until the script is re-run).

### Upgrade / rollback (gotcha #129)

ibga installs IB Gateway into the program volume **only when
`program/Jts/ibgateway/ibgateway` is absent** and never re-installs on a version
change. IB desupports Build 10.48 on **2026-12-15**; the floor is **10.50**. We
pin IB's **stable** channel (`IBG_DOWNLOAD_URL` in `ib-gateway.env`; ibga's
default is `latest`).

```bash
scripts/ib-gateway/upgrade-ib-gateway.sh --status     # installed vs floor vs stable; exit 0/1/2
scripts/ib-gateway/upgrade-ib-gateway.sh              # market closed only (or --allow-market-hours)
```

The upgrade preflights, refuses if the stable channel is below the floor,
downloads the stable installer on the HOST with verified TLS (ibga's own
download uses `curl -k`) while the old gateway still serves, then stops the
container, backs up `program/` to `program.bak-<build>-<UTCts>` (`cp -a`,
ownership preserved), removes `Jts/` + `ibgateway.sh`, drops the new installer
in place, recreates with `--reapply-options`, and waits up to 15 min
(`--timeout`) for the installed build to be readable and an IB API handshake on
`127.0.0.1:14001` to succeed. It never auto-rolls back; on failure it prints:

```bash
scripts/ib-gateway/upgrade-ib-gateway.sh --rollback /home/ubuntu/ib-gateway/program.bak-<build>-<ts>
```

Rollback moves the current `program/` aside to `program.failed-<ts>`, copies the
backup back (keeping it), and recreates. The live executor reconnects on its
own after the gateway returns (exponential backoff, above); expect it to be
blind for the duration.

### Guard

`ralph-ib-gateway-guard.timer` (manifest `live`, smoke-audit SAFE; installed and
enabled by autodeploy) runs `ib-gateway-guard.sh` hourly and 5 min after boot.
It pages WARNING via `scripts/notify.sh`, once per condition per UTC day, when
the installed build is below 10.50, `firewall.sh --check` fails, or the
container runs an unpinned image / exposes a secret key in `docker inspect` /
lacks `IB_READONLY=yes`. Anything it cannot evaluate pages as UNKNOWN (exit 2).
`RALPH_TELEGRAM_MODE` gates delivery (gotcha #125); the guard takes it from the
unit environment, else from `engine/.env`. The once-a-day stamp is written only
for a page notify.sh confirms delivered (2xx via `--print-http-code`), so a
muted or credential-less run retries hourly and pages as soon as delivery is
enabled. The guard's exit code reflects the condition either way. A hook in
`live-trading-check.sh` was not used: that script is not scheduled on ralph-live.

---

## Resumption Checklist

When CME data subscription is confirmed:

- [x] Jonathan confirms: "CME data is active in IBKR" (2026-03-04)
- [x] Jonathan adds `IBKR_USERNAME` and `IBKR_PASSWORD` to VPS `.env` (2026-03-04)
- [x] DORA: Check if Docker is installed on VPS (installed 2026-03-04)
- [x] DORA: Create `ibkr_feed.py` (uses ContFuture, COMEX for metals)
- [x] DORA: Edit `executor.py` to use `IBKRFeed`
- [x] DORA: Add `ib_async` to `pyproject.toml`
- [x] DORA: Set up IB Gateway Docker on VPS (--network host, primaryoverride)
- [x] DORA: Create `ralph-ibgw.service` systemd unit (running as Docker container `ib-gateway`) — superseded: the container is now `heshiming/ibga`, created by `scripts/ib-gateway/run-ib-gateway.sh` (#2167)
- [x] DORA: Rsync + deploy code (2026-03-04)
- [x] DORA: Verify market data — ES, NQ, GC, CL, YM all returning 500 bars
- [x] Enable live strategies in DB and start `ralph-live` service (4 strategies enabled)
- [x] Test: Confirm a signal fires and CrossTrade receives an order (verified 2026-03-31)
- [ ] Jonathan: Verify NinjaTrader Apex Copier picks up and mirrors the trade

---

## Cost Summary

| Item | Monthly Cost |
|------|-------------|
| IBKR CME data bundle | ~$10 |
| Apex Trade Copier (NinjaTrader, already paid) | $0 |
| **Total new cost** | **~$10/month** |

---

## Related Docs

- [APEX_INTEGRATION.md](archive/legacy/APEX_INTEGRATION.md) — Legacy Apex account setup
- [RUNBOOK.md](RUNBOOK.md) — VPS operations
- [KNOWN_ISSUES.md](KNOWN_ISSUES.md) — Tradovate demo data limitation documented
