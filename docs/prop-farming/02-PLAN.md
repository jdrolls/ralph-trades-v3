# Prop Farming Plan v1.1

**Revised:** 2026-04-23 — Added flywheel policy reference, firm list update, Topstep/TPT/TradeDay/E2T exclusion memo.

## Guiding Principles

1. **Expected value over win rate** — A 15% end-to-end success rate is profitable if cost-per-shot is low enough. With real data showing ~60% end-to-end, it's strongly positive.
2. **Validate in parallel** — Run PA survival analysis on existing strategies while starting first purchases.
3. **Dynamic reinvestment** — 90/10 reinvest/save at $1K, tapering to 50/50 at $15K+.
4. **One instrument-class per firm per strategy** — Don't stack NQ + ES + RTY + YM at same firm; mix classes (one index, one energy, one bond, one FX) to eliminate hedge-detection risk regardless of direction divergence.
5. **Staggered starts** — Never start two accounts on the same day, same strategy, same firm (see 2026-04-16 dual-blow incident).
6. **The monoculture hedge** — Accept that Ralph is a single point of failure; mitigate via strategy diversity and instrument diversity.
7. **Flywheel withdrawals** — Every eligible dollar above the firm's safety-net floor gets withdrawn on first eligibility. See [08-FLYWHEEL-POLICY.md](08-FLYWHEEL-POLICY.md).
8. **Firm verification gate** — No firm is trusted until $500+ has hit the bank from that firm. See [09-FIRM-VERIFICATION-GATE.md](09-FIRM-VERIFICATION-GATE.md).

## Active Firms (2026-04-23)

- ✅ **Apex** — 3 accounts (2 blown, 1 replacement eval). EOD trailing on new eval.
- ✅ **Tradeify** — 2 Select accounts in eval.
- ✅ **MFFU** — 1 Flex account in eval.
- ✅ **Lucid** — 1 LucidFlex v2 account in eval.

Next firm to add: Bulenox (Rithmic platform diversification) — only after 2+ of current firms verify.

## Excluded Firms (Algo-incompatible — verified 2026-04-23)

Full per-firm research with exact-quote evidence in [10-FIRM-EXPANSION-RESEARCH.md](10-FIRM-EXPANSION-RESEARCH.md).

| Firm | Reason | Source |
|------|--------|--------|
| **Topstep** | VPS/VPN/remote servers prohibited (Ralph runs on VPS); TopstepX-only for new accounts | help.topstep.com — verified 2026-04-23 |
| **Topstep Futures** | Same firm as Topstep (confirmed); same exclusion | help.topstep.com — verified 2026-04-23 |
| **Take Profit Trader** | Homepage: "No trading bots" (explicit on 50K rules card) | takeprofittrader.com — verified 2026-04-23 |
| **Alpha Futures** | "AI, bots, and other automated trading mechanisms strictly prohibited across all account types" | help.alpha-futures.com — verified 2026-04-23 |
| **E8 Markets** | "Automation isn't allowed on E8's futures model" | 2026 third-party reviews (site was Cloudflare-gated) |
| **FundedNext** | Firm terms: "Using automated trading bots, artificial intelligence...is not allowed" | fundednext.com/futures-challenge-terms — verified 2026-04-23 |
| **Hola Prime** (Kyle's "Ola Prime") | Tradovate + NinjaTrader both "Coming Soon" (not live); futures EA policy contradictory | holaprime.com — verified 2026-04-23 |
| **Funded-C** | No verifiable online presence (13 domain variants tested) | DNS/WHOIS negative across variants |
| **Earn2Trade** | All copiers forbidden | docs/prop-farming/03-FIRM-COMPARISON.md |

**Conditional firms (viable but gated — see doc 10 for full dossier):**
- **Trade Day** — own-built algos OK, but "We do not make platform APIs available" → CrossTrade→NT→Tradovate bridge requires written approval from TradeDay support before purchase
- **Blue Guardian** — same TradeDay infrastructure; inherits Trade Day approval/rejection status; $55 eval is cheapest in set
- **Goat Funded Futures** — EAs explicitly permitted, 30% funded consistency rule, 2×/month payout windows; Phase 3+
- **Bulenox** — Rithmic only (NOT Tradovate — our existing firm_configs.py is wrong); algos require management approval

**SCALE-TO candidate (verified algo-friendly):**
- **BluSky Premium 50K** — first green-light from today's research; algos explicitly welcomed; daily payouts from real brokerage; 90/10 split; $160/mo ($80 promo); next firm to add after verification gate opens.

These are hard excludes regardless of reputation, promo pricing, or community endorsement. Do not revisit without a material policy change from the firm.

---

## Phase 1: SEED (Weeks 1-4) — Budget: $400 of $1,000

**Goal:** Maximum shot count at minimum cost. Validate eval pass rate with real accounts.

### What to Buy

- 2-3 accounts per week, alternating between:
  - **Apex 50K on sale** ($35 eval) — cheapest first shot, even with $140 activation later
  - **Tradeify 50K** ($99 one-time, $0 activation) — best total value for accounts likely to pass
- Reserve $600 for activation fees + Phase 2

### Strategy Selection

- Pull Ralph leaderboard → PA-mode winners with `apex_pass_rate >= 0.70`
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

- 6 Apex + 2 Tradeify = $408 spent
- Reserve $592 for activations ($140 each, expect 4-5 passes = $560-700)
- **Decision point:** If you need more activation capital than reserve, that's a good problem — it means strategies are passing. Consider adding personal capital at this point specifically for activations.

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

| Capital Level    | Reinvest | Save | Reasoning                             |
| ---------------- | -------- | ---- | ------------------------------------- |
| $0 - $2,000      | 90%      | 10%  | Survival mode — need shot count       |
| $2,000 - $5,000  | 75%      | 25%  | Self-funding confirmed — start buffer |
| $5,000 - $15,000 | 60%      | 40%  | Flywheel spinning — can harvest       |
| $15,000+         | 50%      | 50%  | Target ratio — sustainable at scale   |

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
3. **Consistency filter** — Prefer strategies where no single backtested day > 30% of total profit
4. **Instrument match** — Must be an instrument you haven't already placed at this firm
5. **Account size match** — Strategy's contract size must fit the account's eval/PA limits
6. **Type diversification** — Don't stack 5 `orb` strategies; spread across strategy types

### Current Top Candidates (April 2026)

| Strategy   | Instrument | PA Survival | Score  | Notes                                  |
| ---------- | ---------- | ----------- | ------ | -------------------------------------- |
| donchian   | CL         | 100%        | 96-100 | Multiple 100% survival variants        |
| trend_mtf  | QM         | 100%        | 87-92  | Micro crude, good for smaller accounts |
| orb        | RTY        | 100%        | 98-99  | Russell 2000, uncorrelated with NQ/ES  |
| orb        | NQ         | 100%        | 56-98  | High score variance, pick carefully    |
| bb_squeeze | YM         | 94%         | 94     | Dow, different from NQ/ES              |
| trend      | various    | 78% avg     | varies | Good diversity, solid survival         |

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

| Metric            | Week 4 | Week 8   | Week 16      | Week 26      |
| ----------------- | ------ | -------- | ------------ | ------------ |
| Accounts deployed | 8-12   | 16-24    | 30-40        | 50+          |
| Active PAs        | 0-2    | 4-8      | 10-20        | 20-30        |
| Total invested    | $400   | $800     | Self-funding | Self-funding |
| Total payouts     | $0     | $2K-4K   | $8K-16K      | $20K-40K     |
| Net P&L           | -$400  | +$1K-3K  | +$6K-14K     | +$18K-38K    |
| Savings account   | $0     | $100-400 | $2K-6K       | $8K-18K      |
| Firms active      | 2      | 2-3      | 3            | 3-4          |
