# Prop Farming Plan v1.0

## Guiding Principles

1. **Expected value over win rate** — A 15% end-to-end success rate is profitable if cost-per-shot is low enough. With real data showing ~60% end-to-end, it's strongly positive.
2. **Validate in parallel** — Run PA survival analysis on existing strategies while starting first purchases.
3. **Dynamic reinvestment** — 90/10 reinvest/save at $2K, tapering to 50/50 at $15K+.
4. **One instrument per firm** — Eliminates directional conflict risk entirely.
5. **Staggered starts** — Never start two accounts on the same day.
6. **The monoculture hedge** — Accept that Ralph is a single point of failure; mitigate via strategy diversity and instrument diversity.

---

## Phase 1: SEED (Weeks 1-4) — Budget: $800 of $2,000

**Goal:** Maximum shot count at minimum cost. Validate eval pass rate with real accounts.

### What to Buy
- 3-4 accounts per week, alternating between:
  - **Apex 50K on sale** ($35 eval) — cheapest first shot, even with $140 activation later
  - **Tradeify 50K** ($99 one-time, $0 activation) — best total value for accounts likely to pass
- Reserve $1,200 for activation fees + Phase 2

### Strategy Selection
- Pull Ralph leaderboard → PA-mode winners with `apex_pass_rate >= 0.70`
- **Prioritize speed to payout** — a 90% pass rate in 4-5 days beats 100% in 60 days. Ralph's `score_for_eval()` already weights this (pass_rate × 80 + speed bonus up to 20). Use `apex_potential_score` as the primary sort.
- Fresh score updated within 14 days
- Different instrument per account at the same firm
- Top candidates from current data: donchian/CL (100% survival), trend_mtf/QM (100%), orb/RTY (100%), orb/NQ (100%)

### Stagger Schedule
- Buying 2/week: Start Monday + Wednesday
- Buying 3/week: Start Monday + Wednesday + Friday
- Never two on the same day

### Week 4 Checkpoint
- 8-12 accounts deployed, ~$320-400 spent
- First eval results coming in
- Compare actual pass rates to backtested rates

### Capital Math
- 8 Apex + 4 Tradeify = $676 spent
- Reserve $1,324 for activations ($140 each, expect 6-8 passes = $840-1,120)
- $2,000 gives comfortable runway for both evals AND activations in Phase 1
- **Decision point:** If activations exhaust reserve, that's a good problem — it means strategies are passing.

### Sim Account Naming Convention
Forward-test accounts on Ralph keep the `SimRalph-N` naming. Accounts being copy-traded to real prop firm accounts use a new convention:
- `SimCT-Apex-1`, `SimCT-Apex-2`, ... (copy-trade to Apex)
- `SimCT-Tradeify-1`, `SimCT-Tradeify-2`, ...
- `SimCT-MFFU-1`, `SimCT-MFFU-2`, ...
- `SimCT-Bulenox-1`, `SimCT-Bulenox-2`, ...

This makes it immediately visible in NinjaTrader and the Ralph dashboard which strategies are forward-testing vs. live against real prop firm money. The `CT-` prefix means "this account's trades are being copied to a real firm."

---

## Phase 2: GERMINATE (Weeks 5-8) — Budget: Remaining capital + first payouts

**Goal:** First payout achieved. Begin diversification.

### Actions
- Activate PAs for accounts that pass eval (budget ~$140 each at Apex, $0 at Tradeify)
- Add **MFFU** once first payout arrives — algo-explicit policy is safest for scaling
- Continue 2-3 accounts/week using 90% of any payouts received
- If a strategy blows 2+ accounts, demote it. If a strategy passes 3+ evals, promote to "proven seed"

### Week 8 Critical Decision
- If eval pass rate < 25% OR PA survival rate < 10%: **PAUSE.** Analyze. Adjust strategies.
- If eval pass rate matches backtest (~50-89%): continue scaling

---

## Phase 3: GROW (Weeks 9-16) — Budget: Self-funding from payouts

**Goal:** Flywheel spinning. 15-25 active accounts across 3 firms.

### Firm Diversification
- **Apex:** ES/MES, NQ/MNQ, YM/MYM (index futures)
- **Tradeify:** CL/QM, NG (energy)
- **MFFU:** RTY/M2K, ZB/ZN (small cap + bonds)

### Dynamic Reinvestment
- Move to 75/25 reinvest/save once total capital > $3,000
- Move to 60/40 at $5,000

### Max Accounts Per Firm
- Apex: 20 (their hard limit)
- Tradeify: 5 funded (their limit)
- MFFU: 5-10 (practical limit)

---

## Phase 4: HARVEST (Weeks 17+) — Ongoing

**Goal:** Consistent monthly income. Optimize, don't expand.

- Move to 50/50 reinvest/save at $15K+ capital
- Retire strategies that fail 3+ PA accounts
- Graduate "proven seeds" to higher-tier accounts (50K → 100K)
- Add Bulenox if Rithmic platform diversification desired
- Track lifetime value per strategy

---

## Dynamic Reinvestment Schedule

| Capital Level | Reinvest | Save | Reasoning |
|--------------|----------|------|-----------|
| $0 - $2,000 | 90% | 10% | Survival mode — need shot count |
| $2,000 - $5,000 | 75% | 25% | Self-funding confirmed — start buffer |
| $5,000 - $15,000 | 60% | 40% | Flywheel spinning — can harvest |
| $15,000+ | 50% | 50% | Target ratio — sustainable at scale |

---

## Weekly Decision Checklist (Every Saturday)

```
PROP FARM WEEKLY REVIEW
=======================================

1. PORTFOLIO STATUS
   [ ] Total accounts: ___ (eval: ___, PA: ___, blown: ___)
   [ ] Total invested: $___
   [ ] Total payouts received: $___
   [ ] Net P&L: $___
   [ ] Accounts by firm: Apex ___ | Tradeify ___ | MFFU ___

2. STRATEGY REVIEW
   [ ] Pull Ralph leaderboard (sort by fresh_score_at)
   [ ] Filter: PA-mode, apex_pass_rate >= 0.70, updated within 14 days
   [ ] Check consistency profile (many small wins preferred)
   [ ] Note top 3 candidates for new accounts

3. PURCHASE DECISION
   [ ] Budget this week: $___ (based on dynamic split)
   [ ] Which firm(s)? (check instrument availability, avoid duplication)
   [ ] Which strategy(ies)? (top candidates from step 2)
   [ ] Which instrument(s)? (one per firm, no directional conflict)
   [ ] Start dates assigned (staggered across Mon/Wed/Fri)

4. ACCOUNT HEALTH
   [ ] Any accounts approaching drawdown limit?
   [ ] Any accounts eligible for PA activation? (budget the $140 fee)
   [ ] Any accounts eligible for payout? (submit request immediately)
   [ ] Any strategies to retire? (3+ failures = demote)
   [ ] Any NinjaTrader data subscription issues?

5. RECORD
   [ ] Log all decisions in prop farm dashboard
   [ ] Update P&L tracking
   [ ] Note lessons learned this week
```

---

## Strategy Selection Framework (6 Steps)

When picking a Ralph winner for a new prop farm account:

1. **Recency** — `fresh_score_at` within 14 days
2. **PA survival rate** — `apex_pass_rate >= 0.70` on PA-mode winners
3. **Speed to payout** — Sort by `apex_potential_score` which combines pass rate AND speed. A 90% pass rate in 5 days >> 100% in 60 days. Ralph's scoring already weights this.
4. **Consistency filter** — Prefer strategies where no single backtested day > 30% of total profit
5. **Instrument match** — Must be an instrument you haven't already placed at this firm
6. **Account size match** — Strategy's contract size must fit the account's eval/PA limits
7. **Type diversification** — Don't stack 5 `orb` strategies; spread across strategy types

### Current Top Candidates (April 2026)

| Strategy | Instrument | PA Survival | Score | Notes |
|----------|-----------|-------------|-------|-------|
| donchian | CL | 100% | 96-100 | Multiple 100% survival variants |
| trend_mtf | QM | 100% | 87-92 | Micro crude, good for smaller accounts |
| orb | RTY | 100% | 98-99 | Russell 2000, uncorrelated with NQ/ES |
| orb | NQ | 100% | 56-98 | High score variance, pick carefully |
| bb_squeeze | YM | 94% | 94 | Dow, different from NQ/ES |
| trend | various | 78% avg | varies | Good diversity, solid survival |

### Active Deployments (Week 1)

| Account | Firm | Strategy | Instrument | Status | Start Date |
|---------|------|----------|-----------|--------|------------|
| PA-APEX-257369-09 | Apex | Golden Eagle (trend_mtf) | ES/MES | PA Active | Apr 1 |
| PA-APEX-257369-08 | Apex | Golden Eagle (trend_mtf) | ES/MES | PA Active | Mar 26 |
| TDFYSL50386091176 | Tradeify | Spirit Ninja (orb) | RTY | Eval | Apr 14 (Mon) |
| TBD | Tradeify | Cosmic Dragon (orb) | YM | Pending purchase | Apr 16 (Wed) |

---

## Copy Trade Architecture

```
Ralph Engine (VPS)
    |
    v
CrossTrade Webhook --> NinjaTrader (VPS)
                          |
                          +-- SimRalph-1 (Apex PA copy target)
                          +-- [Apex Eval Acct] via NinjaTrader Copy Trader
                          +-- [Tradeify Acct] via NinjaTrader Copy Trader
                          +-- [MFFU Acct] via NinjaTrader Copy Trader
                          +-- ... up to ~15-20 before degradation
```

**Key constraints:**
- Each prop firm account needs its own NinjaTrader connection
- NinjaTrader sim accounts need open Market Analyzer for each instrument
- Performance degrades at 15-20 connections → plan second NinjaTrader instance at that point
- Rithmic-based firms (Bulenox) need separate data feed config from Tradovate-based

---

## What Success Looks Like

| Metric | Week 4 | Week 8 | Week 16 | Week 26 |
|--------|--------|--------|---------|---------|
| Accounts deployed | 12-16 | 24-32 | 40-50 | 60+ |
| Active PAs | 2-4 | 6-12 | 15-25 | 25-35 |
| Total invested | $800 | $1,600 | Self-funding | Self-funding |
| Total payouts | $0 | $4K-8K | $12K-24K | $30K-60K |
| Net P&L | -$800 | +$2K-6K | +$10K-22K | +$28K-58K |
| Savings account | $0 | $200-600 | $3K-8K | $12K-24K |
| Firms active | 2 | 2-3 | 3 | 3-4 |
