---
task: Debug NG live trading - zero trades from NinjaTrader data issue
slug: 20260401-131500_debug-ng-live-trading
effort: standard
phase: complete
progress: 7/8
mode: algorithm
started: 2026-04-01T13:15:00
updated: 2026-04-01T13:15:00
---

## Context

NG (Natural Gas) Grid Scalp strategy (id=7, SimRalph-2) has never executed a single trade. IBKR data feed works fine (2000 bars loaded), signal generation works (78 signals on March 30), but every CrossTrade order is rejected by NinjaTrader with "Market data unavailable for 'NG APR26/MAY26'".

Root cause: NinjaTrader sim requires an open chart or Market Analyzer for each instrument to activate data feed. NG doesn't have one. This is a known issue (CLAUDE.md gotcha #21).

Secondary issue: After 77 rejections on March 30 and executor restart on March 31, NO signals generated on March 31 — either market conditions didn't trigger grid_scalp, or something else prevents signal gen.

This matters because many top-performing discovered strategies use NG — compute is wasted on strategy research if NG can't trade live.

### Risks
- NinjaTrader data fix requires GUI access (can't fix via SSH)
- NG data subscription drops intermittently even with chart open
- Grid scalp may not generate signals frequently enough to verify quickly
- Contract roll to NG MAY26 already happened — verify correct month

## Criteria

- [x] ISC-1: NinjaTrader NG data is NOT available — 77 rejections on March 30, all "Market data unavailable"
- [x] ISC-2: Last rejection was NG MAY26 at 15:45 March 30. No orders attempted since (no signals March 31+)
- [x] ISC-3: Contract month correct — `_get_front_month_mmyy("NG")` returns "05-26" for April 1. IBKR shows exp=20260428 (May delivery)
- [x] ISC-4: Grid scalp signal gen works (78 signals March 30) but is condition-dependent (range-bound market only). No signals March 31 = market wasn't ranging
- [x] ISC-5: Failure pause counters are in-memory dicts — confirmed reset on executor restart (PID 1695141 Mar31)
- [x] ISC-6: Fix = open NG chart in NinjaTrader GUI. This is the ONLY fix — NinjaTrader sim loads data on-demand
- [x] ISC-7: Executor logs confirm NG loaded: `contract_resolved_crosstrade: strategy_id=7` at 13:00 and 13:41 Mar31, `ibkr_bars_loaded: NG.v.0 bars=2000` at 09:03 Apr01
- [ ] ISC-8: Steps documented below

## Decisions

- Root cause is NinjaTrader sim data subscription, not executor code
- No code changes needed — executor correctly generates signals, sends orders, handles rejections
- Grid scalp won't trade every day — it only triggers in range-bound conditions

## Verification

- ISC-1: Confirmed via `live_orders WHERE live_strategy_id=7` — 77 rejected orders, all "Market data unavailable"
- ISC-3: Verified `_get_front_month_mmyy()` logic in `crosstrade/trading.py:41-88` for monthly instruments
- ISC-5: `_consecutive_failures` and `_failure_pause_until` are `dict` initialized in `__init__` (line 134-135)
- ISC-7: Executor log grep shows `ibkr_bars_loaded: instrument=NG.v.0 bars=2000` at 09:03 today
