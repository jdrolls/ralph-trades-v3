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
| IB Gateway Docker image (`gnzsnz/ib-gateway`) | Pull + configure |
| `~/.config/systemd/user/ralph-ibgw.service` | Create systemd user service |
| `ralph-live.service` | Update `After=` to depend on `ralph-ibgw` |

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

## IB Gateway Docker Setup

```bash
# On VPS
docker pull ghcr.io/gnzsnz/ib-gateway:latest

# Run (credentials from env)
docker run -d \
  --name ib-gateway \
  --restart unless-stopped \
  -e IBKR_ACCOUNT_TYPE=live \
  -e TWS_USERID=$IBKR_USERNAME \
  -e TWS_PASSWORD=$IBKR_PASSWORD \
  -p 4001:4001 \
  ghcr.io/gnzsnz/ib-gateway:latest
```

**Systemd service** (`~/.config/systemd/user/ralph-ibgw.service`):

```ini
[Unit]
Description=IB Gateway (Docker)
After=docker.service
Requires=docker.service

[Service]
Type=simple
ExecStartPre=-/usr/bin/docker stop ib-gateway
ExecStartPre=-/usr/bin/docker rm ib-gateway
ExecStart=/usr/bin/docker run --rm --name ib-gateway \
  -e TWS_USERID=%E(IBKR_USERNAME) \
  -e TWS_PASSWORD=%E(IBKR_PASSWORD) \
  -p 4001:4001 \
  ghcr.io/gnzsnz/ib-gateway:latest
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
```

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
- [x] DORA: Create `ralph-ibgw.service` systemd unit (running as Docker container `ib-gateway`)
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
