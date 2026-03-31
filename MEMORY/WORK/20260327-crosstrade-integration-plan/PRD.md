---
task: CrossTrade API integration plan replacing Tradovate executor
slug: 20260327-crosstrade-integration-plan
effort: extended
phase: complete
progress: 12/18
mode: algorithm
started: 2026-03-27T20:00:00
updated: 2026-03-27T20:00:00
---

## Context

Jonathan needs to test multiple live strategies simultaneously via copy trading to APEX funded accounts. Tradovate limits him to 1 demo account. CrossTrade ($49/mo) provides a REST API for NinjaTrader 8 with unlimited sim accounts, eliminating the Tradovate middleman.

**Current flow**: Engine → Tradovate API → Tradovate demo → NinjaTrader → APEX
**Target flow**: Engine → CrossTrade API → NinjaTrader sim accounts → NinjaTrader → APEX

IBKR data feed stays unchanged. Only the execution layer (order placement, fill detection, position tracking) swaps from Tradovate to CrossTrade.

**Deadline**: Implement over weekend before markets open Sunday 6PM ET.

### Risks
- CrossTrade is a third-party NinjaTrader add-on — dependency on their uptime/maintenance
- NinjaTrader Desktop must be running continuously (already is for APEX copy trading)
- Sim accounts are local to the NT8 instance (not cloud-hosted like Tradovate demo)
- CrossTrade API communicates with local NT8 — if NT8 on Jonathan's machine, executor on VPS needs network path
- Bracket order format differs from Tradovate — TP/SL sign conventions and units may differ
- Fill detection mechanism may differ (CrossTrade uses WebSocket events vs Tradovate polling)
- Contract symbols in NinjaTrader differ from Tradovate (e.g., "ES 03-26" vs "ESH6")

### Critical Architecture Decision: Where Does NinjaTrader Run?
Currently NinjaTrader runs on Jonathan's local machine. The executor runs on the VPS. CrossTrade API is localhost-only (communicates with local NT8 instance). This means either:
- **Option A**: Run executor on Jonathan's machine (not VPS) — simplest but ties execution to local uptime
- **Option B**: Run NinjaTrader + CrossTrade on VPS (Windows VM or VPS) — complex
- **Option C**: Expose CrossTrade API from local machine to VPS via tunnel (ngrok, Tailscale, etc.) — moderate complexity
- **Option D**: Run NinjaTrader on a Windows VPS (QuantVPS or similar) with CrossTrade — cleanest for 24/5 operation

This is a critical decision Jonathan needs to make before implementation.

## Criteria

- [x] ISC-1: Jonathan has CrossTrade Pro subscription active ($49/mo) — trial active, 7 days
- [x] ISC-2: Jonathan has CrossTrade API key/token available for engine config — secret key + webhook URL from screenshots
- [x] ISC-3: NinjaTrader has CrossTrade add-on installed and connected — v1.12.3 connected per screenshot
- [x] ISC-4: Architecture decision made — Windows VPS with Tailscale, cloud-routed webhook (no tunnel needed)
- [x] ISC-5: Multiple NinjaTrader sim accounts created — SimRalph-1 through SimRalph-5
- [x] ISC-6: New `engine/src/crosstrade/auth.py` handles CrossTrade Bearer token auth
- [x] ISC-7: New `engine/src/crosstrade/client.py` wraps CrossTrade REST endpoints with retry/rate-limiting
- [x] ISC-8: New `engine/src/crosstrade/trading.py` implements bracket order placement via webhook
- [x] ISC-9: TP/SL in ticks natively — no conversion needed (eliminates V4.0.6 conversion bug class)
- [x] ISC-10: Fill detection via CrossTrade REST position polling + IBKR bar price fallback
- [x] ISC-11: Contract symbol mapping — strips .v.0 suffix, NinjaTrader resolves front-month
- [x] ISC-12: `executor.py` updated with broker selection (crosstrade/tradovate) and dual execution paths
- [x] ISC-13: `config.py` updated with crosstrade_secret_key, crosstrade_webhook_url, ralph_live_broker
- [x] ISC-14: Multi-account routing — broker_account_name field on LiveStrategy, passed to webhook
- [ ] ISC-15: DB migration — broker_account_name column added to sim_accounts, 5 sim accounts inserted
- [ ] ISC-16: DB migration script written, needs to run on VPS
- [ ] ISC-17: Single strategy test trade verified on NinjaTrader sim via CrossTrade API
- [x] ISC-18: Existing IBKR data feed unchanged and working — no changes to ibkr_feed.py

## Decisions

### Architecture Decision Needed (ISC-4)
See Plan Phase 0 below — Jonathan must decide where NinjaTrader+CrossTrade runs.

### Plan

#### Phase 0: Prerequisites (Jonathan — Manual Steps)

**BEFORE ANY CODE WORK, Jonathan must verify and complete these:**

##### 0A. Verify Copy Trading Works with NinjaTrader Sim Accounts
This is the single biggest risk. Open NinjaTrader, create a sim account, place a manual trade on it, and confirm your copy trader (whatever you use — NinjaTrader ATM copy, CopyTraderPro, etc.) picks it up and mirrors it to your APEX account. If the copy trader only works with broker-connected accounts and NOT local sim accounts, this entire approach fails and we need to evaluate Rithmic instead.

**Test**: Place a 1-lot MES buy on a NinjaTrader sim account → Does your copy trader execute on APEX?

##### 0B. Decide Where NinjaTrader + CrossTrade Runs

CrossTrade's API runs on `localhost` — it talks to the local NinjaTrader instance. Your executor currently runs on the VPS (`ssh dora`). Options:

| Option | Pros | Cons | Recommendation |
|--------|------|------|----------------|
| **A: Move executor to local machine** | Simplest — localhost to localhost | Tied to your machine's uptime, must be on 24/5 | Only if you're OK leaving machine on |
| **B: Tailscale tunnel** | VPS executor stays, tunnel CrossTrade API | Small latency, one more moving part | Good middle ground |
| **C: Windows VPS (QuantVPS ~$30/mo)** | NinjaTrader + CrossTrade on dedicated server, 24/5 uptime | Extra cost, another server to manage | Best for production reliability |
| **D: Run NT8 on existing VPS** | No extra cost | VPS is Linux — NT8 is Windows only (Wine is fragile) | Not recommended |

**My recommendation**: Option C (Windows VPS) for serious multi-strategy live trading, or Option B (Tailscale) to start testing quickly.

##### 0C. Sign Up for CrossTrade

1. Go to [crosstrade.io](https://crosstrade.io)
2. Subscribe to **CrossTrade Pro** ($49/month) — this is the tier with REST API access
3. Install the CrossTrade add-on in NinjaTrader 8:
   - NinjaTrader → Tools → Add-On Manager → search "CrossTrade" → Install
   - OR download from their site and import via File → Import NinjaScript Add-On
4. Connect CrossTrade in NT8 → a CrossTrade panel should appear
5. Get your **API Key** from the CrossTrade dashboard/settings
6. Note your **CrossTrade base URL** (likely `http://localhost:{port}/v1/api` — port configured in CrossTrade settings)

**What to provide me**:
- CrossTrade API key/Bearer token
- CrossTrade API port (default from their settings)
- Names of the NinjaTrader sim accounts you create (e.g., "Sim-Strategy-1", "Sim-Strategy-2")

##### 0D. Create NinjaTrader Simulation Accounts

1. NinjaTrader → Tools → Options → General → Enable "Multi-Provider Mode"
2. In the Accounts tab → Right-click → Add Simulation Account
3. Create one account per strategy group you want to test independently
4. Name them descriptively (e.g., "Sim-ES-Momentum", "Sim-NQ-MeanRev", etc.)
5. Set starting balance to match your APEX account size (e.g., $50,000)

---

#### Phase 1: New CrossTrade Module (Code — ~2 hours)

Create `engine/src/crosstrade/` as a drop-in replacement for `engine/src/tradovate/` (execution-only, data stays on IBKR).

##### 1A. `engine/src/crosstrade/__init__.py`
Exports: `CrossTradeAuth`, `CrossTradeClient`, `CrossTradeTrader`

##### 1B. `engine/src/crosstrade/auth.py`
- Simple Bearer token auth (CrossTrade uses API key, not OAuth2)
- Interface matches `TradovateAuth` so executor swap is minimal:
  - `get_token()` → returns the static API key
  - No renewal needed (API key doesn't expire like OAuth tokens)
- Env var: `CROSSTRADE_API_KEY`

##### 1C. `engine/src/crosstrade/client.py`
- Async HTTP client wrapping CrossTrade REST API
- Base URL: `http://{CROSSTRADE_HOST}:{CROSSTRADE_PORT}/v1/api` (configurable for tunnel/remote)
- Bearer token auth header
- Rate limiting (match CrossTrade's limits)
- Retry with exponential backoff
- Key endpoints:
  - `GET /accounts` → list NinjaTrader accounts
  - `GET /positions` → list open positions
  - `GET /orders` → list active orders
  - `GET /executions` → list fills/executions
  - `POST /order` → place order (market, limit, stop, bracket)
  - `DELETE /order/{id}` → cancel order
  - `PUT /order/{id}` → modify order

##### 1D. `engine/src/crosstrade/trading.py`
- `CrossTradeTrader` class matching `TradovateTrader` interface
- **`place_bracket()`** — THE critical method:
  ```python
  # CrossTrade bracket order format:
  POST /v1/api/order
  {
    "account": "Sim-ES-Momentum",  # target specific sim account
    "instrument": "ES 06-26",       # NinjaTrader symbol format
    "action": "Buy",
    "order_type": "Market",
    "quantity": 1,
    "take_profit": 4.0,   # points offset (verify units!)
    "stop_loss": 9.75,    # points offset (verify units!)
  }
  ```
  - **TP/SL units**: Must verify if CrossTrade uses absolute price levels or offsets (Tradovate uses signed offsets in points)
  - Sign convention: Verify if CrossTrade auto-handles direction or needs manual +/- like Tradovate
- `place_order()` — single orders
- `cancel_order(order_id)` — cancel
- `get_positions(account)` — position queries
- `flatten_position(account, instrument)` — emergency close

##### 1E. `engine/src/crosstrade/contracts.py`
- NinjaTrader symbol format mapping:
  - Ralph `ES.v.0` → NinjaTrader `ES 06-26` (month-year format)
  - Ralph `NQ.v.0` → NinjaTrader `NQ 06-26`
  - Ralph `MES.v.0` → NinjaTrader `MES 06-26`
  - Ralph `GC.v.0` → NinjaTrader `GC 06-26`
- Rollover logic adapts from existing `contracts.py` (same month codes, different format)
- CrossTrade may accept either format — verify during testing

---

#### Phase 2: Executor Integration (Code — ~1 hour)

##### 2A. `engine/src/live/executor.py` Changes
- Import `CrossTradeTrader` instead of `TradovateTrader`
- Import `CrossTradeAuth` instead of `TradovateAuth`
- Add broker selection via config: `RALPH_LIVE_BROKER=crosstrade` (default) or `tradovate` (fallback)
- Update `execute_signal()`:
  - Use CrossTrade bracket format instead of Tradovate's `orderStrategyTypeId=2` params
  - Map account: strategy's sim account name → CrossTrade account parameter
- Update `_check_fills()`:
  - Poll CrossTrade `GET /executions` or `GET /positions` instead of Tradovate's `/orderstrategy/list`
  - OR use CrossTrade WebSocket for real-time fill notifications (preferred if reliable)
- Update `load_strategies()`:
  - Resolve NinjaTrader contract symbols instead of Tradovate contract IDs

##### 2B. `engine/src/config.py` Changes
- Add CrossTrade config fields:
  ```python
  crosstrade_api_key: str      # CROSSTRADE_API_KEY
  crosstrade_host: str          # CROSSTRADE_HOST (default: "localhost")
  crosstrade_port: int          # CROSSTRADE_PORT (default: from CrossTrade settings)
  ralph_live_broker: str        # RALPH_LIVE_BROKER ("crosstrade" or "tradovate")
  ```
- Keep Tradovate fields for backward compatibility (can remove later)

---

#### Phase 3: Database Migration (SQL — ~30 min)

##### 3A. Rename Tradovate-specific columns
```sql
-- Add generic broker columns (keep old for backward compat)
ALTER TABLE live_strategies ADD COLUMN broker_account_name TEXT;
ALTER TABLE live_orders ADD COLUMN broker_order_id TEXT;

-- Backfill from Tradovate columns
UPDATE live_strategies SET broker_account_name = tradovate_account_id::text WHERE tradovate_account_id IS NOT NULL;
UPDATE live_orders SET broker_order_id = tradovate_order_id::text WHERE tradovate_order_id IS NOT NULL;
```

##### 3B. Add sim account mapping
```sql
-- Map which NinjaTrader sim account each strategy routes to
-- broker_account_name = "Sim-ES-Momentum" etc.
-- This replaces tradovate_account_id for CrossTrade strategies
```

---

#### Phase 4: Testing (Manual — ~1 hour)

##### 4A. API Connectivity Test
- From wherever the executor runs, `curl` the CrossTrade API base URL
- Verify auth header works, accounts list returns, instruments list returns

##### 4B. Single Strategy Test Trade
- Enable ONE strategy on one sim account
- Wait for signal or trigger manually
- Verify: order appears in NinjaTrader, fill detected by executor, P&L calculated correctly

##### 4C. Copy Trade Verification
- Confirm the sim account trade was copied to APEX via NinjaTrader copy trader
- This is the end-to-end proof

##### 4D. Multi-Account Test
- Enable strategies on 2+ different sim accounts
- Verify orders route to correct accounts
- Verify copy trading works from multiple sim accounts simultaneously

---

#### Phase 5: Deployment

##### 5A. Update VPS `.env`
```bash
CROSSTRADE_API_KEY=your_key_here
CROSSTRADE_HOST=localhost  # or tunnel address
CROSSTRADE_PORT=xxxxx
RALPH_LIVE_BROKER=crosstrade
```

##### 5B. Deploy
```bash
rsync -avz --exclude '.env' --exclude 'node_modules' --exclude '.venv' \
  --exclude '.next' --exclude '.git' --exclude '__pycache__' \
  ~/live/ralph-trades-v3/ dora:~/live/ralph-trades-v3/

# Run migration on VPS
ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f ~/live/ralph-trades-v3/scripts/migrate_crosstrade.sql"

# Restart live executor (system-level, requires sudo on VPS)
# ssh dora then: sudo systemctl restart ralph-live
```

---

### Implementation Order (Weekend Timeline)

| When | What | Who |
|------|------|-----|
| **Friday evening** | Phase 0: Sign up CrossTrade, install add-on, create sim accounts, TEST copy trading from sim | Jonathan |
| **Saturday morning** | Phase 0 result → go/no-go decision | Jonathan tells me |
| **Saturday** | Phase 1: Write CrossTrade module | Claude |
| **Saturday** | Phase 2: Update executor | Claude |
| **Saturday** | Phase 3: DB migration script | Claude |
| **Saturday evening** | Phase 4A: API connectivity test | Jonathan + Claude |
| **Sunday morning** | Phase 4B-4D: Test trades | Jonathan + Claude |
| **Sunday afternoon** | Phase 5: Deploy to VPS | Jonathan + Claude |
| **Sunday 6PM ET** | Markets open — live | -- |

## Verification

