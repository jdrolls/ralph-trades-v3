# Prop Firm Comparison (April 2026)

## Cost Comparison — Total Cost to Funded Account

| Firm | Eval (50K) | Eval (100K) | Activation Fee | Total to Funded (50K) | Total to Funded (100K) |
|------|-----------|------------|----------------|----------------------|----------------------|
| **MFFU Core** | $77/mo | N/A | $0 | **$77** | $199/mo (Rapid) |
| **Tradeify** | $99 one-time | $199 one-time | $0 | **$99** | **$199** |
| **Apex (sale)** | ~$35 | ~$40 | $130-160 (Rithmic) / $150-240 (Tradovate) | **$175** | **$260** |
| **Bulenox** | $175/mo | $275/mo | $148 / $248 | **$323** | **$523** |

### Ranking by Total Value (accounting for activation fees)
1. **MFFU Core 50K** — $77 total if you pass quickly. Best if fast eval.
2. **Tradeify 50K** — $99 total, one-time fee (no time pressure). Best overall value.
3. **Apex 50K (sale)** — $35 eval but $140+ activation. Cheapest first shot for experimentation.
4. **Bulenox 50K** — $323+. Phase 3 only when you need Rithmic diversification.

---

## Apex Trader Funding

### Eval Rules (4.0)
- Hit profit target without breaching trailing drawdown
- Zero minimum trading days (can pass in 1 day)
- NO consistency rule during eval
- 30-calendar-day expiration, no resets

| Account | Profit Target | Drawdown | Max Contracts |
|---------|--------------|----------|---------------|
| 25K | $1,500 | $1,000 | 4 |
| 50K | $3,000 | $2,000 | 6 |
| 100K | $6,000 | $3,000 | 8 |
| 150K | $9,000 | $4,000 | 12 |

### PA Rules
- Contract limits LOWER than eval (100K: 8 eval → 6 PA)
- Scaling: start at half contracts, unlock full at balance > start + drawdown + $100
- Safety net: balance must stay above start + drawdown + $100 (PERMANENT)
- Consistency: 50% rule (no single day > 50% of total profit since last payout)
- 5 qualifying trading days per payout ($250+ profit each on 100K)
- Payout ladder: $2K → $4K → $4K → $4K → $5K → $6K (100K account)
- Profit split: 100% first $25K, then 90/10
- Lifetime cap: $18K per 100K account (6 payouts then closure)

### PA Activation Fees
| Account | Rithmic/WealthCharts | Tradovate |
|---------|---------------------|-----------|
| 25K | $130 | $150 |
| 50K | $140 | $160 |
| 100K | $220 | $240 |
| 150K | $260 | $280 |
Alternative: $85/month flat for all sizes (any platform).

### Automation Policy
"Semi-auto" — full automation technically prohibited on PA. With CrossTrade jitter, one strategy, normal hours, and brackets, it looks manual. Gray zone risk during payout review.

### Max Accounts: 20

### Suspended Instruments
GC, SI, MGC, HG, PL, PA (all metals)

---

## Tradeify

### Eval Rules
- One-time purchase (NOT monthly subscription)
- Hit profit target without breaching drawdown
- Growth and Select plans available

| Account | Cost | Profit Target | Drawdown |
|---------|------|--------------|----------|
| Growth 50K | $99 | TBD | TBD |
| Growth 100K | $199 | TBD | TBD |
| Growth 150K | $299 | TBD | TBD |

### PA / Funded Rules
- $0 activation fee
- 90/10 profit split (flat across all sizes)
- Daily payouts available
- No monthly fees after funded

### Automation Policy
Allows bots with ownership proof. More permissive than Apex.

### Max Funded Accounts: 5

---

## My Funded Futures (MFFU)

### Eval Rules
- Monthly subscription (cancels when you pass)
- Core, Rapid, and Pro tiers with different rules

| Plan | Size | Monthly Cost | Notes |
|------|------|-------------|-------|
| Core | 50K | $77 | Cheapest entry point |
| Rapid | 50K | $129 | Faster rules |
| Rapid | 100K | $199 | |
| Pro | 100K | $349 | |

### PA / Funded Rules
- $0 activation fee
- 100% of first $10K profits, then 80/20 (Core) or 90/10 (Rapid)
- Pro has $100K cumulative payout cap
- 200 trades/day cap
- No monthly fees after funded

### Automation Policy
**Explicitly allows algo trading since July 2025.** Safest firm for automated strategies. 4.9 Trustpilot rating.

### Max Accounts: Not hard-capped (practical limit 5-10)

---

## Bulenox

### Eval Rules
- Monthly subscription
- Frequent promo codes (50-80% off)

| Account | Monthly Cost | Notes |
|---------|-------------|-------|
| 25K | $145 | |
| 50K | $175 | |
| 100K | $275 | |

### PA / Funded Rules
- Activation fees: $143 (25K), $148 (50K), $248 (100K), $498 (150K)
- 100% of first $10K profits, then 90/10
- Weekly payouts (Wednesdays)
- Minimum 10 trading days before first withdrawal
- 40% consistency rule (no single day > 40% of total profit) — STRICTER than Apex
- No monthly fees after funded

### Automation Policy
**Most permissive on algo/bots.** No consistency rule during eval.

### Max Master Accounts: 11
### Platform: Rithmic + Tradovate (Rithmic recommended for data separation from Apex)

---

## Firms to AVOID

| Firm | Reason |
|------|--------|
| TopStep | VPS banned, dropped Tradovate |
| Earn2Trade | All copiers forbidden |
| Take Profit Trader | All automation banned |
| TradeDay | Bots prohibited |

---

## Platform Diversification Strategy

```
Tradovate-based:  Apex + Tradeify + MFFU
Rithmic-based:    Bulenox (Phase 3)
```

Using both platforms provides data-source-level separation. If Tradovate/NinjaTrader (Kraken) ever shares data across firms, your Rithmic accounts have a completely different data trail.
