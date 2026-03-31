---
task: Investigate and fix CrossTrade fill price discrepancy
slug: 20260330-171900_crosstrade-fill-price-investigation
effort: Extended
phase: verify
progress: 8/8
mode: algorithm
started: 2026-03-30T17:19:00Z
updated: 2026-03-30T17:50:00Z
---

## Context

Golden Eagle strategy (id=5) on SimRalph-1 recorded fill_price=6438.25 from the CrossTrade positions API, but NinjaTrader shows SimRalph-1 filled at 6449.25. This caused incorrect P&L calculations and incorrect bracket TP/SL placement.

### Root Cause

The positions API itself is **accurate** (verified via test on SimRalph-5). The wrong price was caused by **stale bracket orders from a previous trade** that created an unexpected position:

1. SimRalph-1 had a -5 short from 15:27 UTC with bracket: BuyToCover Limit @ 6444.75 (TP), BuyToCover Stop @ 6458.50 (SL)
2. DB was manually reset (`current_position = 0`) but NinjaTrader still had the short + bracket
3. Executor (thinking flat) sent Buy 5 market → NinjaTrader: -5 + 5 = 0 (flat). Fill at 6449.25
4. BUT: the old BuyToCover Limit @ 6444.75 was still working. When price dropped through 6444.75, it filled at 6438.25 → created +5 long position
5. Executor polled positions API → saw +5 long at `averagePrice: 6438.25` → recorded as its fill
6. New bracket SL @ 6439.50 was ABOVE this entry → triggered immediately/invalid → never filled

### Risks

- DB-only resets without NinjaTrader flatten leave ghost positions/brackets
- Executor can't distinguish between its intended fills and orphan bracket fills
- Old bracket orders persist indefinitely on NinjaTrader (GTC)

## Criteria

- [x] ISC-1: Test confirms /positions API returns accurate averagePrice
- [x] ISC-2: Test confirms /executions endpoint does not exist (404)
- [x] ISC-3: Root cause identified for 6438.25 vs 6449.25 discrepancy
- [x] ISC-4: Test trade on SimRalph-5 successfully places and flattens
- [x] ISC-5: /orders endpoint shown to not filter by account (returns all accounts)
- [x] ISC-6: Position data correctly filtered by account on /positions endpoint
- [x] ISC-7: Stale bracket orders from SimRalph-1 identified in /orders response
- [x] ISC-8: Fix plan documented for executor position reconciliation

## Decisions

- The positions API `averagePrice` is reliable for clean trades — no need to switch data source
- The root cause is DB/NinjaTrader desync, not an API accuracy issue
- Fix: executor should verify NinjaTrader position state before placing new trades
- Fix: add position reconciliation to `_reload_strategies()` and startup

## Verification

- SimRalph-5 test: Buy 1 MES → positions API returned averagePrice=6449.25 (correct market price within 1s)
- SimRalph-5 test: Flatten → positions API correctly shows empty
- /executions?account=SimRalph-5 → 404 Not Found (endpoint doesn't exist)
- /orders?account=SimRalph-5 → returned orders from SimRalph-1 AND SimRalph-5 (no account filtering!)
- /positions?account=SimRalph-5 → correctly filtered to SimRalph-5 only
