# PA Survival Data from Ralph's Backtester

**Key Finding:** PA survival rate was never unknown. Ralph already simulates the full PA phase including consistency rules, safety net, payout ladder, and contract scaling. 3,040 PA-mode winners have survival data.

## PA Survival by Strategy Type

| Strategy    | PA Winners | Avg Survival | Min   | Max   | Winners >50% |
| ----------- | ---------- | ------------ | ----- | ----- | ------------ |
| trend       | 53         | **78.1%**    | 24.6% | 93.7% | 50 (94%)     |
| bb_squeeze  | 205        | **73.9%**    | 10.9% | 100%  | 172 (84%)    |
| grid_scalp  | 115        | **73.3%**    | 22.2% | 97.1% | 108 (94%)    |
| donchian    | 93         | **72.4%**    | 11.3% | 100%  | 74 (80%)     |
| trend_mtf   | 890        | **71.9%**    | 1.5%  | 100%  | 759 (85%)    |
| micro_scalp | 79         | **71.0%**    | 3.2%  | 96.7% | 72 (91%)     |
| keltner     | 35         | **68.6%**    | 18.3% | 97.2% | 29 (83%)     |
| session_mom | 7          | **66.0%**    | 56.3% | 68.8% | 7 (100%)     |
| stoch_pop   | 94         | **64.6%**    | 4.6%  | 98.2% | 70 (74%)     |
| orb         | 1,398      | **63.6%**    | 3.2%  | 100%  | 1,142 (82%)  |
| bb_fade     | 10         | 56.0%        | 38.7% | 80.3% | 7 (70%)      |
| vwap_bands  | 3          | 53.8%        | 41.3% | 70.0% | 2 (67%)      |
| rsi_bounce  | 19         | 48.1%        | 36.5% | 66.7% | 8 (42%)      |
| va          | 38         | **18.0%**    | 3.2%  | 52.9% | 2 (5%)       |

### Key Takeaways

- **Average PA survival across all PA winners: 67.2%**
- Top strategies (trend, bb_squeeze, grid_scalp, donchian) all above 72%
- `orb` is the most common (1,398 winners) with 63.6% — solid but not the best
- **AVOID `va` (value area)** — 18% survival is terrible
- **AVOID `rsi_bounce`** — below 50% threshold

## 100% PA Survival Winners (Updated April 2026)

These strategies survived EVERY backtested PA start date:

| Strategy  | Instrument         | Score  | Updated    |
| --------- | ------------------ | ------ | ---------- |
| donchian  | CL (Crude Oil)     | 88-100 | 2026-04-11 |
| trend_mtf | QM (Micro Crude)   | 87-92  | 2026-04-12 |
| orb       | RTY (Russell 2000) | 98-99  | 2026-04-12 |
| orb       | NQ (Nasdaq)        | 56-98  | 2026-04-11 |

**donchian on CL** has the most 100% survival variants (10+), making it the strongest "proven seed."

## What This Means for EV

### Original assumption (before data):

```
P_pa_survival = 0.15-0.30 (guess)
EV per account = maybe positive, maybe not
```

### With real data:

```
P_pa_survival = 0.67 (average PA winner)
P_pa_survival = 0.72-1.00 (top strategies)

EV (Tradeify, avg PA winner):
  = (0.89 eval × 0.67 PA × $2,000) - $99
  = $1,192 - $99 = +$1,093/account

EV (Tradeify, conservative 50% haircut):
  = (0.45 × 0.33 × $2,000) - $99
  = $297 - $99 = +$198/account

EV (Apex, avg PA winner):
  = (0.89 × 0.67 × $2,000) - $35 - (0.89 × $140)
  = $1,192 - $35 - $125 = +$1,032/account
```

**The thesis is strongly positive at every realistic scenario.**

## How Ralph's PA Simulation Works

The backtester in `engine/src/core/apex.py` simulates the full PA lifecycle:

1. **Account starts** at funded balance (e.g., $50,000)
2. **Safety net** enforced: balance must never drop below start + drawdown + $100
3. **Contract scaling**: starts at half contracts, unlocks full at balance > threshold
4. **Consistency rule**: no single trading day > 50% of total profit since last payout
5. **Payout cycles**: 5 qualifying days ($250+ profit each), then payout at ladder amount
6. **Multiple start dates**: simulates from 90+ different start dates to calculate survival rate

The `score_for_pa()` function = `survival_rate × avg_total_extracted` — it optimizes for BOTH staying alive AND extracting money.

## Caveat: Backtest vs Live

These survival rates are from backtesting. Live trading introduces:

- Slippage (1-3 ticks per entry/exit)
- Copy trade latency (1-2 seconds)
- Missed signals (NinjaTrader data drops, IBKR disconnects)
- Execution jitter (CrossTrade webhook → broker)

A 50% haircut on the backtest numbers is conservative but reasonable for planning. Even then, the math works.

## Recommendations for Strategy Selection

1. **Prefer PA-mode winners** over eval-mode winners for prop farming
2. **Filter: `apex_pass_rate >= 0.70`** (this is PA survival rate for PA-mode winners)
3. **Top strategy types**: donchian, trend, bb_squeeze, grid_scalp, trend_mtf
4. **Avoid**: va, rsi_bounce (below 50% survival)
5. **donchian on CL** is the strongest "proven seed" — deploy first
