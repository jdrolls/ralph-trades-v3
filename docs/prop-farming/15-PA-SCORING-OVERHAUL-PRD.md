# PRD — Firm-by-firm Funded (PA) Scoring + Discovery Overhaul

**Epic:** [#405](https://github.com/jdrolls/ralph-trades-v3/issues/405) · **Config sub-bug:** [#404](https://github.com/jdrolls/ralph-trades-v3/issues/404)
**Status:** SCOPING — analysis complete; **implementation deferred to a separate session.**
**Date:** 2026-05-28
**Inputs:** parallel analyses by Architect, Red Team, First Principles (`MEMORY/WORK/20260528-pa-scoring-overhaul/analysis/`)

---

## 0. Executive summary

The three analyses converge on a result that **shrinks the project and de-risks it**:

1. **The root cause is the deploy/select path, not the scoring math.** A per-firm scoring scaffold already exists (`FirmConfig`, `run_pa_sim_firm`, `score_winner_for_firm`, `winner_firm_scores` table). The selectors (`refresh_bench.ts`, FindStrategy/RecommendPA) **ignore it** and rank by `apex_potential_score` (eval-leaning, Apex-cadence). Fixing the picker to filter `winner_mode='pa'` and rank by the per-firm table fixes "eval winners in funded seats" at **near-zero blast radius**. Ship this first.
2. **No learning-engine reset is required** — if discovery stays firm-agnostic and firm-specialization lives in a **rescoring layer** (existing winners are re-scored by replaying `runs.raw_results->trades`). Per-firm discovery would force a bandit reset (~weeks of warm-up) — **avoid it.**
3. **The full new objective is "precision theater" until two CRITICAL defects are fixed:** (A1) the P(payout) numbers are one resampled backtest path, not a real distribution; (A2) linear size-scaling systematically over-recommends contract size. These gate Phase 2.
4. **The objective itself needs reframing:** the terminal value is **risk- and time-adjusted dollars irreversibly extracted, net of fees** — payout-count and speed are the dominant *components*, not the goal. Rank by P(≥2)/speed as the headline, **$ extracted as tiebreaker, blow-rate as a hard GATE** (not a weight).

**Recommended path:** Phase 0 (deploy-path fix + #404) → Phase 1 (firm-faithful rescoring layer, read-only) → Phase 2 (discovery integration, shadow-validated ≥60 days, no bandit reset). Each phase is independently valuable and reversible.

---

## 1. Problem (verified this session)

Funded deployments are selected by **eval-sprint** metrics, not funded-payout metrics:
- Eval-mode winners (`optimization_mode='eval'`, `run_sim_numba` MODE 0 "Target Reach/Sprint") deployed to funded seats that need MODE 1 "Survival/Income" traits.
- `score_for_pa = survival_rate × avg_total_extracted` (`apex.py:1906`) scalarizes three orthogonal axes, discards `avg_payout_cycles`, and fakes the dollar axis with a hardcoded `× 0.5` (`apex.py:1722`) that honors **zero** firm payout rules.
- Per-firm payout/DD models are wrong/generic (PA sim hardcodes 30% consistency + Apex cadence; Bulenox DD-lock mis-modeled — #404).

Evidence: `engine/scripts/bulenox_payout_sizing_experiment.py` (branch `experiment/bulenox-payout-sizing`) — a Bulenox-faithful, payout-count-ranked, size-swept simulator the deployed winner+size was never optimized against.

## 2. The funded objective, from first principles

Terminal value = **`Σ trader_extracted`, irreversible, net of account fees** — everything else (balance, "passed eval", survival_rate) is unrealized and reversible. But raw `Σ extracted` is the wrong *target* because of time and risk:

```
funded_score(strategy, firm, size_policy) =
  rank:      P(≥2 payouts within horizon)         # repeatable, realized extraction
  then:     -mean_days_to_first_payout             # speed = capital recycling + de-risk
  then:      E[trader_$ extracted | fees deducted] # dollar magnitude, net of cost
  hard gate: blow_rate ≤ threshold                 # survival is a GATE, not a weighted term
```

- **Extraction is discrete and quantized** (consistency, qualifying days, cadence, caps, splits) — not a smooth function of equity. This is what current backtest-stream scoring most ignores.
- **Fees belong in the score.** A 30%-survival strategy is net-negative once the account fee is counted.
- **Jonathan's "number of payouts" is a strong proxy, not the terminal goal** — it diverges where first-payout caps are low (e.g. BluSky $400) or where coasting at tiny size farms payout-count while stranding extractable balance. Keep payout-count + speed as the headline, $ as the dollar-denominated tiebreaker.

## 3. Root cause (the smoking gun)

`scripts/refresh_bench.ts:1709-1717` pulls candidates with **no `winner_mode` filter**, `ORDER BY w.apex_potential_score DESC` (firm-agnostic, Apex-cadence, eval-leaning). FindStrategy/RecommendPA ranks by `pa_score × pa_survival_rate` at Apex-default 30% consistency. **Both bypass `winner_firm_scores` entirely.** The per-firm scaffold exists; nothing consumes it.

## 4. Architecture reframes (decisive)

1. **A winner is `(strategy, instrument, params)` — NOT `(…, size)`.** Size is a **per-(account, firm, state) runtime policy**, resolved at deploy time against the firm-faithful payout model. Baking size into the winner forces re-discovery per firm and wastes bandit samples. *"Score strategies; size live."*
2. **Eval and funded are one lifecycle**, not separable objectives (shared account + trailing-DD floor; eval drawdown narrows the funded cushion). Minimum fix: deploy funded seats by firm-faithful `score_for_pa`. Correct fix: a single lifecycle EV objective `P(pass eval) × E[funded extraction | post-eval state]`.
3. **Keep discovery firm-AGNOSTIC; put firm-specialization in a rescoring/ranking layer.** This is what avoids a bandit/optimizer reset. Existing winners re-score offline by replaying stored trades.
4. **Promote the experiment's faithful simulator** (`calculate_trader_extracted`, `gross_withdrawable_amount`, locked-floor `max_threshold`) as the canonical funded sim; keep the fast numba kernel for the high-volume eval pass.

## 5. The two CRITICAL gates before the full objective

- **A1 — Single-stream survivorship (CRITICAL).** `run_sweep` resamples ONE winner's ONE `trades` array across N start indices and reports P(≥1)/P(≥2) as a distribution. It's a moving window over one rope, not 90 independent ropes; the trades are autocorrelated, regime-bound, and already conditioned on having become a winner. **Fix:** block-bootstrap / regime-stratified resampling (or Monte Carlo over the parameter-implied return distribution); report CIs not point values; require ≥K independent segments before emitting a PA score.
- **A2 — Linear size scaling (CRITICAL).** `scale_trade_values` multiplies Profit AND MAE by `size/2.0`. Slippage is super-linear; micro-vs-full contracts differ in tick *value* not just multiple; the linear MAE understates tail risk at size. Net: the optimizer over-recommends size — the single highest-leverage live parameter. **Fix:** per-instrument tick-value table (no raw scaling across contract classes); empirical slippage curve by size from `nt_executions`; cap recommended size at observed fill depth.

Until A1 + A2 are solved, the new score is **not trustworthy as a discovery objective.**

## 6. Phasing

- **Phase 0 — deploy-path fix (ship now, near-zero risk).** Add `winner_mode='pa'` filter; switch `refresh_bench.ts:1716` + RecommendPA to rank by `winner_firm_scores`. Flag `RALPH_FUNDED_RANKING=firm_table|legacy` (rollback = flip flag). Fixes the eval-winners-in-funded-seats bug. Bundle the #404 config fix + a per-firm `firm_configs.py` completeness audit (add `min_payout`, `split_first_limit`; fix `lock_drawdown_after`).
- **Phase 1 — firm-faithful rescoring layer (read-only).** Generalize the Bulenox experiment to all firms; backfill `funded_score` + `best_size_policy` into `winner_firm_scores` via `firm_score_worker.py`. **Includes the A1 + A2 fixes** (real distribution + nonlinear size). No live impact until Phase 0 points at it.
- **Phase 2 — discovery integration (gated, last).** Wire the funded objective into discovery only after Phase 0/1 validate. Keep discovery firm-agnostic (reframe #3) → **no bandit reset.** Shadow-score `optimization_mode='pa'` against **realized live payout receipts for ≥60 days**; cut over only when the new objective beats the old on realized (not simulated) payouts. Keep size a runtime decision; do not bake static optimal size into discovery.

## 7. Four-surface impact

| Surface | Change | Risk | Re-run |
|---|---|---|---|
| Backtest engine (`apex.py`) | Add `funded_score()` + firm-faithful sim; deprecate `survival×extracted`; update `test_apex_v5.py:195` | Med (pure-function, deterministic) | Offline rescore only |
| Discovery (`main.py`, optimizer, bandit) | Objective feeds `optimizer.record` + bandit gates (`main.py:1981/2162/2173/2229`); state is mode-scoped but firm-agnostic | **High** | Only if Phase 2 goes per-firm (avoid) |
| Forward testing (`refresh_bench.ts`) | Enrollment input switches to per-firm funded score; `forward_score_pa` graduation metric unaffected | Low / high-leverage | Enrollment query swap |
| Live / deploy / FindStrategy | Read `winner_firm_scores`; rank by `funded_score`; honor `feedback_no_unfiltered_live_strategies_updates` + `knowledge_prop_farm_metadata_drift` | **Lowest / highest-ROI — ship first** | Picker rerun |

## 8. Risk register (Red Team, ranked)

| # | Risk | Sev | Mitigation |
|---|---|---|---|
| A1 | P(payout) is one resampled path, not a distribution | CRITICAL | Block-bootstrap/regime-stratified; CIs; ≥K segments (Phase 1 gate) |
| A2 | Linear size scaling over-recommends size | CRITICAL | Per-instrument tick table; empirical slippage curve; fill-depth cap (Phase 1 gate) |
| A3 | Payout-count ranking breeds tiny-edge "metronomes" over earners | HIGH | $-extracted/blow-risk as primary; payout-count as a **gate**; P(≥2) as tiebreaker |
| A4 | Firm-rule drift → confidently-wrong faithful model | HIGH | `FirmConfig` single source; version+date-stamp rules; drift alarm vs live payout receipts |
| A5 | From-scratch sweep ≠ live mid-stream optimal size | HIGH | Size as runtime decision; score strategies, size live |
| A6 | Low-freq strategies, consistency-reset, news lockouts, regime | MED | News/session modeling; low-freq carve-out; ≥2-regime stress |
| A7 | Phase 2 subtly-wrong objective steers discovery invisibly after bandit reset | HIGH (deferred) | Shadow ≥60d vs realized payouts; never reset bandit until new beats old on realized $ |

**Red Team steelman:** `survival × avg_total_extracted` is robust and hard to game; the eval-winners-in-funded-seats *deploy bug* is the real problem, not the formula. Fixing the deploy path may recover most of the value at near-zero risk — which is why it's Phase 0.

## 9. Open decisions for Jonathan (resolve before Phase 2)

1. **Objective headline:** payout-count-first (your stated priority) vs risk-adjusted-$-first with payout-count as a gate (Red Team A3 + First Principles). Recommendation: the latter, with payout-count + speed as headline and $ as tiebreaker.
2. **Lifecycle vs split:** minimum fix (firm-faithful funded score, separate from eval) vs correct fix (single eval→funded lifecycle EV). Recommendation: minimum fix now, lifecycle later.
3. **Multiple strategies per account?** Currently 1/account by ops policy, not firm rule — a portfolio smooths daily P&L and *helps* the consistency rule. Worth a separate experiment.
4. **Confirm: no bandit reset** (rescoring-layer architecture). Recommendation: yes, no reset.

## 10. References
- Analyses: `MEMORY/WORK/20260528-pa-scoring-overhaul/analysis/{architect,redteam,firstprinciples}.md`
- Prototype: `engine/scripts/bulenox_payout_sizing_experiment.py` (branch `experiment/bulenox-payout-sizing`)
- Code: `apex.py` (`:1620,:1722,:1906`), `firm_configs.py` (`:850,:999`), `main.py` (`:1981,:2162,:2229`), `refresh_bench.ts` (`:550,:1709-1717`)
- Issues: #405 (epic), #404 (DD-lock config bug)
