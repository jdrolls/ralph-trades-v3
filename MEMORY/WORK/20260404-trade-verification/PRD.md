---
task: Verify live trades match strategy backtests this week
slug: 20260404-trade-verification
effort: Extended
phase: complete
progress: 12/12
mode: algorithm
started: 2026-04-04T10:00:00
updated: 2026-04-04T10:00:00
---

## Context

Jonathan wants to verify that the live executor's trades from this week (March 30 - April 3) match what the strategies would have produced. This is a trade fidelity audit — checking if the executor is faithfully executing the backtested strategies.

### 4 Active Strategies
1. **Strategy 5 (Golden Eagle)**: trend_mtf on ES.v.0/MES, 15m base, fast=18/slow=16/htf_ema=10, tp=16/sl=39 ticks, 5 MES contracts
2. **Strategy 7 (Ultra Giant)**: grid_scalp on NG.v.0, 15m base, tp=211/sl=55 ticks, 2 NG contracts
3. **Strategy 8 (Mega Giant)**: trend on YM.v.0/MYM, 15m base, fast=16/slow=42, tp=338/sl=85 ticks, 5 MYM contracts
4. **Strategy 9 (Alpha Sentinel)**: trend_mtf on YM.v.0/YM, 1m base + 15m HTF, fast=3/slow=50/htf_ema=10, tp=42/sl=47 ticks, 1 YM contract

### Week's Results
- 71 total positions across 4 strategies
- Strategy 5: +$2,913.75 (24 trades)
- Strategy 7: +$20.00 (2 trades)
- Strategy 8: -$582.50 (3 trades)
- Strategy 9: -$1,995.00 (42 trades)

### Risks
- IBKR bar close used as proxy for actual fill prices — P&L accuracy affected
- CrossTrade webhook is fire-and-forget — no actual fill price feedback
- NinjaTrader sim data subscriptions can drop (NG especially)

## Criteria

- [x] ISC-1: All 4 enabled live strategies identified with full parameters
- [x] ISC-2: All live_positions from March 30-April 3 retrieved (71 trades)
- [x] ISC-3: Strategy source code reviewed for signal generation logic
- [x] ISC-4: Executor signal pipeline code reviewed (generate_signal flow)
- [x] ISC-5: P&L vs expected TP/SL levels analyzed for Strategy 5 (MES)
- [x] ISC-6: P&L vs expected TP/SL levels analyzed for Strategy 9 (YM)
- [x] ISC-7: P&L vs expected TP/SL levels analyzed for Strategy 7 (NG)
- [x] ISC-8: P&L vs expected TP/SL levels analyzed for Strategy 8 (MYM)
- [x] ISC-9: Trade direction consistency verified against strategy logic
- [x] ISC-10: Trade frequency evaluated against expected signal rates
- [x] ISC-11: Exit price accuracy mechanism analyzed (IBKR bar vs actual fill)
- [x] ISC-12: Actionable findings documented with severity ratings

## Decisions

## Verification
