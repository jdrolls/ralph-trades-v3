# Forward Testing Plan — Week of April 7-11, 2026

## Goal
Validate executor fidelity across diverse strategy types and instruments before scaling to real prop firm accounts. Monday April 14: evaluate results, decide which strategies go live.

---

## Account Allocation

### SimRalph-1 (UNCHANGED — Copy Trading to Apex PA)
| # | Winner | Strategy | Instrument | Score | Mode | Base TF | Pass Rate |
|---|--------|----------|------------|-------|------|---------|-----------|
| 5 | Golden Eagle | trend_mtf | ES.v.0 (MES) | 98.4 | PA | 15m | 82% |

**Do not touch.** This is the only account copy-trading to live.

---

### SimRalph-2 — Indices (NQ family)
| Winner | Strategy | Instrument | Score | Mode | Base TF | Pass Rate | TP/SL |
|--------|----------|------------|-------|------|---------|-----------|-------|
| Electric Flash | trend_mtf | MNQ.v.0 | 94.0 | PA | 15m | 85% | 115/251 |
| Silent Eagle | stoch_pop | MNQ.v.0 | 80.6 | PA | 1m | 75% | 1850/2226 |

**Why:** Top-scoring PA winner on MNQ + different strategy type (stoch_pop) on same instrument = tests whether two strategies on same instrument/account interact correctly. Both 1m-safe.

---

### SimRalph-3 — Indices (YM) + Bonds (ZN)
| Winner | Strategy | Instrument | Score | Mode | Base TF | Pass Rate | TP/SL |
|--------|----------|------------|-------|------|---------|-----------|-------|
| Phantom Panther | trend_mtf | YM.v.0 | 92.1 | PA | 15m | 94% | 45/19 |
| Scarlet Sentinel | grid_scalp | ZN.v.0 | 89.6 | PA | 1m | 65% | 25/52 |

**Why:** #3 scorer (YM) + different asset class (bonds). grid_scalp exercises completely different code path than trend_mtf. ZN has unique tick size (1/32nds). Both safe.

---

### SimRalph-4 — Energy + Currency
| Winner | Strategy | Instrument | Score | Mode | Base TF | Pass Rate | TP/SL |
|--------|----------|------------|-------|------|---------|-----------|-------|
| Iron Wizard | trend_mtf | CL.v.0 | 82.3 | PA | 15m | 93% | 65/6 |
| Phantom Knight | trend_mtf | 6B | 79.1 | PA | 1m | 58% | 8/4 |

**Why:** Energy (CL) and currency (6B) — two completely different markets not yet tested. CL has 93% pass rate. 6B tests a non-`.v.0` instrument ID (potential edge case in executor). Note the tight TP/SL on 6B (8/4 ticks) — good stress test for execution speed.

---

### SimRalph-5 — Eval Mode Testing
| Winner | Strategy | Instrument | Score | Mode | Base TF | Pass Rate | TP/SL |
|--------|----------|------------|-------|------|---------|-----------|-------|
| Shadow Ranger | session_mom | ES.v.0 | 22.0 | eval | 1m | 90% | 166/80 |
| Turbo Dragon | session_mom | NQ.v.0 | 36.9 | eval | 1m | 93% | 500/212 |

**Why:** Eval mode strategies (different risk profile than PA). session_momentum exercises yet another code path. ES and NQ are liquid, reliable data feeds. Tests whether eval-optimized strategies behave differently in live execution.

---

### SimRalph-test (First Demo Test account)
**Purpose:** Daily pre-market validation. NOT for strategy evaluation.

**Daily routine (before 9:30 AM ET):**
1. Send one test market order per instrument being traded that day
2. Verify fill acknowledgment from CrossTrade
3. Immediately flatten
4. Confirm position shows 0 in both DB and CrossTrade

**Instruments to test daily:** ES/MES, NQ/MNQ, YM, ZN, CL, 6B

---

### SimRalph-6 — NQ + NG
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Quantum Phoenix | trend_mtf | NQ.v.0 | 83.9 | PA | 5m | 291/115 |
| Solar Giant | bb_squeeze | NG.v.0 | 80.0 | PA | 1m | 68/24 |

---

### SimRalph-7 — QM + ZT (Mini Crude + 2-Year Note)
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Lunar Phoenix | trend_mtf | QM.v.0 | 77.7 | PA | 1m | 9/3 |
| Thunder Giant | va | ZT.v.0 | 73.6 | PA | 1m | 160/79 |

---

### SimRalph-8 — 6B + ZN (Currency + Bonds)
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Solar Condor | bb_fade | 6B | 74.5 | PA | 1m | 75/70 |
| Solar Knight | rsi_bounce | ZN.v.0 | 68.3 | PA | 1m | 85/58 |

---

### SimRalph-9 — ES + MYM (Session Momentum + Stochastic)
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Omega Ranger | session_mom | ES.v.0 | 72.0 | PA | 1m | 63/69 |
| Silent Sentinel | stoch_pop | MYM.v.0 | 72.4 | PA | 1m | 5000/2500 |

---

### SimRalph-10 — MYM + NG
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Electric Panther | trend_mtf | MYM.v.0 | 67.4 | PA | 1m | 100/2500 |
| Solar Avenger | micro_scalp | NG.v.0 | 67.2 | PA | 1m | 220/54 |

---

### SimRalph-11 — NG + MNQ
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Alpha Phoenix | trend | NG.v.0 | 66.4 | PA | 1m | 40/9 |
| Phantom Ninja | micro_scalp | MNQ.v.0 | 65.9 | PA | 1m | 3752/1420 |

---

### SimRalph-12 — MNQ + UB
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Iron Eagle | bb_fade | MNQ.v.0 | 65.1 | PA | 1m | 1254/2500 |
| Spirit Ranger | va | UB.v.0 | 63.1 | PA | 1m | 23/28 |

---

### SimRalph-13 — 6C + MES
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Shadow Condor | vwap_bands | 6C.v.0 | 63.3 | PA | 1m | 500/101 |
| Hyper Defender | trend_mtf | MES.v.0 | 62.1 | PA | 15m | 156/1000 |

---

### SimRalph-14 — ZN + UB (Bonds)
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Stealth Eagle | stoch_pop | ZN.v.0 | 61.4 | PA | 1m | 102/80 |
| Spirit Monk | trend_mtf | UB.v.0 | 58.7 | PA | 1m | 80/38 |

---

### SimRalph-15 — NG + QM (Energy)
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Hyper Defender | grid_scalp | NG.v.0 | 57.9 | PA | 1m | 171/39 |
| Golden Wolf | rsi_bounce | QM.v.0 | 45.1 | PA | 1m | 57/75 |

---

### SimRalph-16 — NG + ZB (Energy + Long Bonds)
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Phantom Falcon | keltner | NG.v.0 | 41.9 | PA | 1m | 68/14 |
| Crimson Viper | trend_mtf | ZB.v.0 | 38.9 | PA | 5m | 51/40 |

---

### SimRalph-17 (Eval Mode) — NQ + 6B
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Lightning Sentinel | trend_mtf | NQ.v.0 | 22.4 | eval | 1m | 465/94 |
| Alpha Guardian | micro_scalp | 6B | 50.1 | eval | 1m | 400/200 |

---

### SimRalph-18 (Eval Mode) — NQ + NG
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Solar Falcon | grid_scalp | NQ.v.0 | 7.8 | eval | 1m | 500/250 |
| Phantom Knight | grid_scalp | NG.v.0 | 24.4 | eval | 1m | 98/51 |

---

### SimRalph-19 (Eval Mode) — NG + MNQ
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Prime Hawk | trend_mtf | NG.v.0 | 32.8 | eval | 1m | 152/20 |
| Shadow Knight | trend_mtf | MNQ.v.0 | 29.1 | eval | 5m | 3590/2500 |

---

### SimRalph-20 (Eval Mode) — YM + UB
| Winner | Strategy | Instrument | Score | Mode | Base TF | TP/SL |
|--------|----------|------------|-------|------|---------|-------|
| Stealth Guardian | trend_mtf | YM.v.0 | 10.4 | eval | 1m | 93/44 |
| Electric Panther | trend_mtf | UB.v.0 | 15.5 | eval | 1m | 80/35 |

---

## Coverage Summary

| Dimension | Coverage |
|-----------|----------|
| **Strategy types** | 12 (trend_mtf, stoch_pop, grid_scalp, bb_squeeze, bb_fade, session_mom, va, micro_scalp, rsi_bounce, vwap_bands, keltner, trend) |
| **Instruments** | 14 (ES, MNQ/NQ, YM/MYM, ZN, CL, 6B, NG, QM, ZT, MES, UB, ZB, 6C) |
| **Modes** | PA (31 strategies) + eval (8 strategies) |
| **Accounts** | All 20 SimRalph accounts utilized |
| **Total strategies** | 39 (1 existing + 38 new) |

### Executor Code Paths Tested

| Code Path | Strategy | Verified By |
|-----------|----------|-------------|
| MTF dict construction | trend_mtf (6 instances) | Multiple instruments |
| Single-TF 1m pass-through | stoch_pop, grid_scalp, session_mom | 4 instances |
| Large TP/SL (wide brackets) | stoch_pop MNQ (1850/2226) | SimRalph-2 |
| Tight TP/SL (fast fills) | trend_mtf 6B (8/4) | SimRalph-4 |
| Bond tick conversion (1/32) | grid_scalp ZN | SimRalph-3 |
| Currency instrument (no .v.0) | trend_mtf 6B | SimRalph-4 |
| Energy contract roll | trend_mtf CL | SimRalph-4 |
| Multi-strategy same account | All accounts with 2 strategies | SimRalph-2,3,4,5 |
| Multi-strategy same instrument | MNQ on SimRalph-2 | Two different strategy types |

---

## Strategies NOT Selected (and why)

| Strategy | Reason Excluded |
|----------|----------------|
| Any single-TF with base_tf != 1m | **Backtester bug #34** — scores invalid, can't compare forward vs back |
| bb_fade, bb_squeeze, keltner, etc. on 15m/5m | Same bug — these are single-TF |
| trend_mtf NG (already on SimRalph-2) | Swap to MNQ for better instrument diversity |
| micro_scalp, donchian, vwap_bands, orb | Lower priority — can add in Phase 2 with more accounts |
| MNG.v.0 winners | MNG not available on Tradovate for Apex (CLAUDE.md #12) |

---

## Risk Limits Per Account

| Account | Daily Loss Limit | Max Drawdown | Rationale |
|---------|-----------------|--------------|-----------|
| SimRalph-1 | $500 | $2,000 | Standard — real money copy trading |
| SimRalph-2 | $700 | $2,500 | 2 MNQ strategies, stoch_pop has wide SL |
| SimRalph-3 | $700 | $2,500 | YM (small ticks) + ZN (small moves) |
| SimRalph-4 | $700 | $2,500 | CL volatile, 6B tight — balanced |
| SimRalph-5 | $500 | $2,000 | Eval mode, conservative |

---

## NinjaTrader Data Requirements

**Charts/Market Analyzer needed for all base instruments:**
- ES (SimRalph-1, 5, 9, 13)
- NQ (SimRalph-2, 5, 6, 11, 17, 18, 19)
- YM (SimRalph-3, 9, 10, 20)
- ZN (SimRalph-3, 8, 14)
- CL (SimRalph-4, 7)
- 6B (SimRalph-4, 8, 17)
- NG (SimRalph-6, 10, 11, 15, 16, 18, 19)
- QM (SimRalph-7, 15)
- ZT (SimRalph-7)
- UB (SimRalph-12, 14, 20)
- ZB (SimRalph-16)
- 6C (SimRalph-13)

**Total: 12 instrument charts.** IBKR subscribes to base instruments. MNQ→NQ, MES→ES, MYM→YM.

**High risk instruments:** NG (7 strategies across 6 accounts — if data drops, big impact). Keep Market Analyzer chart open for NG at all times.

---

## Implementation Steps

### Phase 1: Cleanup existing (Tonight, April 7)
1. Disable current strategies on SimRalph-2,3,4 that we're replacing
2. Keep SimRalph-1 untouched

### Phase 2: Deploy new strategies (Tonight/Tomorrow morning)
For each new strategy:
1. Enable via dashboard (`/live/strategies` → Enable Live Trading)
2. Select the winner by ID
3. Assign to correct SimRalph account
4. Set risk limits per table above
5. Wait 60s for executor hot-reload to pick it up
6. Verify in executor logs: `journalctl --user -u ralph-live -f` (wait, ralph-live is system-level: check `live-executor.log`)

### Phase 3: Verify NinjaTrader (Tuesday morning before market open)
1. SSH to VPS, check NinjaTrader has charts for all 6 instruments
2. Run pre-market test via SimRalph-test: one test order per instrument
3. Verify all fill + flatten
4. Monitor first 30 min of market for signal generation

### Phase 4: Daily monitoring (Tue-Fri)
**Morning (9:30-10:00 AM ET):**
- Check executor logs for errors
- Verify all strategies generated at least one signal check
- Check IBKR bar data flowing for all instruments

**End of day (4:00 PM ET):**
- Check `live_positions` for each strategy: did trades match expected behavior?
- Compare entry/exit prices to IBKR bar data
- Note any session flatten issues
- Check for rejection patterns in logs

**Cross-reference with NinjaTrader:**
- Compare NT CSV fills to executor's `live_positions`
- Flag any discrepancy > 2 ticks

### Phase 5: Monday evaluation (April 14)
For each strategy, evaluate:

| Metric | Pass | Fail |
|--------|------|------|
| Executor ran without errors | No crashes, no hangs | Any executor error |
| Signals generated | At least 1 signal per day | Zero signals = data issue |
| Trades executed | Orders placed and filled | Rejections, timeouts |
| TP/SL accuracy | Bracket orders match winner params | Wrong TP/SL values |
| Exit price accuracy | Computed price within 5 ticks of NT fill | >5 tick discrepancy |
| P&L direction | Consistent with backtest win rate (+/- variance) | Systematic losses inconsistent with backtest |
| Session flatten | Clean flatten, accurate exit pricing | Orphaned positions, $0 exits |

**Go/No-Go decision per strategy:**
- **GO**: All metrics pass → candidate for real prop firm account
- **CONDITIONAL**: Minor issues → fix executor bug, retest next week
- **NO-GO**: Fundamental executor issue for this strategy type → don't deploy until fixed

---

## Phase 2 Expansion (Week of April 14+)

Once Phase 1 validates the executor:
1. Create SimRalph-6 through SimRalph-10 in NinjaTrader + CrossTrade
2. Add more strategy types: bb_squeeze, keltner, micro_scalp, vwap_bands (all on 1m base)
3. Add more instruments: QM, RTY/M2K, UB
4. Begin purchasing real Apex accounts for copy trading from validated strategies

---

## Winner IDs for Deployment

| Account | Winner Name | Winner ID |
|---------|------------|-----------|
| SimRalph-2 | Electric Flash (trend_mtf MNQ) | `9660bbdb-f197-4f5b-8750-765736d02ab3` |
| SimRalph-2 | Silent Eagle (stoch_pop MNQ) | `d2f71b3a-194e-494f-9e9c-cf283e2033b6` |
| SimRalph-3 | Phantom Panther (trend_mtf YM) | `f482c37d-c2f9-4695-8ee4-19b8d29c8c0c` |
| SimRalph-3 | Scarlet Sentinel (grid_scalp ZN) | `319aa87e-c07f-4c85-904f-3fc24d987955` |
| SimRalph-4 | Iron Wizard (trend_mtf CL) | `fd7fce94-8f69-4895-8ba8-bf3f308ef8c2` |
| SimRalph-4 | Phantom Knight (trend_mtf 6B) | `c081acfb-428f-42af-a2c0-e86c6abf80ae` |
| SimRalph-5 | Shadow Ranger (session_mom ES) | `315d3b47-c34d-4c9a-8566-590c60d59a96` |
| SimRalph-5 | Turbo Dragon (session_mom NQ) | `a6cc72fd-5ae3-4d0b-a525-3deae35c20cd` |

**Disable these existing strategies first:**
| ID | Account | Current Strategy | Action |
|----|---------|-----------------|--------|
| 10 | SimRalph-2 | trend_mtf NG | Disable |
| 11 | SimRalph-3 | trend NQ (eval) | Disable |
| 12 | SimRalph-4 | trend_mtf NQ (eval) | Disable |
