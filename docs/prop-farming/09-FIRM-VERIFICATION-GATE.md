# Firm Verification Gate

**Created:** 2026-04-23
**Purpose:** Binary criterion for trusting a prop firm with scaled capital allocation.

---

## The Gate

A firm is **VERIFIED** when and only when: **real funds ≥ $500 have hit Jonathan's personal bank account from that firm's payout process.**

Not verified by:
- ❌ Trustpilot score
- ❌ Industry awards
- ❌ YouTube influencer endorsements
- ❌ The firm confirming your payout request was approved
- ❌ The firm's Deel/payout-processor confirming disbursement
- ❌ Seeing "payout processed" in the firm's dashboard
- ❌ Other traders' payout-proof screenshots
- ❌ Anyone else's testimony

Verification requires **funds in Jonathan's bank, confirmed by Jonathan's bank.** No substitutes.

The reason: every step before "funds in Jonathan's bank" is reversible by the firm, by Deel, by sanctions, by KYC holds, or by plain firm insolvency. Only the irrevocable step counts.

---

## Why $500 minimum

$500 is a low-enough threshold to hit without extraordinary profit on a 50K account (Apex ladder first payout is $1,500; Tradeify first is up to $1,250; Lucid first is up to $2,000; MFFU min payout is $250). Below $500, a successful withdrawal could be a promotional/goodwill disbursement rather than a production payout flow working end-to-end.

---

## Verification Status Table

*Ground truth: as of 2026-04-23 — updated on each payout receipt.*

| Firm | Status | Last Payout | Total Payouts Received | Notes |
|------|--------|-------------|------------------------|-------|
| **Apex** | UNVERIFIED | — | $0 | 2 PAs blown 2026-04-16 (Golden Eagle); 1 replacement eval in progress |
| **Tradeify** | UNVERIFIED | — | $0 | 2 Select evals in progress (Electric Avenger RTY + Electric Hawk MNQ) |
| **MFFU** | UNVERIFIED | — | $0 | 1 Flex eval in progress (Golden Eagle MNQ) |
| **Lucid** | UNVERIFIED | — | $0 | 1 LucidFlex eval in progress (Ghost Warrior MES) |

**Until a firm is VERIFIED, the ceiling is:**
- Maximum 2 accounts at that firm (not 1 — 1 account is coincidence, 2 validates the infrastructure works in parallel)
- Maximum 2 strategies running through that firm's copy-trade lane
- Do NOT add a 5th firm until ≥ 2 of the current 4 are verified

---

## Once Verified

Upgrade a firm's status from UNVERIFIED → VERIFIED in the table above, then:
- Remove the 2-account cap
- Proceed per `02-PLAN.md` scaling rules (accounts per firm limited only by firm's own cap)
- First round of post-verification additions: 1 account increment per verified firm per week
- Track additional payouts — if processing time exceeds 2× documented norm for 2 consecutive payouts, revert to UNVERIFIED pending investigation

---

## Re-Verification Triggers

A VERIFIED firm reverts to UNVERIFIED if ANY of:

- **Processing delay:** 2 consecutive payouts take > 2× the documented processing time
- **Policy change:** firm changes automation / copy-trade / payout / drawdown rules in a way that affects Ralph — requires re-validation under new rules
- **Platform change:** firm forces migration to a new platform (e.g., TopstepX migration precedent) — revalidate Tradovate/NinjaTrader support
- **Regulatory:** CFTC/FCA/ASIC enforcement action against the firm — halt new account purchases pending resolution
- **Acquisition/ownership change:** firm sold or merged — re-evaluate like a new firm

When a firm reverts to UNVERIFIED:
- Existing accounts continue operating (do not close prematurely — sunk costs)
- No new accounts at that firm until re-verification
- Withdraw aggressively from existing accounts while conditions hold (the flywheel is now a retreat protocol)

---

## One Reminder

Verification is a *capital-deployment gate*, not a *trust gate*. Even after verification, never hold more cash in a firm's account than the flywheel policy says you should. Verified firms still go bankrupt.
