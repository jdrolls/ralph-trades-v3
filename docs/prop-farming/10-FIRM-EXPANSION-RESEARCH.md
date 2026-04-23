# Firm Expansion Research (Iteration 2)

**Created:** 2026-04-23 (post-trading)
**Source:** Power Trading Group video (Kyle / b_GY_M7oqKM) mentioned 12 prop firms beyond our current 4. This doc verifies each against the firm's own website.
**Methodology:** 12 parallel BrowserAgent sessions navigating directly to each firm's site/help center. Third-party reviews used only for cross-checking, never as primary source.

---

## Fit-for-Ralph Verdict Key

- ✅ **SCALE-TO** — passes all exclusion tripwires, algo permitted, Tradovate/NinjaTrader supported, reputable
- ⚠️ **CONDITIONAL** — viable but has one friction point (new firm, approval-gated algos, Rithmic-only, etc.)
- ❌ **EXCLUDED** — auto-fails a tripwire (algo prohibited, no platform fit, no web presence, etc.)

## Summary Table (live — updates as agents report)

| Firm | Verdict | Algo Policy | Platforms | 50K Cost | Payout Cadence | Key Note |
|------|---------|-------------|-----------|----------|----------------|----------|
| **Take Profit Trader** | ❌ EXCLUDED | "No trading bots" (homepage) | Tradovate, NT, Rithmic | $170/mo + $130 | Day one | Explicit bot ban on product page |
| **Alpha Futures** | ❌ EXCLUDED | "AI, bots, other automated trading mechanisms strictly prohibited" | Tradovate, NT | $79–$139/mo + $149 | 14-day or weekly | Hard exclusion — manual-only |
| **Goat Funded Futures** | ⚠️ CONDITIONAL | EAs permitted explicitly | Tradovate, NT (Rithmic unconfirmed) | $59 promo ($124 normal) | Twice/month (5-8, 20-23) | 30% funded consistency; strong algo-friendly green flag |
| **Bulenox** | ⚠️ CONDITIONAL | Permitted with management approval | Rithmic, NT (**NOT Tradovate**) | $125-$175/mo + $148 | Weekly (Wed) | 8 code deltas found; Tradovate assumption was wrong |
| **Funded-C** | ❌ EXCLUDED | Unknown | Unknown | Unknown | Unknown | No resolvable web presence |
| **E8 Markets** | ❌ EXCLUDED | "Automation isn't allowed on E8's futures model" | Tradovate | Unknown (40% promo codes exist) | On-demand after 5 profitable days | Futures product exists but bans automation |
| **Topstep** | ❌ EXCLUDED | Bots allowed, **VPS prohibited** | TopstepX (primary), Tradovate paused | $49-$109/mo + $0-$149 | 5 win days | VPS ban kills it for Ralph |
| **BluSky** | ✅ **SCALE-TO** | "Automated trading with bots are allowed" | Tradovate, NT, Rithmic | $160/mo ($80 promo) / $0 act | **Daily (Mon-Fri)** | First green-light. Real brokerage eval path, 90/10 |
| **Trade Day** | ⚠️ CONDITIONAL | Own algos OK, 3rd-party bots banned, no direct API | Tradovate, NT (no Rithmic) | $122.50-$175/mo + $0 act | Day 1 post-eval | CrossTrade bridge needs verification |
| **Hola Prime** (Kyle's "Ola Prime") | ❌ DEFER | Contradictory — futures table says "EAs Not Allowed" | Tradovate+NT both **Coming Soon** | ~$149 eval / $348+ S2F | On-demand (1-hr) | Tradovate not live yet; revisit when platforms go live |
| **Blue Guardian** | ⚠️ CONDITIONAL | Same as Trade Day (TradeDay powers BG Futures) | Tradovate only (no NT direct) | **$55 one-time** + $0 act | 5 qual days | Cheapest eval; 100% first $15K split; tied to Trade Day approval |
| **FundedNext** | ❌ EXCLUDED | "Using automated trading bots, artificial intelligence...is not allowed" | Tradovate (claimed) | Rapid $200 / Legacy $150 / Bolt $70 | — | Firm's OWN terms ban automation — 3rd-party reviews were wrong |
| **FundedNext** | ⏳ PENDING | — | — | — | — | Agent in flight |
| **Blue Guardian** | ⏳ PENDING | — | — | — | — | Agent in flight |
| **Ola Prime** | ⏳ PENDING | — | — | — | — | Agent in flight |

---

## Full Dossiers

### ❌ Take Profit Trader — EXCLUDED

**Product Lineup:** 25K ($150/mo), 50K ($170/mo), 75K ($245/mo), 100K ($330/mo), 150K ($360/mo). PRO upgrade one-time $130. PRO+ for live.

**50K Rules:**
- Eval: $170/mo (subscription, up to 10 passed tests per 30-day rolling window)
- Activation: $130 one-time (PRO)
- Profit target: $3,000
- DD: $2,000 EOD trailing in Test; **$2,000 INTRADAY** trailing on PRO
- DLL: $1,100 (eval only)
- Consistency: Yes on eval; None on PRO/PRO+
- Payout: Day one, no waiting, automated via Plaid/PayPal/Wise, ~1 business day
- Split: 80/20 PRO; 90/10 PRO+
- Max accounts: 5 active PRO, 10 activations per 30-day rolling
- Min qualifying days: 5 to reach PRO

**Automation Policy:**
> "No trading bots"
> Source: https://takeprofittrader.com (50K account rules card, homepage)

**Platform Support:** Tradovate ✓, NinjaTrader ✓, Rithmic ✓

**Fit for Ralph:** ❌ — Homepage product card explicitly prohibits bots. Despite fast payouts and strong platform support, this is a hard disqualifier. Do not apply.

**Sources:** takeprofittrader.com, takeprofittrader.com/terms

---

### ❌ Alpha Futures — EXCLUDED

**Product Lineup:** Standard (sim-funded eval), Advanced, Zero (no activation). Account sizes 25K–150K.

**50K Rules:**
| Field | Standard | Advanced | Zero |
|---|---|---|---|
| Eval | $79/mo | $139/mo | $119/mo |
| Activation | $149 | $149 | $0 |
| Reset | $59 | $139 | $109 |
| Profit target | $3K (6%) | $4K (8%) | $3K (6%) |
| DD | $2K EOD trailing | $1.75K EOD | $2K EOD trailing |
| Consistency (eval) | 50% | 50% | None |
| Consistency (funded) | 40% | None | 40% |
| Payout | 14-day | Weekly (5 win days) | Weekly (5 win days) |
| Min payout | $200 | $1,000 | $200 |
| Split | 70→80→90% tiered | 90% flat | 90% flat |

**Automation Policy:**
> "The use of AI, bots, and other automated trading mechanisms is strictly prohibited across all account types."
> Source: https://help.alpha-futures.com/en/articles/9508585-prohibited-trading-practices

**Platform Support:** Tradovate ✓, NinjaTrader ✓, Rithmic ✗

**Fit for Ralph:** ❌ — Hard exclusion. Explicit blanket ban on AI/bots across ALL account types. Manual-only carve-out confirms no algo path.

---

### ⚠️ Goat Funded Futures — CONDITIONAL

**Product Lineup:** EOD Challenge, Sprint Challenge, Instant Funded. Sizes 50K/100K/150K. One-time fee, no subscription.

**50K EOD Rules:**
- Eval: **$59** promo (regular $124)
- Activation: $0
- Reset: $49 (one allowed; Instant cannot reset)
- Profit target: $3,000 (6%)
- DD: $2,000 EOD trailing (hard breach)
- Daily DD: None eval, $1,250 funded (soft)
- Max contracts: 5 mini / 50 micro
- Consistency (eval): ≤ 50% single day
- Consistency (funded): ≤ 30% single day per payout period
- Payout windows: Twice/month (5th-8th, 20th-23rd)
- Qualifying days: 7 winning days (≥ 0.2% of account = $100 on 50K)
- Min payout: $250
- Split: 100% first $10K, then 90/10
- Processing: 2 business days (+$500 bonus if delayed)
- Max funded: 5 total (5 EOD + 3 Instant, combinable)
- Min hold: 2 minutes (trades closed faster → profits deducted)

**Automation Policy:**
> "Personal automated strategies and EAs are allowed, as long as they are consistent with your trading style and do not exploit system vulnerabilities, latency, or data feed anomalies."
> Source: https://help.goatfundedfutures.com/en/articles/14111214

**Platform Support:** Tradovate ✓, NinjaTrader ✓, Rithmic unconfirmed (CQG + DxFeed confirmed)

**Firm Maturity:** Founded 2022 (Spain), platform launched 2024, futures product 2025 (12-18 mo track record). $18M+ paid out, 25K+ traders.

**Fit for Ralph:** ⚠️ CONDITIONAL — Algo explicitly permitted (strong green flag), Tradovate + NT supported, no daily DD in eval (algo-friendly). Caveats: 30% funded consistency rule (Ralph's occasional outlier days could violate), twice-monthly payout window (slower than daily firms), 2-minute minimum hold (not a problem for Ralph's ORB strategies but flag for future).

**Recommendation:** Add after 2+ current firms verify. Best candidate for **5th firm** if Ralph's consistency profile stays within 30% bound.

**Sources:** goatfundedfutures.com, help.goatfundedfutures.com

---

### ⚠️ Bulenox — CONDITIONAL (8 deltas from our existing config)

**Product Lineup:** Two variants per size — Option 1 (Trailing DD) vs Option 2 (EOD DD). Sizes 25K/50K/100K/150K/250K. Three-stage path: Qualification → Master → Funded.

**50K Rules (VERIFIED 2026-04, with deltas vs firm_configs.py):**

| Field | firm_configs.py | VERIFIED | Delta |
|---|---|---|---|
| Monthly cost | $175 | $175 base / $125 w/ "$50OFF" | Promo active |
| Activation | $148 | $148 | ✓ |
| Reset | — | $78 | NEW |
| Profit target | $3K | $3,000 | ✓ |
| Drawdown | **$2,000** | **$2,500** trailing | **⚠ CODE WRONG** |
| Consistency eval | None | None | ✓ |
| Consistency funded | 40% | 40% | ✓ |
| Payout cadence | Weekly Wed | Weekly Wed | ✓ |
| Min days Master | 10 | 10 | ✓ |
| Min days Funded | — | 5 | NEW |
| Min payout | — | $1,000 | NEW |
| Max first 3 payouts | — | $1,500 each | NEW |
| Split | 100% first $10K / 90-10 | 100% first $10K / 90-10 | ✓ |
| Max accounts | 11 | Unlimited Qual / 11 Master | ✓ interpretation |
| **Tradovate** | Listed | **NOT SUPPORTED** | **⚠ CODE WRONG** |
| Rithmic | Listed | R\|TRADER supported | ✓ |
| NinjaTrader | Not in config | NT8 supported | NEW |

**Automation Policy:**
> "Our company does not provide any kind of algorithms. However, it is not forbidden to use them."
> "Any third party algorithms must be approved from the Bulenox management team."
> Source: https://bulenox.com/help/qualification-account/ + Terms of Use

**Platform Support:** Rithmic R|TRADER ✓, NinjaTrader 8 ✓, **Tradovate ✗**

**Fit for Ralph:** ⚠️ CONDITIONAL — Valid Rithmic diversification candidate. Key friction: algo requires one-time Bulenox management approval (per-strategy if we rotate). Strategy rotation would be recurring compliance burden.

**Recommendation:**
1. **FIX `firm_configs.py` deltas** — DD $2K → $2,500, remove Tradovate from supported list. Bump CURRENT_SCORE_VERSION.
2. **Defer account purchase** until we're ready to maintain the approval cycle (not Phase 1).
3. **Consider Bulenox the Phase 3 Rithmic anchor** when Tradovate infrastructure needs redundancy.

**Sources:** bulenox.com/help/master-account/, qualification-account/, funded-account/, connection/

---

### ❌ Funded-C — EXCLUDED (No Verifiable Web Presence)

Agent tested 13 domain variations (funded-c.com, fundedc.com, funded-c.io, fundedc.trading, gofundedc.com, joinfundedc.com, etc.). All return DNS NOT FOUND. No WHOIS record. Not in Tradovate's partner directory. Zero indexed search results.

**Action:** Ask Kyle @ Power Trading Group for the exact URL before any further research. Hard block until a verifiable URL exists.

---

### ❌ E8 Markets — EXCLUDED (Automation Banned on Futures)

**Note:** Direct WebFetch to e8markets.com returned Cloudflare 403. Used WebSearch verification against multiple 2026 reviews (bestpropfirms, wrtrading, funded.now, propfirmapp).

**Product:** E8X is their dashboard; futures product exists (not just forex). Uses CME-style rules with all positions force-closed at 15:10 CT. Virtual/simulated capital throughout (never live brokerage).

**50K Rules (summary from third-party reviews, not firm-direct):**
- On-demand payouts after 5 profitable days
- 80/20 profit split
- CME-style contract pricing, no platform/data feed/hidden fees
- Tradovate supported

**Automation Policy:**
> "Automation isn't allowed on E8's futures model"
> Source: Multiple 2026 third-party reviews (bestpropfirms.com, wrtrading.com, propfirmplus.com "Algo Trading Futures Prop Firms 2026")

**Fit for Ralph:** ❌ EXCLUDED — Per multiple 2026 reviews, E8 explicitly prohibits automation on the futures product. The E8 business model is forex-first; their futures offering follows their forex automation rules. Hard exclude.

**Caveat:** Verification came from third-party sources due to Cloudflare block on direct firm access. Before any future consideration, confirm directly with E8 support that automation policy has not changed.

**Sources (third-party confirmed):**
- https://www.bestpropfirms.com/reviews/e8-markets/
- https://wrtrading.com/tools/prop-trading/firms/e8-markets/
- https://funded.now/propfirm/e8-markets-futures
- https://propfirmplus.com/algo-trading-on-futures-prop-firms-whats-actually-allowed-in-2026/

---

### ❌ Topstep — EXCLUDED (VPS Prohibition)

**Clarification:** "Topstep" and "Topstep Futures" are the **same firm**. Products: Trading Combine → Express Funded → Live Funded.

**50K Rules:**
| Field | Value |
|---|---|
| Monthly cost | $49/mo (Standard Path) or $109/mo (No Activation Path) |
| Activation | $149 Standard / $0 No-Activation |
| Reset | $49 Standard / $109 No-Activation |
| Profit target | $3,000 |
| DD | $2,000 trailing (locks at $50K starting balance) |
| Max daily loss | Intraday MLL — liquidation if balance hits $48,000 intraday |
| Consistency | Best day < 50% of total profits |
| Payout cadence | 5 winning days ($150+/day); **DAILY after 30 cumulative winning days** |
| Min payout | $125 |
| Split | 90/10 for new joiners (Jan 12, 2026+); pre-Jan-12 joiners keep 100% first $10K lifetime |
| Max accounts | 5 Express Funded + 1 Live Funded |

**Automation Policy:**
> "Yes, automated strategies are permitted, with a few things to note: Topstep cannot help set up or troubleshoot automated strategies and will not make exceptions for errant trades or malfunctions. Automated trading through the ProjectX API is prohibited with Live Funded Accounts."
> Source: https://help.topstep.com/en/articles/10657969-live-funded-account-parameters

**CRITICAL disqualifier:**
> "All trading activity must originate from your personal device. The use of VPS, VPNs, or remote servers is strictly prohibited by Topstep's Terms of Use."
> Source: https://help.topstep.com/en/articles/11187768-topstepx-api-access

**Platform:** TopstepX required (Tradovate disabled for new accounts since June 2025; no restoration confirmed). NinjaTrader status ambiguous.

**Fit for Ralph:** ❌ — The VPS prohibition is the killer. Ralph's entire infrastructure runs on `dora` (VPS). Even if automation itself is permitted, Topstep's ToS explicitly prohibits VPS/VPN/remote servers — which means Ralph would be in constant violation. Secondary disqualifier: TopstepX-only platform locks us out of Tradovate. Hard exclusion.

**Sources:** topstep.com/topstep-prop, help.topstep.com (multiple articles), fundedtrading.com for Tradovate status confirmation

---

---

### ✅ BluSky Trading — SCALE-TO (First Green-Light)

**Correct domain:** `blusky.pro` (not blusky.trading — that redirects to streaming; bluskytrading.com doesn't resolve)

**Product Lineup:** Launch Plans / Premium Plans / Static Growth / Instant Sim Funded / Direct 2 Funded. Evaluation → BluLive (sim buffer) → Sim Funded → **Live Brokerage** (real broker — Tradovate or Sweet Futures).

**50K Premium Rules (recommended eval track):**
| Field | Value |
|---|---|
| Eval cost | $160/mo ($80 with 50% promo) |
| Activation | $0 (Premium path); Launch adds $99 |
| Reset | $85 manual; free on renewal if failed |
| Profit target | $3,000 |
| DD | $2,000 **EOD Trailing** (does not trail intraday) |
| DLL | $1,000 (eval only; removed after passing into BluLive) |
| Min trading days | 8 days to pass |
| Consistency (eval) | Single day cannot contribute > $900 to target; exceeding ONLY raises target — does NOT fail account |
| Split | **90/10** (real brokerage path) |
| Payout cadence | **DAILY (Mon–Fri)** once in brokerage; no qualifying-day gate |
| Min payout | $250 |
| Max first payout (50K) | $400 |
| Max accounts | 5 eval/BluLive + 2 Sim Funded/Brokerage |

**Instant Sim Funded 50K (alternative path):** ~$749 one-time, 80/20 split (not 90/10), $2K intraday trailing, 21% consistency rule, daily payouts capped $2,500/week rolling on 50K. **Stays in sim — does NOT progress to live brokerage.** Not recommended for Ralph.

**Automation Policy:**
> "Automated trading with bots are allowed. We welcome all kind semi-automated and full automated. There are countless ways to trade in the market. We want you to have the freedom to trade anything that is legal and effective!"
> Source: https://blusky.pro/attention-prop-firm-traders/

Additional: "No minimum trade days to take out payment from your hard earned profits. No minimum time to hold a trade."

**Platform Support:** Tradovate ✓, NinjaTrader ✓ (free license), Rithmic ✓

**Real Brokerage:** Kyle's claim verified. Eval path exits to live brokerage (Tradovate or Sweet Futures) with real-market execution. Instant Sim Funded remains simulation.

**Fit for Ralph:** ✅ **SCALE-TO** — our first unambiguous green light. Algo explicitly welcomed (full + semi-auto), daily payouts on brokerage, no consistency failure risk (rule only inflates target), all three platforms supported, real brokerage at 90/10.

**Recommendation:**
1. **Top priority for 5th firm.** Once 2+ current firms verify, add one BluSky Premium 50K.
2. **Use Premium eval path ($160/mo or $80 promo), NOT Instant Sim Funded** — Premium exits to real brokerage with 90/10 split; Instant stays in sim at 80/20.
3. **Pair with existing Lucid** for daily-payout velocity combo — both process same-day-ish, both algo-friendly, both explicit on copy-trading tolerance.

**Sources:**
- blusky.pro, blusky.pro/attention-prop-firm-traders/
- help.blusky.pro/en/articles/12713823-instant-sim-funded
- saveonpropfirms.com/prop-firms/blusky-trading-company

---

---

### ⚠️ Trade Day — CONDITIONAL (CrossTrade bridge question)

**Product Lineup:** Intraday ($125/mo list, $87.50 w/ SAVE30) | EOD ($175/mo list, $122.50 w/ SAVE30) | Static (not listed for 50K). **EOD most relevant for Ralph.**

**50K EOD Rules:**
- Eval: $175/mo list, $122.50/mo w/ SAVE30 code
- Activation: **$0** — "No Activation Fee" confirmed on homepage
- Reset: $99-$105 (per members pricing)
- Profit target: $3,000
- DD: $2,000 trailing **EOD** (calculated end-of-day, freezes at starting balance)
- Consistency (eval): No day > 30% of total profit — breach only **inflates target**, does not fail account
- Consistency (funded): **None**
- Min days: 5 eval days
- Payout: Day 1 post-eval eligible; processed next business day if submitted before 5:30pm CT
- Min payout: $250
- Split: **80% → 90% → 95%** tiered (first $50K / $50K-$100K / $100K+)
- Max accounts: 6 total (3 Funded Sim, 1 Funded Live); all same platform

**Automation Policy (4 quotes, nuanced):**
> "To use an automated trading system, you must use one of the platforms we support: NinjaTrader, Tradovate, TradingView, Jigsaw and Quantower."
> "Algos and Bots purchased from a third party and employed by the trader are forbidden. If multiple users are making the same trades, then all the accounts will be shut down, and the users suspended."
> "We do not make platform APIs available to traders."
> "TradeDay does not expose the Tradovate API to allow traders to connect automated trading systems directly."
> Source: https://tradeday.freshdesk.com/en/support/solutions/articles/103000085101

**Copy-Trading Policy:**
> "Traders can use a copy trader to copy trades from your personal account elsewhere into your TradeDay evaluation and Funded accounts."
> "Hedging is prohibited at TradeDay (simultaneously going long in one account and short in another account for the same product)."

**Platform Support:** Tradovate ✓, NinjaTrader ✓, Rithmic ✗ (CQG feed only)

**Fit for Ralph:** ⚠️ **CONDITIONAL — needs executor-bridge review before committing**

The critical question: Ralph uses **CrossTrade webhooks** as the execution bridge (Engine → CrossTrade → NinjaTrader → Tradovate). Does CrossTrade count as:
- ✅ An acceptable NinjaTrader-native automation path, OR
- ❌ A third-party API bridge that Trade Day explicitly doesn't support ("We do not make platform APIs available")?

**Before adding Trade Day:**
1. Contact Trade Day support with exact Ralph architecture description (Engine on VPS → CrossTrade webhook → NinjaTrader running locally → Tradovate broker connection). Get explicit written approval.
2. Confirm "copy trade from personal account elsewhere into TradeDay" language covers Ralph's architecture (which is Engine → CrossTrade → NinjaTrader; TradeDay account sits on the NinjaTrader side).
3. If approved: daily-eligible payouts + no funded consistency + $0 activation = excellent economics.
4. If rejected: EXCLUDE.

**Benefits if approved:** Daily payouts from day 1, no funded consistency rule, EOD trailing (easier than intraday), $0 activation, $122.50/mo with promo code = competitive w/ MFFU Flex.

**Sources:** tradeday.com, members.tradeday.com/membership-plans-pricing, tradeday.freshdesk.com (6 help articles)

---

---

### ❌ Hola Prime (Kyle's "Ola Prime") — DEFER

**Naming note:** Firm is **Hola Prime** (holaprime.com), not "Ola Prime". olaprime.com redirects to Blue Guardian.

**Product Lineup:** 1-Step Prime Challenge (eval) | Direct Account (S2F, no eval). Sizes: 25K–250K (max $4M via scaling).

**Tradovate Status (CRITICAL):**
> "Hola Prime Tradovate — Coming Soon"
> NinjaTrader also "Coming Soon"
> Source: https://holaprime.com/futures/trading-platforms/ (verified 2026-04-23)

Currently only "Hola Prime DX Futures" proprietary web trader is live (tradefutures.gooeytrade.com). Rithmic not mentioned.

**50K Rules (1-Step eval):**
- Price: ~$149 (dynamic; $100K = $299)
- Profit target: $3,000 (6%)
- DD: $2,000 (4%) trailing
- Consistency (eval): 40%
- Consistency (funded): 35%
- Payout: On-demand (1-hour processing)
- Split: 90%
- Activation: $0

**Automation Policy (CONFLICTING SOURCES):**
> Futures comparison table: "EAs & Indicators: Not Allowed" (for 1-Step + Hola Prime Account columns)
> Source: https://holaprime.com/futures/challenge-comparison/

> General rules page: "Traders are permitted to use Expert Advisors (EAs), algorithms, and indicators; however, it is essential to customize their settings to ensure that their trading activity remains distinct from that of other traders."
> Source: https://holaprime.com/trading-rules-list/trading-rules-prohibited-trading-practices/

> Direct Account specific: "The use of any form of Expert Advisor (EA) is strictly prohibited on Hola Prime Accounts issued under the Direct Model."

**Interpretation:** The futures-specific comparison table's "EAs Not Allowed" is likely the governing rule for the futures product. Ambiguity is a red flag.

**Firm Age:** ~17 months (live since ~November 2024). Clears 6-month gate.

**Fit for Ralph:** ❌ **DEFER** — Two independent disqualifiers:
1. Tradovate + NinjaTrader both "Coming Soon" as of today. Only proprietary platform currently live.
2. Futures-specific EA policy may be prohibition (contradicts general rules page).

**Recommendation:** Re-evaluate when Tradovate support goes live AND Hola Prime clarifies futures automation policy in writing. Not a candidate for any Phase.

**Sources:** holaprime.com/futures/trading-platforms/, holaprime.com/futures/challenge-comparison/, holaprime.com/futures/1-step-prime/, holaprime.com/trading-rules-list/trading-rules-prohibited-trading-practices/

---

---

### ⚠️ Blue Guardian — CONDITIONAL (Same TradeDay infrastructure)

**Key discovery:** `blueguardianfutures.com` redirects to `blueguardian.com/futures/`. The futures product is **powered by TradeDay LLC (Chicago)** — same infrastructure as Trade Day above. **Blue Guardian Futures inherits Trade Day's automation rules verbatim.**

**Product Lineup:** Both Forex (MT5/MatchTrader/TradeLocker) and Futures. Futures sub-product at blueguardian.com/futures/. Challenge types: Standard, Pro, Rapid, Instant. Sizes: $5K–$400K.

**50K Standard 1-Step Tradovate Rules:**
| Field | Value |
|---|---|
| **Eval Cost** | **$55 one-time** (35% promo from $85) |
| Activation | $0 |
| Profit target | $3,000 (50K → 53K) |
| DD | **$2,500 EOD trailing** (note: higher than other firms' $2K) |
| Max position | 3 mini / 30 micro |
| Consistency | 30% (no day > 30% of total profits — TradeDay inherited rule) |
| Min days | 5 eval |
| Payout | First after 5 qualifying days |
| Split | **100% first $15,000**, then 90/10 |
| Max accounts | 6 total (3 Funded Sim, 1 Funded Live; all same platform) |
| 200-trade/day cap | Yes (TradeDay inherited) |

**Automation Policy (identical to Trade Day, via TradeDay LLC governance):**
> "Using trading bots or Automated Trading Systems (ATS) purchased from a third party. Or multiple users using the same trading bots and ATS's." — prohibited practice
> "Using any software, artificial intelligence, ultra-high speed, or mass Data entry which might manipulate, abuse, or give the user an unfair advantage" — catch-all
> Source: https://tradeday.freshdesk.com/en/support/solutions/articles/103000121031 (June 2025)

**Platform Support:** Tradovate ✓, **NinjaTrader ✗ (not listed for BG futures)**, Deepcharts ✓, Rithmic ✗

**Critical infrastructure note:** Ralph's architecture is CrossTrade → NinjaTrader → Tradovate. BG Futures lists Tradovate but NOT NinjaTrader. In practice NT connects TO Tradovate as a front-end — so the architecture might still work because NT is just the broker interface. **Verify:** whether BG restricts the NT→Tradovate bridge or only the direct Tradovate platform.

**Fit for Ralph:** ⚠️ **CONDITIONAL — gated on Trade Day approval**

Same automation policy as Trade Day. If Trade Day approves Ralph's CrossTrade → NT → Tradovate architecture, Blue Guardian approval is automatic (same governing rules + infrastructure). If Trade Day rejects, so does BG.

**Benefits if approved:** Cheapest 50K eval in our survey ($55 vs Tradeify $99 / Lucid $111 / MFFU $107), 100% first $15K split (best in class), $0 activation.

**Drawback:** $2,500 DD (vs $2K on most others). The extra $500 safety net is slightly tighter.

**Recommendation:** Bundle with Trade Day approval request. Single support conversation covers both firms. Budget $55 for one BG Standard 50K as experiment **after** Trade Day approval is in writing.

**Sources:** blueguardian.com/futures/, tradeday.freshdesk.com (automation policy)

---

---

### ❌ FundedNext — EXCLUDED (Two Independent Grounds)

**Note:** Resolved first via WebFetch to fundednext.com/futures-challenge-terms; then BrowserAgent returned with additional platform data. Third-party reviews (proptradingvibes, damnpropfirms) claimed FundedNext Futures "permits automated strategies through Tradovate" — **both claims wrong.** Automation is banned AND Tradovate is not supported.

**Product Lineup:** FundedNext Futures is a SEPARATE product from their CFD business, newly-launched (2026), accessed at `fundednext.com/usa` (geo-redirected for US). Three challenge types:
- **Rapid Challenge** (~$200)
- **Legacy Challenge** (~$150)
- **Bolt Challenge** ($99.99 one-time fee)

Bolt is 2-step eval: Phase 1 8% ($4K target), Phase 2 5% ($2.5K target). Max loss 10% = $5,000. Daily loss 5% = $2,500.

**50K Rules:**
| Field | Rapid | Legacy | Bolt |
|---|---|---|---|
| Profit target | $3,000 | $3,000 | $3,000 |
| Max loss | $2,000 EOD | $2,000 EOD | $2,000 EOD |
| Threshold range | $48K→$50K | $48K→$50K | $48K→$50,100 |
| Daily loss | None | None | $1,000 aggregate (pause until EOD) |
| Overnight holding | **Prohibited** | **Prohibited** | **Prohibited** — flat by 3:10 PM CT |

**Automation Policy (DIRECT FROM OFFICIAL TERMS):**
> "Using automated trading bots, artificial intelligence, or ultra-high-speed execution strategies is not allowed."
> Source: https://fundednext.com/futures-challenge-terms

**Copy-Trading Policy:**
> "Replicating trades from another trader or coordinating trading activities among multiple accounts is strictly forbidden."
> Source: https://fundednext.com/futures-challenge-terms

**Platform Support (BrowserAgent finding):**
FundedNext Futures uses: **Match-Trader (primary), MT4, MT5, cTrader**
- Tradovate: ❌ NOT supported
- NinjaTrader: ❌ NOT supported
- Rithmic: ❌ not mentioned

This alone is a platform-tripwire exclusion regardless of automation policy.

**Fit for Ralph:** ❌ **EXCLUDED** — Two independent, sufficient disqualifiers:
1. **Automation ban (firm's own terms):** "Using automated trading bots, artificial intelligence...is not allowed."
2. **Platform tripwire:** No Tradovate or NinjaTrader support for futures. Uses Match-Trader/MT4/MT5/cTrader exclusively.

**Important data-quality note:** Multiple third-party prop firm review sites (proptradingvibes.com, damnpropfirms.com) claim FundedNext Futures supports Tradovate AND allows automation. **Both claims are wrong** per the firm's own documentation. Browser-verifying against the firm's own site is load-bearing in this methodology — relying on third-party reviews would have added an unusable firm to the list.

**Sources:**
- https://fundednext.com/futures-challenge-terms (PRIMARY — firm's own terms, automation ban)
- https://fundednext.com/futures/bolt (PRIMARY — Bolt Challenge rules, $99.99 pricing)
- https://fundednext.com/usa (PRIMARY — US region, futures product landing)
- proptradingvibes.com/blog/fundednext-rules (OUTDATED/WRONG — cited for contrast)

---

## Final Ranking (all 12 firms researched)

### ✅ SCALE-TO (1)

1. **BluSky (Premium 50K)** — Algos explicitly welcomed ("full and semi-auto"), daily payouts from real brokerage, 90/10 split, Tradovate + NT + Rithmic, no consistency failure mechanism. $160/mo ($80 promo). Best next firm addition after verification gate opens.

### ⚠️ CONDITIONAL (3) — approval-gated or product-gated

2. **Goat Funded Futures (EOD Challenge 50K)** — Algos explicitly permitted, 18M+ paid out, Tradovate + NT. Tradeoff: 30% funded consistency, twice-monthly payout windows. Good Phase 3 addition alongside BluSky if Ralph's consistency stays within 30%.

3. **Trade Day (EOD 50K)** — Own-built algos permitted on NT/Tradovate, but "We do not make platform APIs available." **Must email support to verify CrossTrade→NT→Tradovate architecture qualifies before purchasing.** Daily eligible payouts, no funded consistency.

4. **Blue Guardian (Standard 50K)** — Same infrastructure and rules as Trade Day (TradeDay LLC powers BG Futures). **Inherits Trade Day's approval status.** Cheapest eval at $55 one-time, 100% first $15K split.

5. **Bulenox (Option 1 50K)** — Approval-gated algos (requires management pre-approval per strategy rotation). Rithmic + NT only (NOT Tradovate). Would require architecture change. Phase 3+ firm for Rithmic diversification.

### ❌ EXCLUDED (7) — hard disqualifications

6. **Take Profit Trader** — Homepage: "No trading bots"
7. **Alpha Futures** — "AI, bots, and other automated trading mechanisms strictly prohibited"
8. **Topstep** — Automation allowed BUT VPS/VPN/remote servers prohibited (Ralph lives on VPS)
9. **E8 Markets** — "Automation isn't allowed on E8's futures model"
10. **FundedNext** — Firm terms: "automated trading bots, artificial intelligence...is not allowed"
11. **Hola Prime (Kyle's "Ola Prime")** — Tradovate + NT both "Coming Soon" (not live); futures EA policy contradictory
12. **Funded-C** — No verifiable online presence (13 domain variants tried); cannot vet

---

## Key Insights

1. **Kyle's short-list is mostly algo-hostile for Ralph.** Of his 12 firms: only 1 is SCALE-TO (BluSky), 4 are CONDITIONAL (mostly with friction), and 7 are hard excludes. Kyle's model works because he's discretionary — bot bans don't affect his workflow. **Ralph cannot simply copy Kyle's firm list.**

2. **Three firms share TradeDay LLC infrastructure:** Trade Day itself + Blue Guardian Futures + (probably others). Any approval/rejection from TradeDay support applies transitively. **One support conversation covers multiple firms.**

3. **The "daily payout" marketing claim has three meanings in the wild:**
   - **BluSky**: True daily from brokerage, no qualifying-day gate after first payout → genuine flywheel velocity
   - **Tradeify Daily policy**: Toggle on Select account after 5 qualifying days → secondary cadence
   - **Kyle's general claim**: Applies after 5 qualifying days at most firms → slower than marketing suggests

4. **Third-party prop firm review sites are unreliable.** FundedNext reviews on proptradingvibes/damnpropfirms contradicted the firm's own terms. **Browser-verification against firm's help center is mandatory, not optional.**

5. **Our existing Bulenox config has 8 deltas** vs verified April 2026 rules — most importantly $2K→$2,500 DD AND Tradovate is NOT supported. `firm_configs.py` needs correction before any Bulenox winner scoring matters.

6. **Ralph's fit-for-firm constraint is narrower than Kyle's.** Discretionary traders have ~80% of prop firms available; Ralph has ~15% (algo-explicit + Tradovate/NT + no VPS ban + copy-trading permitted). This is a feature, not a bug — Ralph's edge is the strategy; fewer firms to manage simplifies operations.

---

## Recommended Next Actions

**For tonight (post-implementation):** None. Research-complete only.

**For Phase 2 (after ≥ 2 current firms verify):**
1. **Add BluSky Premium 50K** as 5th firm — cleanest green-light. Use promo for $80 eval.
2. **Email Trade Day + Blue Guardian support** with exact Ralph architecture description. Get written approval/rejection. If approved, add Blue Guardian $55 eval as 6th firm (cheapest experiment in the set).
3. **Update `firm_configs.py`** Bulenox section with verified 2026-04 values (8 deltas). Low priority since we're not running Bulenox soon.

**For Phase 3+:**
1. **Goat Funded Futures** as 7th firm if Ralph consistency stays within 30% bound live.
2. **Revisit Hola Prime** when Tradovate/NinjaTrader go live. Not before.
3. **Bulenox** only if Rithmic diversification becomes critical (current 4 firms all Tradovate-based — single platform point-of-failure risk).

**Never revisit:** TPT, Alpha Futures, Topstep, E8, FundedNext. These are structural mismatches with Ralph; no promo code or rule tweak will change that.
