# Payout Flywheel Policy

**Created:** 2026-04-23
**Origin:** Analysis of Power Trading Group video (Kyle / b_GY_M7oqKM), adapted for Ralph's algorithmic context. See `~/.claude/MEMORY/WORK/20260423-150000_prop-farm-flywheel-plan/PRD.md` for full derivation.

---

## The Principle

**Withdraw every eligible dollar above the firm's safety-net buffer, the instant you're eligible. Never accumulate a cushion in a prop account.**

Prop accounts are disposable signal-amplifiers, not balances to protect. Every dollar left above the withdrawal trigger is firm-insolvency risk + rule-change risk + drawdown-swing risk that the trader does not need to bear. The edge is the strategy; the prop account is just capital leverage. Extract relentlessly.

This policy converts that principle into per-firm mechanics.

---

## Why we're doing this

Three problems the flywheel solves:

1. **Drawdown protection** — Any balance above the trailing-DD floor is one bad day away from reverting. Withdrawing locks in profit that trailing-DD can no longer erase.
2. **Firm-insolvency hedging** — 80–100 prop firms shut down between Feb 2024 and late 2025 (the "Great Prop Firm Shakeout"). Cash in your bank is not exposed to that risk.
3. **Rule-change hedging** — Firms change rules monthly (Apex 4.0, Topstep TopstepX migration, Tradeify 1% buffer rule Nov 2025). Rules announced today can retroactively affect balance sitting in an account; cash extracted yesterday can't.

---

## Per-Firm Policy

### 🔴 Apex 4.0 (50K PA, EOD trailing)

| Field | Value |
|-------|-------|
| **Trigger** | 5 qualifying days ($250+/day EOD), strict 50% consistency, and enough balance for at least the $500 minimum payout (50K: $52,600) |
| **Action** | Request payout for cap amount every eligible cycle |
| **Ladder (EOD)** | $1,500 → $1,500 → $2,000 → $2,500 → $2,500 → $3,000 |
| **Safety-net balance / locked liquidation floor** | $52,100 / $50,100 (the separate $52,600 minimum request balance includes the $500 minimum payout) |
| **Lifetime cap** | **6 payouts = $13,000 = account permanent closure** |
| **Processing** | 5–11 business days (Deel → bank) |

**Critical Apex-only rule:** After payout #6 the account closes. Any replacement
purchase remains a manual owner decision; model its then-current evaluation and
activation fees as a separate attempt outlay rather than silently charging or
purchasing one.

**Apex automation gray-zone mitigation:**
- Do NOT scale up contract size just because balance permits.
- Keep per-trade size consistent with strategy's backtested norm.
- Do NOT trade outside RTH even if rules technically allow it.
- These reduce the pattern-match risk during Deel review.

### 🟢 Tradeify Select (50K Select Flex policy)

| Field | Value |
|-------|-------|
| **Trigger** | 5 qualifying days ($100+/day) AND balance ≥ $53,000 |
| **Action** | Request payout immediately |
| **First payout** | 100% up to $1,250 |
| **Subsequent** | 90/10 split (90% to trader) |
| **DD floor (pre-payout)** | $48,000 (trailing $2K EOD) |
| **DD floor (post first payout)** | **Locks at $48,100** (starting balance + $100) |
| **1% buffer rule (Nov 2025)** | Must reach and hold $500 above trailing DD (= $48,500 floor) before first payout |
| **Processing** | Typically ~60 minutes |

**Why Flex not Daily:** Daily policy caps at $1,000/day on 50K (2× daily profit). Flex's $1,250 first-payout / 90/10 ongoing with 5-day cadence yields better economics for Ralph's variance profile. Revisit if strategy consistency improves enough to favor daily caps.

**Tradeify NO lifetime cap** — unlimited payouts. Max accounts per household = 5 funded across all product families.

### 🟡 MFFU Flex (50K, 80/20 split)

| Field | Value |
|-------|-------|
| **Trigger** | 5 qualifying days ($150+/day) AND $500 profit since last payout |
| **Action** | Request payout for cap amount |
| **Split** | 80/20 (80% to trader) from dollar one |
| **Per-cycle cap** | 50% of profit, max $5,000 |
| **Min payout** | $250 |
| **DD (pre-payout)** | $2K EOD trailing ($48,000 floor) |
| **DD (post first payout)** | **Locks at $100 below starting balance** (static) |
| **Activation** | $0 |
| **Max accounts** | ~10 (no hard cap documented) |

**Critical caveat — Flex vs Rapid decision:**
- **Flex (current, $107/mo):** EOD funded DD — intraday dips recover if close is positive. Safer for ORB-style strategies.
- **Rapid ($157/mo, $126 with 20% discount):** RealTime funded DD tracks intraday HWM tick-by-tick — peaky-winner strategies can blow mid-day even with positive close. Daily payouts + 90/10 split.
- **Current default: stay on Flex. Experiment with Rapid on ONE account AFTER first Flex payout** — baseline must be verified before testing the harder DD mode.

### 🟢 Lucid Flex (50K, fastest processing)

| Field | Value |
|-------|-------|
| **Trigger** | 5 qualifying days ($150+/day) — no fixed wait between cycles |
| **Action** | Request payout immediately; next cycle starts same day funds clear |
| **First payout** | 50% of balance, capped $2,000 |
| **Subsequent** | 90/10 split (90% to trader) |
| **DD (pre-payout)** | $2K EOD trailing |
| **DD (post trigger)** | **Locks at Initial+$100, never moves again** |
| **Daily loss limit** | **NONE** (LucidFlex USP) |
| **Processing** | **~15 minutes** (fastest in industry) |
| **Max accounts** | 10 evaluations + 5 funded + 1 LucidLive per household (independent) |
| **After 6 payouts** | Transfers to LucidLive with $5,000 max transfer |

**Why Lucid is the flywheel's fastest node:** 15-min processing means "withdraw → re-deploy capital same day" is genuinely real (vs. Apex's 5-11 day Deel lag). Weight Lucid's payout velocity heavily when allocating new accounts, even accounting for firm age (15 months).

**Hard prohibition:** NO hedging across accounts. First offense = day reset, repeat = permanent ban. This is auto-detected. Run strategies on non-correlated instruments when adding Lucid accounts.

---

## Universal Rules

1. **No exceptions to the withdraw-on-trigger rule.** Even if the strategy is running hot, even if you "feel" the next day will be bigger. Emotion = leakage.
2. **Never build a cushion beyond what the firm requires.** Every dollar above the safety-net floor is not profit — it's unbooked risk.
3. **Request same day you're eligible.** Do not batch payout requests. Clock starts on request, not on eligibility.
4. **Track processing time per firm.** If any firm exceeds 2× the documented processing time, that firm enters "pending-verification" status (see `09-FIRM-VERIFICATION-GATE.md`).

---

## Per-Firm Withdrawal-Trigger Quick Reference

```
┌──────────┬──────────────────────────────┬───────────────┬──────────────┐
│ Firm     │ Trigger                      │ Processing    │ Lifetime cap │
├──────────┼──────────────────────────────┼───────────────┼──────────────┤
│ Apex     │ 5 × $250 days + request ≥$500│ 5-11 bus days │ 6 payouts    │
│ Tradeify │ 5 × $150 days + 50% total P&L│ 24–48 hours   │ NONE         │
│ MFFU     │ 5 qual days + $500 since pay │ Hours-days    │ NONE         │
│ Lucid    │ 5 qual days                  │ ~15 minutes   │ 6→LucidLive  │
└──────────┴──────────────────────────────┴───────────────┴──────────────┘
```

---

## Anti-Criteria (what the flywheel must NOT become)

- ❌ **Not a "target this many accounts" goal.** Number of accounts is a consequence, not a target.
- ❌ **Not a justification for size increase.** Don't increase contract multiplier because balance "can handle it."
- ❌ **Not a reason to take payouts that violate firm rules.** 5-qualifying-day rule is real; don't game it.
- ❌ **Not a substitute for strategy validation.** Flywheel amplifies a working edge; it does not create one.

---

## Implementation

**Tracking:** `prop_farm_payouts` table in `ralph-trades-v3` DB tracks actual payouts. Dashboard `/prop-farm` page shows ledger. Any account exceeding 2× typical processing time triggers investigation.

**Automation:** Payout requests themselves are manual (firms' dashboards don't expose automation APIs for this). Create a daily "flywheel check" cron that emails a list of eligible accounts at 16:30 ET (after session close) so Jonathan can submit requests during evening review.
