> **Historical / superseded:** This is an unimplemented 2026-05 design record. Issue #2022 supersedes it for activation behavior: its internal firm-floor, freshness, and auto-disable vetoes are diagnostics rather than independent order rejection. Preserve this document's historical reasoning; do not treat it as current implementation or live behavior.

# Firm Risk Gate — Design Doc (REAL MONEY GATE)

> **Related (#599):** non-RTH funded deployment adds per-firm overnight-legality
> + EOD-trail flat-deadline rules (`FirmConfig.overnight_holds_allowed` /
> `mandatory_flat_time`) on top of this risk gate. See
> [14-NONRTH-DEPLOY-GATES.md](14-NONRTH-DEPLOY-GATES.md) Gate A.

**Issue:** [#247](https://github.com/jdrolls/ralph-trades-v3/issues/247) (spun off from [#240 Part C](https://github.com/jdrolls/ralph-trades-v3/issues/240), deferred from PR [#244](https://github.com/jdrolls/ralph-trades-v3/pull/244))
**Date:** 2026-05-14
**Status:** DESIGN — awaiting explicit user approval before any engine code lands.
**Scope:** Pre-implementation design only. This document defines what the gate does, where it sits, and how it is verified. No production code in this PR.

---

## Why this gate exists

Strategies decide to enter and exit based on **strategy-level** state (daily P&L, total P&L, entry/exit signal). They have **no awareness** of the **account-level** firm constraint they run into. Today's real failure mode:

> A strategy is up $200 on the day, but the underlying PA account is $50 from blowing its trailing DD because of yesterday's drawdown on a sibling strategy. The strategy will happily fire another trade and blow the account.

This is the **#1 systemic risk to the prop-farm payout flywheel** per [#240](https://github.com/jdrolls/ralph-trades-v3/issues/240) body. It is the same risk surface as gotcha [#83](../GOTCHAS.md) (cross-broker slippage) but **inverted**:

| | Gotcha #83 | Firm Risk Gate (this doc) |
|---|---|---|
| **When** | Pre-deployment (one-shot check before binding a strategy to a firm) | Every order (continuous check before fire) |
| **Input** | 30-day median + p95 slippage stats from `nt_executions` | Live `nt_account_snapshots.cash_value` |
| **Output** | sim-only veto OR clear-to-deploy | block-this-order OR pass-to-broker |
| **Failure mode** | Strategy is structurally incompatible | One stop-out at the wrong moment blows the account |

Per the [Flywheel Withdrawal Policy](08-FLYWHEEL-POLICY.md) and [Firm Verification Gate](09-FIRM-VERIFICATION-GATE.md), every blown account before $500 has cleared from that firm is **pure capital loss**. The gate exists to make every-order account survival a hard precondition of order submission.

---

## Where the gate sits in the order path

**File:** `engine/src/live/executor.py` (currently 4,700+ lines)
**Function:** `LiveExecutor.execute_signal(strategy, signal)` — declared at `executor.py:985`

The gate is the **last check before broker submission**. It lives between the existing Bulenox news-lockout gate and the broker dispatch:

```
executor.py:985  async def execute_signal(strategy, signal):
executor.py:996      quantity     = strategy.live_quantity or int(strategy.contract_size)
executor.py:1003     tp_ticks     = int(strategy.parameters.get("tp_ticks", 0))
executor.py:1004     sl_ticks     = int(strategy.parameters.get("sl_ticks", 0))
executor.py:1007     instrument   = strategy.live_instrument_id or strategy.instrument_id
executor.py:1030     <V4.1.24 SL-bar-overlap guard>
executor.py:1047     <V4.1.33 Bulenox news-lockout suppression>
                  ┌──────────────────────────────────────────────┐
                  │  NEW: firm_risk_gate (this design)            │
                  │  - reads latest nt_account_snapshots row      │
                  │  - computes distance_to_dd vs single-trade-$  │
                  │  - blocks or allows                           │
                  └──────────────────────────────────────────────┘
executor.py:1081     if self.broker == "crosstrade":  result = await self._execute_crosstrade(...)
executor.py:1084     else:                            result = await self._execute_tradovate(...)
```

**Placement rationale:**

1. **After news-lockout.** The news gate is firm-side admin behavior we cannot influence; the risk gate is our own discipline. News-lockout is faster to evaluate (in-memory window check), so it's correctly earlier.
2. **Before SL-proximity guard?** No — the SL-bar-overlap guard at `executor.py:1030` reads bar data that we already have and is purely about strategy mechanics, not account survival. It stays where it is.
3. **Not inside `RiskManager.can_trade`** (`engine/src/live/risk.py:44`). `can_trade` is the per-strategy daily-loss / max-position envelope. The firm risk gate is **per-account, cross-strategy**: it must see the bound PA account's broker-truth balance, not the sim master's P&L. Separate concerns; separate module.

**Module proposal:** `engine/src/live/firm_risk_gate.py` (new file, ~150 LOC), imported by `executor.py` and constructed once at startup. Holds:

- `FirmRiskGate.check_entry(strategy, instrument, action, quantity, sl_ticks, tp_ticks) -> GateDecision`
- `FirmRiskGate.check_open_positions(strategy) -> list[FlattenAction]` (called from the position-monitor loop, not `execute_signal`)
- `GateDecision = {"action": "allow" | "block" | "flatten", "reason": str, "evidence": dict}`

---

## Snapshot freshness requirement

The gate reads the **latest row** from `nt_account_snapshots` for the prop firm account bound to the strategy's `sim_account_id`. The freshness threshold is **5 minutes during RTH (`MarketHours.is_rth_open()`) and 30 minutes off-hours**.

| State | RTH freshness | Off-hours freshness | Rationale |
|-------|---------------|---------------------|-----------|
| Snapshot present + fresh | gate evaluates | gate evaluates | normal path |
| Snapshot present + stale | **BLOCK + alert** | **BLOCK + alert** | broker-truth balance unknowable; conservative refuse |
| Snapshot missing entirely | **BLOCK + alert** | **BLOCK + alert** | account never reported in; assume broken pipeline |
| `sim_account_id` not bound to any `prop_farm_accounts` row | **ALLOW** (with debug log) | **ALLOW** (with debug log) | sim-only strategy (e.g. SimRalph-*) — no PA account to protect |

**Why 5 minutes during RTH:** PR [#209](https://github.com/jdrolls/ralph-trades-v3/pull/209) wired `RalphFillsExporter.cs` to POST `Account.AccountItemUpdate` every **60 seconds** to `/account_snapshot` on `ralph-nt-webhook`. A 5-minute window survives:

- 1 missed POST (NT GUI hiccup)
- 1-2 minute network glitch
- 1 webhook restart

…without permanently grounding the gate. Six minutes is one standard-deviation tail of the 60-second cadence under healthy conditions.

**Why 30 minutes off-hours:** the snapshot exporter shuts down when NT is closed. The first snapshot of the day arrives at session-open (typically 09:30 ET). A pre-RTH entry signal (e.g. CL globex strategy at 06:00 ET) would otherwise block forever; 30 minutes covers the standard pre-market warm-up window and aligns with `update_prop_farm_balances.py`'s own staleness window (30 min RTH / 2h off-hours per `migrate_v4-1-34_nt_account_snapshots.sql:34`).

**Reuses existing RTH detection:** `engine.live.session.MarketHours` (already used by `executor.py` for session-window logic) — no new RTH calendar needed.

---

## Snapshot read-failure behavior — **CLOSED-FAIL**

The gate **fails closed**: any error reading `nt_account_snapshots` (DB connection drop, query timeout, deserialization failure) **blocks the order** and alerts.

| Failure | Behavior | Alert |
|---------|----------|-------|
| DB connection refused | BLOCK | Telegram: `firm_risk_gate_db_down strategy_id=… error=…` |
| Query returns no rows for `account_name` | BLOCK | Telegram: `firm_risk_gate_no_snapshot strategy_id=… account=… last_seen=…` (with last `observed_at` from any prior row, even ancient) |
| Latest `observed_at` stale beyond threshold | BLOCK | Telegram: `firm_risk_gate_stale_snapshot strategy_id=… account=… age_sec=…` |
| Latest `cash_value` is NULL or non-numeric | BLOCK | Telegram: `firm_risk_gate_invalid_snapshot strategy_id=… raw=…` |
| `prop_farm_accounts.firm` or `account_size` is NULL/unknown | BLOCK | Telegram: `firm_risk_gate_unknown_firm strategy_id=… firm=… size=…` |

**Why fail-closed:** an open-fail (allow-on-read-error) would let the worst-shape outage (DB partition during an active session) bypass exactly the gate that protects against the worst-shape financial loss (blown account). The cost of fail-closed is a brief trading pause; the cost of fail-open is an entire account. Asymmetric.

**Alert dedup:** every alert path here MUST use the existing Postgres-backed dedup primitive from PR [#230](https://github.com/jdrolls/ralph-trades-v3/pull/230) (`engine.live._alert_dedup`) to prevent a sustained outage from spamming the Telegram channel into uselessness. Dedup window: **15 minutes** per `(alert_type, strategy_id)`.

**Telegram-channel survivability:** the alert MUST also write a `firm_risk_gate_blocks` row to `MEMORY/OBSERVABILITY/firm_risk_gate.jsonl` (path mirrors `hooks/lib/observability-transport.ts` pattern). The audit/post-market check then surfaces all gate blocks in the next day's report regardless of whether Telegram delivered. This is the [Always-Loud Audit](../GOTCHAS.md) principle applied to the gate itself: no silent failures of the failure-handler.

---

## What gets checked

For an **entry signal**, the gate computes whether one full stop-out on this trade could breach the firm floor. For **already-open positions**, the gate evaluates whether the floor has been approached by adverse moves on other strategies bound to the same account.

### Entry-gate formula

```
single_trade_risk_usd = sl_ticks × tick_value × contract_size × quantity
distance_to_dd_usd    = cash_value − (account_size − trailing_drawdown)

ALLOW  if  distance_to_dd_usd > single_trade_risk_usd × safety_multiplier
BLOCK  otherwise
```

| Symbol | Source | Notes |
|--------|--------|-------|
| `sl_ticks` | `strategy.parameters['sl_ticks']` | already read at `executor.py:1004` |
| `tick_value` | `INSTRUMENT_CONFIG[instrument]['tick_value']` | `engine.src.config.INSTRUMENT_CONFIG` |
| `contract_size` | `INSTRUMENT_CONFIG[instrument]['contract_size']` (usually 1) | |
| `quantity` | `strategy.live_quantity or int(strategy.contract_size)` | already computed at `executor.py:996` |
| `cash_value` | `nt_account_snapshots.cash_value` latest row | broker-truth; pushed every 60s by NT |
| `account_size` | `prop_farm_accounts.account_size` | static per-account constant |
| `trailing_drawdown` | per `api/src/lib/firm-rules.ts::FIRM_DRAWDOWN` | shared with dashboard math |
| `safety_multiplier` | **1.5** (decision; see below) | covers slippage + one adjacent micro-trade |

**Why `safety_multiplier = 1.5`:** the SL is the worst-case-without-slippage exit. Cross-broker slippage measured under gotcha [#83](../GOTCHAS.md) shows median 0 ticks for every instrument except SI on Bulenox. A 1.5× multiplier covers:

- ~50% of measured P95 slippage on healthy instruments (1-8 ticks across the table in [12-COPY-TRADE-SLIPPAGE.md](12-COPY-TRADE-SLIPPAGE.md))
- one ~25%-of-DLL-sized adjacent strategy stop-out that might fire in the same minute on the same account

It does **not** cover SI on Bulenox (gotcha #83 already bans that combination at the deployment gate). The safety multiplier is **per-firm-tunable** in the config — if a future firm has structurally worse slippage, raise it for that firm.

### Worked example — Bulenox 50K, donchian SI on the way to blowing

| Symbol | Value |
|--------|------:|
| `sl_ticks` | 5 |
| `tick_value` (SI) | $25 |
| `contract_size` | 1 |
| `quantity` | 1 |
| `single_trade_risk_usd` | 5 × $25 × 1 × 1 = **$125** |
| `account_size` | $50,000 |
| `trailing_drawdown` | $2,500 (Bulenox 50K, per `firm-rules.ts:25`) |
| `cash_value` (today) | $47,650 |
| `dd_floor` | $50,000 − $2,500 = $47,500 |
| `distance_to_dd_usd` | $47,650 − $47,500 = **$150** |
| `single_trade_risk × 1.5` | $125 × 1.5 = **$187.50** |
| **Decision** | $150 ≤ $187.50 → **BLOCK** |

Without the gate: strategy fires, SL hits, $125 booked, balance lands at $47,525 — $25 above the floor. The account is alive on paper, but **one more tick of adverse close** lands it inside the prop firm's blown-account state. Worse, real cross-broker slippage on SI (median 35 ticks per gotcha #83) means the SL fills *148 ticks worse*, booking ~$3,700, blowing the account in a single trade. The gate blocks the entry — strategy halts for the day on this account, sim master keeps running for discovery.

### Worked example — Apex 50K, NQ trend strategy in healthy state

| Symbol | Value |
|--------|------:|
| `sl_ticks` | 20 |
| `tick_value` (NQ) | $5 |
| `contract_size` | 1 |
| `quantity` | 1 |
| `single_trade_risk_usd` | 20 × $5 × 1 × 1 = **$100** |
| `account_size` | $50,000 |
| `trailing_drawdown` | $2,500 (Apex 50K, per `firm-rules.ts:22`) |
| `cash_value` (today) | $50,800 |
| `dd_floor` | $50,000 − $2,500 = $47,500 |
| `distance_to_dd_usd` | $50,800 − $47,500 = **$3,300** |
| `single_trade_risk × 1.5` | $100 × 1.5 = **$150** |
| **Decision** | $3,300 > $150 → **ALLOW** |

Normal trading day on a healthy account: gate is invisible.

### Flatten-existing-positions formula

Called from the per-account position-monitor loop (NOT from `execute_signal`):

```
distance_to_dd_usd = cash_value − (account_size − trailing_drawdown)

if distance_to_dd_usd ≤ 0:
    → ACCOUNT_BLOWN — flatten all + disable + alert (gotcha #87 surface)

if distance_to_dd_usd ≤ flatten_threshold_usd:
    → FLATTEN_ALL on this account, BLOCK new entries until end of session

if distance_to_dd_usd ≤ block_threshold_usd:
    → BLOCK new entries, hold existing positions
```

Default thresholds (per-firm tunable, declared in code):

| Firm + size | `block_threshold_usd` | `flatten_threshold_usd` | Rationale |
|-------------|-----------------------:|------------------------:|-----------|
| Apex 50K | $500 | $250 | Trailing DD floor moves intraday; thresholds in dollars not % |
| Apex 100K | $750 | $400 | |
| Tradeify 50K | $400 | $200 | EOD floor; tighter than Apex because floor is fixed |
| Tradeify 100K | $600 | $300 | |
| MFFU 50K | $400 | $200 | Same as Tradeify (EOD, no DLL) |
| MFFU 100K | $600 | $300 | |
| Bulenox 50K | $500 | $250 | EOD, $2,500 trailing DD (per `firm-rules.ts:25`) |
| Bulenox 100K | $600 | $300 | |
| Lucid 50K | $400 | $200 | EOD, $2,000 trailing DD |
| Lucid 100K | $600 | $300 | |
| BluSky 50K | $400 | $200 | EOD, $2,000 trailing DD |
| BluSky 100K | $600 | $300 | |
| Goat 50K | $400 | $200 | EOD, $2,000 trailing DD |
| Goat 100K | $600 | $300 | |
| TradeDay 50K | $400 | $200 | EOD, $2,000 trailing DD |
| TradeDay 100K | $600 | $300 | |
| BlueGuardian 50K | $500 | $250 | EOD, $2,500 trailing DD |
| BlueGuardian 100K | $700 | $350 | |

The drawdown limits in the right column rationale match `api/src/lib/firm-rules.ts::FIRM_DRAWDOWN` (lines 22-30). The single source of truth for per-firm DD math stays in `firm-rules.ts`; the gate imports the Python mirror (proposed `engine.src.core.firm_configs.FIRM_DRAWDOWN`, which already exists at `engine/src/core/firm_configs.py`) so dashboard and engine read from the same table shape, validated by a unit test at build time.

**Why dollar thresholds not percentages:** the gate's job is to absorb **one bad trade's worth** of single-trade-risk plus a safety buffer. The dollar amount is what bites; the percentage is downstream. Per-firm-tunable dollar thresholds match the operator's actual mental model ("can I survive one stop-out from here?").

---

## Policy split — block-new vs flatten-existing

The two checks have **different urgencies** and **different blast radii**:

| Action | Trigger | What it does | When |
|--------|---------|--------------|------|
| **BLOCK new entries** | `single_trade_risk × 1.5 > distance_to_dd` (entry-time) OR `distance_to_dd ≤ block_threshold` (open-positions) | `execute_signal` returns early, no broker call. Strategy stays loaded; will retry on next signal. | Always-on. Cheap. Per-order. |
| **FLATTEN existing** | `distance_to_dd ≤ flatten_threshold` (open-positions) | Iterate all open positions on this account → submit flatten order via broker. **Disable strategy until next session start** to prevent rapid re-entry. | Tier 2. More aggressive. Per-account, not per-strategy. |
| **ACCOUNT_BLOWN** | `distance_to_dd ≤ 0` | Flatten everything + mark account blown in DB + disable all strategies bound to this account + alert. | Terminal. Rare (gate should have caught it earlier). |

**Why two tiers (block-new before flatten-existing):**

1. **Block-new is reversible.** If the snapshot was wrong (delayed, briefly off), the next snapshot 60 seconds later corrects the picture and the gate re-opens. No order was actually placed.
2. **Flatten-existing is destructive.** Closing a position at market deliberately realizes whatever the floating P&L is. If the floor was approached transiently (e.g. one minute of adverse move that mean-reverts), flattening crystallizes a loss that would have recovered.
3. **The tiered approach absorbs noise.** Block-new alone is sufficient for *most* approaches to the floor — strategies don't fire constantly, so blocking new entries naturally halts capital deployment. Flatten only fires when the floor is **so close** that even existing risk is no longer survivable.

**Counter-example to "always flatten":** Crimson Defender on Bulenox SI, gotcha [#83](../GOTCHAS.md) scenario. PA enters short at 81.14, immediately stops out at 81.13 for ~-$75. Account is at $48,978 ($1,022 from $47,500 floor). Strategy waits 30 minutes; PA mean-reverts 0.5 cents back to flat. If we had flattened on first floor-approach, we'd have crystallized the $75; instead we blocked-new and absorbed the noise. (This is also why the SL itself is the primary survival mechanism — the gate is a backstop, not the primary control.)

---

## Already-disabled / blown-account interaction

When the gate detects `distance_to_dd ≤ 0` (account already blown by an adverse move it didn't anticipate), it MUST:

1. Mark `prop_farm_accounts.status = 'BLOWN'` and `blown_date = NOW()` for this account.
2. Disable ALL `live_strategies` rows where `sim_account_id` resolves to this prop firm account (per the existing `live_strategies` → `sim_accounts` → `prop_farm_accounts` join at `executor.py:312-316`).
3. Honor gotcha [#83](../GOTCHAS.md) (open-position migration block): the disable MUST raise if any `live_positions` row is open for the strategy. Flatten first, then disable.
4. Alert via Telegram + JSONL audit log: `firm_risk_gate_account_blown account=… firm=… last_balance=… floor=…`

This intentionally mirrors gotcha [#87](../GOTCHAS.md) (Rithmic "administrators" error = blown account). The gate is the proactive version of that gotcha: catch the breach **before** the firm's admin layer rejects the next order with a misleading permission error.

---

## Firm-by-firm floor formula

The floor formula is the same shape for every firm in this codebase — **EOD anchored to starting balance** — and the only thing that varies is `trailing_drawdown`. The single source of truth is `api/src/lib/firm-rules.ts::FIRM_DRAWDOWN` (also mirrored in `engine/src/core/firm_configs.py`). A build-time test asserts the two are identical.

| Firm | Drawdown type | 25K | 50K | 100K | Source |
|------|---------------|-----|-----|------|--------|
| Apex | Trailing (production) / EOD (gate uses pessimistic EOD) | $1,500 | $2,500 | $2,500 | per project memory; doc-noted at `firm-rules.ts:9` |
| Tradeify | EOD locked at start+$100 | — | $2,000 | $3,000 | `firm_configs.py::TRADEIFY_SELECT_ACCOUNTS` |
| Bulenox | EOD trailing | — | $2,500 | $3,000 | `firm-rules.ts:25`, verified 2026-04-23 |
| MFFU | EOD | — | $2,000 | $3,000 | `firm-rules.ts:26` |
| Lucid | EOD | — | $2,000 | $3,000 | `firm-rules.ts:26` |
| BluSky | EOD | — | $2,000 | $3,000 | `firm-rules.ts:27` |
| Goat | EOD | — | $2,000 | $3,000 | `firm-rules.ts:28` |
| TradeDay | EOD | — | $2,000 | $3,000 | `firm-rules.ts:29` |
| BlueGuardian | EOD | — | $2,500 | $3,500 | `firm-rules.ts:30` |

**Floor formula (same for every firm):**

```
dd_floor_usd = account_size − trailing_drawdown
```

**Apex caveat:** Apex uses **intraday trailing** in production — the floor moves up with the high-water mark and locks at `start + max_trailing` after profit is achieved. The gate uses the **EOD-pinned-to-start** floor as a **pessimistic underestimate**: it never under-estimates risk, only over-estimates. Real Apex floor is always ≥ what the gate uses. Matches how `firm-rules.ts:7-8` documents the same conservatism for the dashboard. If a future iteration wants Apex-true trailing math, that math goes in `firm-rules.ts` and the gate inherits it.

**Firm-specific consistency rules (Tradeify 40%, Bulenox 40% in PA):** out of scope for v1 of the gate. The consistency rule is **already enforced post-eval** by `firm_configs.py::_check_eval_consistency`; the live gate cares about the immediate-blow risk, not the firm's payout-eligibility filter. Future v2 enhancement: if `distance_to_consistency_breach < expected_position_pnl`, raise a soft warning (not a block).

---

## Configuration surface

All tunables live in a new dataclass in `engine/src/live/firm_risk_gate.py`:

```python
@dataclass
class FirmRiskGateConfig:
    enabled: bool                       = True   # kill-switch
    safety_multiplier: float            = 1.5    # entry: single_trade_risk × this
    block_threshold_usd: dict[tuple[str, int], float]    # (firm, size) → $
    flatten_threshold_usd: dict[tuple[str, int], float]  # (firm, size) → $
    snapshot_freshness_rth_sec: int     = 300    # 5 min
    snapshot_freshness_offhours_sec: int = 1800  # 30 min
    alert_dedup_window_sec: int         = 900    # 15 min per (alert_type, strategy_id)
    fail_open_for_unbound: bool         = True   # SimRalph-* sim-only → allow
```

The kill-switch (`enabled=False`) exists so the operator can disable the gate without redeploying — e.g. during a known-good live test where a deliberate near-floor exercise is being run.

**Operator config path:** values are loaded from `engine/src/config.py` (settings.py-equivalent), reusing the existing pydantic-settings shape. Per-firm thresholds use a flattened env-var schema: `RALPH_FIRM_GATE__APEX_50000__BLOCK_THRESHOLD=500`. Defaults match the table above.

---

## Database schema additions

Two new tables (in a single migration `migrate_v4-1-40_firm_risk_gate.sql`):

```sql
-- 1. Per-block audit trail — every gate decision (allow + block) for forensics.
CREATE TABLE IF NOT EXISTS firm_risk_gate_decisions (
    id              BIGSERIAL PRIMARY KEY,
    decided_at      TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    strategy_id     INTEGER                  NOT NULL,
    account_name    VARCHAR(100)             NOT NULL,
    firm            VARCHAR(50)              NOT NULL,
    account_size    INTEGER                  NOT NULL,
    decision        VARCHAR(20)              NOT NULL,  -- 'allow' | 'block' | 'flatten' | 'account_blown'
    reason          VARCHAR(100)             NOT NULL,
    cash_value      NUMERIC(12, 2),
    dd_floor        NUMERIC(12, 2),
    distance_to_dd  NUMERIC(12, 2),
    single_trade_risk NUMERIC(12, 2),
    snapshot_age_sec INTEGER,
    instrument      VARCHAR(50),
    quantity        INTEGER,
    sl_ticks        INTEGER
);
CREATE INDEX IF NOT EXISTS idx_frgd_strategy_decided ON firm_risk_gate_decisions (strategy_id, decided_at DESC);
CREATE INDEX IF NOT EXISTS idx_frgd_account_decided ON firm_risk_gate_decisions (account_name, decided_at DESC);

-- 2. Operator-visible block summary — last block per (strategy, reason) for dashboard surface.
-- Optional; could be a view over (1). Including as table for cheaper dashboard reads.
CREATE TABLE IF NOT EXISTS firm_risk_gate_last_block (
    strategy_id     INTEGER     NOT NULL,
    reason          VARCHAR(100) NOT NULL,
    last_blocked_at TIMESTAMP WITH TIME ZONE NOT NULL,
    block_count_24h INTEGER     NOT NULL DEFAULT 0,
    PRIMARY KEY (strategy_id, reason)
);
```

The decision table writes on **every** evaluation (allow included) for the first 30 days post-launch so the operator can validate gate behavior matches expectations. After 30 days, switch to "block + flatten only" mode via a config flag to keep the table size bounded.

---

## Test plan — sim regression that proves the gate works

**Two-test minimum.** No code merges until both pass:

### Test A — Gate blocks the breaching order (BLOCK case)

**Setup:**
- Strategy: synthetic donchian SI 5m, `sl_ticks=130`, `tp_ticks=200`, `contract_size=1` (recreates the gotcha #83 worst-case)
- Account: synthetic Bulenox 50K bound to `account_name='TEST-BX-NEAR-FLOOR'`
- `nt_account_snapshots`: insert one row with `cash_value=$47,650`, `observed_at=NOW()`
- Signal: BUY at 81.88 (mid-bar, no SL-bar-overlap conflict)

**Expected:**
- `firm_risk_gate.check_entry` returns `{action: "block", reason: "single_trade_risk_exceeds_dd_distance", evidence: {single_trade_risk_usd: 3263, distance_to_dd_usd: 150, safety_multiplier: 1.5}}`
- `execute_signal` returns early WITHOUT calling `_execute_crosstrade` or `_execute_tradovate` (verified by mock that asserts zero broker calls)
- One row inserted into `firm_risk_gate_decisions` with `decision='block'`
- Telegram alert fires once (dedup window honored — second identical signal within 15min produces no second alert)

### Test B — Gate allows the non-breaching order (ALLOW case)

**Setup:**
- Strategy: NQ trend, `sl_ticks=20`, `tp_ticks=80`, `contract_size=1`
- Account: synthetic Apex 50K bound to `account_name='TEST-APEX-HEALTHY'`
- `nt_account_snapshots`: insert one row with `cash_value=$50,800`, `observed_at=NOW()`
- Signal: BUY

**Expected:**
- `firm_risk_gate.check_entry` returns `{action: "allow", reason: "ok", evidence: {single_trade_risk_usd: 100, distance_to_dd_usd: 3300}}`
- `execute_signal` proceeds to broker dispatch (verified by mock that asserts exactly one broker call)
- One row inserted into `firm_risk_gate_decisions` with `decision='allow'`
- No Telegram alert

### Test C — Snapshot-stale BLOCK (closed-fail behavior)

**Setup:**
- Same as Test B BUT `observed_at = NOW() - 10 minutes` (older than 5-minute RTH threshold)

**Expected:**
- `firm_risk_gate.check_entry` returns `{action: "block", reason: "stale_snapshot", evidence: {snapshot_age_sec: 600, threshold_sec: 300}}`
- No broker call
- Telegram alert: `firm_risk_gate_stale_snapshot`
- This test runs with `MarketHours.is_rth_open()` mocked to True

### Test D — Sim-only strategy passes through (unbound account ALLOW)

**Setup:**
- Strategy bound to `sim_account='SimRalph-1'` with NO `prop_farm_accounts` row (`fail_open_for_unbound=True`)

**Expected:**
- `firm_risk_gate.check_entry` returns `{action: "allow", reason: "sim_only_no_pa_account"}`
- Debug log only (no Telegram alert)
- Broker dispatch proceeds

### Test E — Flatten on existing positions when floor breached

**Setup:**
- Open `live_positions` row for synthetic strategy on `account_name='TEST-MFFU-NEAR-FLOOR'` (MFFU 50K, floor $48,000)
- `nt_account_snapshots`: latest `cash_value=$48,150` (≥ flatten_threshold=$200 → $150 ≤ $200 → flatten)

**Expected:**
- `firm_risk_gate.check_open_positions(strategy)` returns `[FlattenAction(strategy_id, reason='distance_to_dd_below_flatten_threshold')]`
- The flatten path calls the broker close routine on the open position
- Strategy is disabled (`live_strategies.enabled = False`) AFTER the position closes (gotcha #83 ordering)
- Telegram alert fires + JSONL audit row written
- Subsequent entry signals on this strategy return BLOCK without re-evaluating cash

**Regression coverage:**

- All five tests live in `engine/tests/test_firm_risk_gate.py`
- Run under the existing `pytest tests/` suite
- Caplog assertions verify the audit log lines fire (per the FixIssue gotcha about log-line content needing `caplog` probes)
- The Test B + Test C pair share the same strategy/account shape so a future regression that breaks the freshness check in isolation gets caught (cf. sibling-pytest-pollution gotcha: tests use literal fixture data, not module-level imports from `src.config`)

**Acceptance criterion:** both Test A and Test B pass before any PR opens. Tests C, D, E pass before deploy to dora. Performance check: `check_entry` adds ≤5ms p99 latency to `execute_signal` (validated by a benchmark test that runs 1000 iterations and asserts the timing).

---

## Approval-gate before code

Per issue [#247](https://github.com/jdrolls/ralph-trades-v3/issues/247) acceptance criteria item 2:

> **Explicit user approval** of the design before code lands.

This document is the approval artifact. No engine code lands until Jonathan has explicitly approved the following decisions:

1. ☐ Gate placement at `executor.py:1080` (after news-lockout, before broker dispatch)
2. ☐ New module `engine/src/live/firm_risk_gate.py` (vs. extending `risk.py`)
3. ☐ Snapshot freshness: 5 min RTH / 30 min off-hours
4. ☐ Fail-closed on snapshot read failure (vs. fail-open)
5. ☐ `safety_multiplier = 1.5` for entry-gate
6. ☐ Two-tier policy: block-new before flatten-existing
7. ☐ Per-firm dollar thresholds (table above) — not per-firm percentages
8. ☐ EOD-pinned-to-start as the pessimistic Apex floor (matches `firm-rules.ts:7-8` doctrine)
9. ☐ Decision audit table (`firm_risk_gate_decisions`) — logs every decision for 30 days
10. ☐ Sim-only strategies (unbound to `prop_farm_accounts`) pass through (`fail_open_for_unbound=True`)
11. ☐ Test plan (Tests A-E) is sufficient before deploy

When all 11 are checked in a comment on this PR or on issue #247, the implementation issue (a follow-up) can be filed.

---

## Out of scope for v1 of the gate

Tracked here so they don't surprise a future reader. Each is a candidate v2/v3 follow-up:

- **Firm-specific consistency-rule warnings** (Tradeify 40%, Bulenox 40% PA, Lucid 50% eval). Already enforced post-eval; v1 gate cares only about immediate-blow risk.
- **Multi-leg / hedge-aware risk netting.** v1 assumes every order is an independent worst-case stop-out. If a strategy entered a paired position later, the gate would double-count. Acceptable because (a) Ralph strategies are not multi-leg today and (b) over-counting is the safe direction.
- **Apex trailing-DD high-water-mark math.** v1 uses pessimistic EOD anchored at start. Real Apex floor is always ≥ this; the gate is always conservative.
- **Pre-news lockout for non-Bulenox firms.** Bulenox news-lockout is already handled at `executor.py:1054`. Other firms haven't shown the same auto-lockout behavior. If they ever do, the pattern there is the template.
- **Dashboard UI for gate decisions.** PR [#244](https://github.com/jdrolls/ralph-trades-v3/pull/244) added per-row firm-aware DD on the Live Trading page; gate-decision history is a natural follow-up (use `firm_risk_gate_decisions` as the data source).
- **Adaptive `safety_multiplier`.** v1 is a constant. A future version could lower it on instruments with proven sub-tick slippage history (e.g. ES, MES) and raise it on instruments with structurally worse fills.

---

## References

- Issue [#247](https://github.com/jdrolls/ralph-trades-v3/issues/247) — this design's tracking issue
- Issue [#240](https://github.com/jdrolls/ralph-trades-v3/issues/240) — Part C "REAL MONEY GATE" original ask
- PR [#244](https://github.com/jdrolls/ralph-trades-v3/pull/244) — Part A shipped (firm-aware UI), Part C deferred to this design doc
- PR [#209](https://github.com/jdrolls/ralph-trades-v3/pull/209) — `nt_account_snapshots` table + 60s NT push that this gate reads from
- PR [#230](https://github.com/jdrolls/ralph-trades-v3/pull/230) — Postgres-backed alert dedup primitive reused by this gate
- [`api/src/lib/firm-rules.ts`](../../api/src/lib/firm-rules.ts) — single source of truth for firm DD math (lines 21-31)
- [`engine/src/core/firm_configs.py`](../../engine/src/core/firm_configs.py) — Python mirror of the same firm math (the gate imports from here)
- [`engine/src/live/executor.py:985`](../../engine/src/live/executor.py) — `execute_signal` — gate placement target
- [`engine/src/live/risk.py:44`](../../engine/src/live/risk.py) — `RiskManager.can_trade` — sibling concern (per-strategy, not per-account)
- [`scripts/migrate_v4-1-34_nt_account_snapshots.sql`](../../scripts/migrate_v4-1-34_nt_account_snapshots.sql) — snapshot table schema
- [08-FLYWHEEL-POLICY.md](08-FLYWHEEL-POLICY.md) — why every blown account before $500 cleared is pure loss
- [09-FIRM-VERIFICATION-GATE.md](09-FIRM-VERIFICATION-GATE.md) — binary criterion for trusting a firm with scaled capital
- [12-COPY-TRADE-SLIPPAGE.md](12-COPY-TRADE-SLIPPAGE.md) — same risk surface, pre-deployment side (gotcha #83)
- [docs/GOTCHAS.md](../GOTCHAS.md) — #83 (cross-broker slippage), #87 (Rithmic "administrators" = blown account)

---

## Changelog

| Date | Change | Refs |
|------|--------|------|
| 2026-05-14 | Initial design doc (this PR). Awaits user approval before any engine code lands. | #247 #240 #244 |
