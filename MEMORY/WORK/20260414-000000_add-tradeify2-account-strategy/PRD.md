---
task: Add SimCT-Tradeify-2 sim account and evaluate best Tradeify strategy
slug: 20260414-000000_add-tradeify2-account-strategy
effort: Extended
phase: complete
progress: 18/18
mode: ALGORITHM
started: 2026-04-14T00:00:00Z
updated: 2026-04-14T00:00:00Z
---

## Context

Jonathan wants to register a new Tradeify sim account (SimCT-Tradeify-2, copying to TDFYSL50213667410) in the DB and prop farm tracking. He also wants to know the best strategy for this new account — not Cosmic Dragon (orb YM 5m, 7763bd69) which has only 4% Tradeify pass rate.

Current Tradeify-1 state:
- SimCT-Tradeify-1 (sim_account id=24, tradovate_account_id=TDFYSL50386091176)
- Strategy 54 enabled: Vortex Giant (orb RTY→M2K x2, winner 26be3393, 87.7% pass)
- prop_farm_accounts row 3: shows Lightning Wolf (CL) — POSSIBLE STALE DATA vs live RTY

Cosmic Dragon analysis: winner 7763bd69, orb YM 5m, 4% Tradeify eval pass rate. NOT suitable.

Top Tradeify strategies (excluding RTY/M2K) by eval_score:
1. Donchian MNQ (65952411): 92% pass, 11d avg, score 86.3
2. Donchian MNQ (8af97151): 92% pass, 11d avg, score 86.3
3. ORB MCL (f1f3a099): 91.7% pass, 20d avg (slow)
4. BB Squeeze NQ (3b6a2777): 87% pass, 16d avg
5. ORB 6B (1587aee0): 80.9% pass, 9.5d avg (fastest)

### Risks
- prop_farm_accounts row 3 references Lightning Wolf (CL) for Tradeify-1 but live strategy is Vortex Giant (RTY) — data inconsistency
- SimCT-Tradeify-2 may have a different name in NinjaTrader (must verify via CrossTrade /accounts before placing orders)
- Donchian MNQ has wide SL (1728 ticks) — need to confirm contract size is appropriate

## Criteria

- [x] ISC-1: sim_accounts row inserted for SimCT-Tradeify-2
- [x] ISC-2: sim_account tradovate_account_id = TDFYSL50213667410
- [x] ISC-3: sim_account broker_account_name = SimCT-Tradeify-2
- [x] ISC-4: sim_account is_active = true
- [x] ISC-5: prop_farm_accounts row inserted for Tradeify-2
- [x] ISC-6: prop_farm_account firm = 'tradeify'
- [x] ISC-7: prop_farm_account account_size = 50000
- [x] ISC-8: prop_farm_account status = 'eval'
- [x] ISC-9: prop_farm_account sim_account_id FK links to new sim account row
- [x] ISC-10: Cosmic Dragon (7763bd69) evaluated for Tradeify pass rate
- [x] ISC-11: Cosmic Dragon confirmed NOT recommended (4% pass rate)
- [x] ISC-12: Top alternative strategy identified with >85% Tradeify pass rate
- [x] ISC-13: Alternative strategy uses instrument different from RTY/M2K
- [x] ISC-14: Alternative strategy average pass days documented
- [x] ISC-15: Winner ID for recommended strategy verified in DB
- [x] ISC-16: Instrument conflict check vs Tradeify-1 (RTY/M2K) confirmed clear
- [x] ISC-17: Memory updated with SimCT-Tradeify-2 details
- [x] ISC-18: Flag raised about prop_farm_accounts Tradeify-1 data discrepancy

## Decisions

- Donchian MNQ (winner 65952411) is the best alternative: 92% Tradeify pass rate, 11d avg, clear of RTY/M2K conflict
- Not adding live_strategy yet — strategy decision must be confirmed first
- prop_farm_account drawdown_type = 'eod' (Tradeify uses EOD trailing drawdown)

## Verification
