---
task: Structured forward testing plan across sim accounts
slug: 20260407-200000_forward-testing-plan
effort: Extended
phase: complete
progress: 18/18
mode: algorithm
started: 2026-04-07T20:00:00
updated: 2026-04-07T20:00:00
---

## Context

Jonathan wants to do structured forward testing before purchasing more prop firm accounts. Currently only SimRalph-1 copy-trades to a live Apex PA account. The goal is to deploy diverse strategies across sim accounts this week (Tue Apr 8 – Fri Apr 11), evaluate Monday Apr 14, then go live with real prop firm accounts next week.

**Current state:**
- 5 sim accounts exist: SimRalph-1 (copy trading, has trend_mtf ES), SimRalph-2 (trend_mtf NG), SimRalph-3 (trend NQ eval), SimRalph-4 (trend_mtf NQ eval), SimRalph-5 (empty)
- User wants SimRalph-2 through SimRalph-20 but only 5 CrossTrade accounts exist
- 73 PA winners + 73 eval winners across 15 strategy types
- Single-TF strategies with base_tf != "1m" have INVALID backtest scores (known bug #34)

**Key constraint:** CrossTrade only has 5 sim accounts configured. NinjaTrader can support more but requires chart/Market Analyzer setup per instrument. Each account can run multiple strategies but they share the same daily loss limit and drawdown.

### Risks
- Only 5 sim accounts available — need to either create more or maximize usage of existing ones
- Single-TF strategies with base_tf != "1m" have misaligned backtester — forward test results won't match backtest
- NinjaTrader data subscriptions require open charts per instrument — too many instruments = missed data
- Multiple strategies per account make P&L attribution harder
- NG data subscription is intermittent in NinjaTrader

## Criteria

- [x] ISC-1: Strategy selection matrix created with safe vs unsafe classification
- [x] ISC-2: Account allocation plan maps strategies to SimRalph accounts
- [x] ISC-3: Only MTF or single-TF-1m strategies selected (backtester bug filter)
- [x] ISC-4: Both eval-mode and PA-mode strategies included in test
- [x] ISC-5: At least 5 different instruments covered across all accounts
- [x] ISC-6: At least 4 different strategy types covered across all accounts
- [x] ISC-7: SimRalph-1 unchanged (existing copy trade preserved)
- [x] ISC-8: SimRalph-test account purpose defined (daily pre-market testing)
- [x] ISC-9: Plan addresses NinjaTrader data subscription requirements
- [x] ISC-10: Plan addresses sim account creation if expanding beyond 5
- [x] ISC-11: Daily evaluation criteria defined for forward test week
- [x] ISC-12: Monday evaluation framework defined (go/no-go per strategy)
- [x] ISC-13: Top-scoring PA winners prioritized in selection
- [x] ISC-14: Top-scoring eval winners prioritized in selection
- [x] ISC-15: P&L tracked per strategy_id (multiple per account is safe)
- [x] ISC-16: Implementation steps for deploying strategies via dashboard
- [x] ISC-17: Risk limits defined per account (daily loss, max drawdown)
- [x] ISC-18: Forward test success metrics defined (executor fidelity, not just P&L)

## Decisions

## Verification
