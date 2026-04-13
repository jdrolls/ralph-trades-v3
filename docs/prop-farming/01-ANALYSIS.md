# Prop Farming Analysis

## Red Team Analysis — 8 Attack Vectors

### AV-1: Capital Runway Death Spiral (CRITICAL)
$2,000 at $40-150/account = 6-25 accounts before bankrupt. Your first 4-6 accounts need at least one payout or you're dead. At realistic rates (50% eval × 30% PA), probability of at least one payout from 6 accounts = 62%. **38% chance of going bust** before the flywheel starts.

**UPDATE:** PA survival data from Ralph's backtester shows 67% average survival rate for PA-mode winners, not 30%. This dramatically improves the math — bust probability drops to ~5% with 6 accounts.

**Mitigation:** Start with cheap accounts (Apex $35 eval, Tradeify $99 total). Maximize shot count. No hard portfolio stop-loss, but Week 8 checkpoint for thesis validation.

### AV-2: Correlated Failure — Accounts Are NOT Independent (HIGH)
The farming metaphor assumes independence. But all accounts depend on:
- Ralph strategies (if Ralph has a bad week, ALL accounts suffer)
- IBKR gateway (single point of failure for market data)
 NinjaTrader (copy trade hub)
- Macro events (FOMC, CPI hit all futures)

This is a monoculture, not diverse farming. One disease kills the whole field.

**Mitigation:** Instrument diversity helps but doesn't fix the Ralph dependency. Staggered starts reduce same-day macro exposure. Accept this as the fundamental risk of the model.

### AV-3: Payout Timeline Mismatch (HIGH)
- Eval: 1-15 trading days
- PA activation: 1-3 business days
- PA to first payout: 5+ qualifying days + processing (3-7 business days)
- **Best case: 4-5 weeks from purchase to cash**
- **Typical: 6-8 weeks**

You'll spend $480-1,200 before the first possible payout arrives.

**Mitigation:** Budget for 8 weeks of purchases before any returns. Don't count on first payout for reinvestment planning.

### AV-4: Detection Surface (MEDIUM-HIGH)
You're not just hiding automation — you're hiding a SYSTEM:
- Same NinjaTrader instance connecting to multiple firms
- Same IP address (VPS)
- Similar entry timing across accounts (copy trader adds jitter but pattern exists)
- Identical bracket TP/SL structures

**Mitigation:** Different instruments per firm, CrossTrade adds execution noise, one strategy per account. Avoid trading the same instrument in opposing directions at the same firm.

### AV-5: PA Phase Bottleneck (HIGH — MITIGATED by data)
Originally the biggest concern. PA rules are stricter than eval: consistency rule (50%), lower contracts, safety net.

**UPDATE:** Ralph's backtester already simulates full PA with consistency rules. PA-mode winners average 67% survival. Top strategies (donchian on CL, trend on various) hit 72-100% survival. This attack vector is largely mitigated by data — Ralph IS optimizing for PA survival in PA mode.

### AV-6: Copy Trade Quality Degradation (MEDIUM)
Signal chain: Ralph → CrossTrade → NinjaTrader → Copy Trader → Firm. Each hop adds 200-500ms. For tight TP strategies (12-16 ticks), 1-2 seconds of slippage degrades edge. NinjaTrader degrades at 15-20+ simultaneous connections.

**Mitigation:** Prefer strategies with wider TP (20+ ticks). Monitor NinjaTrader performance. Plan for second instance at 15+ accounts.

### AV-7: Firm Solvency and Rule Changes (MEDIUM)
80-100 prop firms shut down in 2024-2025. No insurance. Firm IS the counterparty. Rule changes can invalidate mid-PA accounts overnight.

**Mitigation:** Multi-firm diversification. Never keep >$5K pending at any single firm. Withdraw payouts ASAP.

### AV-8: Operational Burnout (MEDIUM)
Managing 10-20 accounts across 3-5 firms: different dashboards, payout processes, rule sets, tax reporting. The "passive income" image is misleading.

**Mitigation:** PAI-assisted weekly review sessions. Dashboard automation. Standardized weekly checklist.

---

## First Principles Analysis

### Constraint Classification

| Constraint | Type | Evidence |
|------------|------|----------|
| $2,000 starting capital | **Hard** (for now) | Jonathan's stated budget |
| Accounts cost $33-535 | **Hard** | Market prices |
| Eval pass rate ~89% (eval mode) | **Data** | 1,686 eval winners, avg 89.4% pass rate |
| PA survival ~67% (PA mode) | **Data** | 3,040 PA winners, avg 67.2% survival rate |
| Average payout ~$2K-4K | **Soft** | Depends on account size, varies by firm |
| 50/50 reinvest/save | **Assumption — WRONG at $2K** | Should be 90/10 initially |
| Accounts are independent | **FALSE** | All share Ralph + infra + market |
| Weekly review is sufficient | **Likely OK** | Eval accounts self-manage; PA needs more attention |

### EV Math (Updated with Real Data)

**Best estimate (Tradeify 50K, PA-mode winner):**
```
P_eval ≈ 0.89 (eval-mode avg) — but PA winners may not be eval-optimized
P_pa_survival ≈ 0.67 (PA-mode avg)
First payout ≈ $2,000
Cost = $99 (Tradeify one-time, no activation)

Optimistic EV = (0.89 × 0.67 × $2,000) - $99 = $1,093/account
```

**With 50% live-degradation haircut:**
```
P_eval = 0.45, P_pa = 0.33
Conservative EV = (0.45 × 0.33 × $2,000) - $99 = +$198/account
```

**Even pessimistic is positive.** The thesis holds.

### Key Insight
The plan's biggest "unknown" (PA survival) was never unknown — Ralph already had the data in 3,040 PA-mode winners. The real risks are correlated failure (Ralph bad week hits everything) and copy trade degradation at scale, not PA survival.

---

## Risk Matrix

| Risk | Likelihood | Impact | Mitigation | Phase |
|------|-----------|--------|-----------|-------|
| Capital runway exhaustion | Low (with data) | Fatal | Cheap shots first, 90% reinvest | 1 |
| Correlated failure (Ralph bad week) | Medium | High | Instrument diversity, staggered starts | 1-2 |
| Payout timeline mismatch | High | Medium | Budget for 8 weeks before returns | 1 |
| Automation detection | Low | High | Different instruments per firm, CrossTrade jitter | Ongoing |
| Copy trade degradation at scale | Medium | Medium | Wider TP strategies, monitor NinjaTrader | 3+ |
| Firm rule change mid-PA | Medium | Medium | Multi-firm diversification | 2+ |
| Firm insolvency | Low | High | Never >$5K pending at one firm | 3+ |
| NinjaTrader scaling limit | Low | Medium | Second instance at 15+ accounts | 3+ |
| Operational burnout | Medium | Medium | PAI weekly review, dashboard automation | Ongoing |
