# PRD — Firm-by-firm Funded (PA) Scoring + Discovery Overhaul

**Epic:** [#405](https://github.com/jdrolls/ralph-trades-v3/issues/405) · **Config sub-bug:** [#404](https://github.com/jdrolls/ralph-trades-v3/issues/404)
**Status:** SCOPING — analysis complete, **4 design decisions RESOLVED (§9)**; implementation deferred to a separate session.
**Date:** 2026-05-28
**Inputs:** parallel analyses by Architect, Red Team, First Principles (`MEMORY/WORK/20260528-pa-scoring-overhaul/analysis/`)

---

## 0. Executive summary

The three analyses converge on a result that **shrinks the project and de-risks it**:

1. **The root cause is the deploy/select path, not the scoring math.** A per-firm scoring scaffold already exists (`FirmConfig`, `run_pa_sim_firm`, `score_winner_for_firm`, `winner_firm_scores` table). The selectors (`refresh_bench.ts`, FindStrategy/RecommendPA) **ignore it** and rank by `apex_potential_score` (eval-leaning, Apex-cadence). Fixing the picker to filter `winner_mode='pa'` and rank by the per-firm table fixes "eval winners in funded seats" at **near-zero blast radius**. Ship this first.
2. **No learning-engine reset is required** — if discovery stays firm-agnostic and firm-specialization lives in a **rescoring layer** (existing winners are re-scored by replaying `runs.raw_results->trades`). Per-firm discovery would force a bandit reset (~weeks of warm-up) — **avoid it.**
3. **The full new objective is "precision theater" until two CRITICAL defects are fixed:** (A1) the P(payout) numbers are one resampled backtest path, not a real distribution; (A2) linear size-scaling systematically over-recommends contract size. These gate Phase 2.
4. **The objective is risk-adjusted, time-discounted expected dollars extracted (operator-decided 2026-05-28).** The gold standard is **maximum total trader-$ extracted from an account before it blows, on a risk-adjusted basis** — NOT payout-count (1×$10k and 10×$1k are equivalent at equal risk-adjusted total). Speed enters as a **time-discount** (strategies decay across regimes), not a separate key. Payout-count, survival, and speed are all *components* of this one metric — which dissolves the payout-count-gaming risk (Red Team A3) by construction.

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
  maximize   E[ Σ_t  discount(t) · trader_extracted(t) ]  −  account_fee
             ──────────────────────────────────────────────
                        risk_penalty(extraction_paths)

  where:  expectation is over a REAL return distribution (block-bootstrap / regime-
            stratified — A1), so a blown account contributes $0 from the blow forward
            (survival is EMBEDDED, not a side-gate);
          discount(t) rewards earlier extraction (strategy/regime decay + capital
            recycling = how SPEED enters — not a separate rank key);
          risk_penalty downside-weights dispersion across paths (downside-deviation or
            CVaR-style lower-quantile), so a high-variance "lottery" strategy does not
            outrank a steadier one at equal mean;
          payout-count, survival, and speed are CONSEQUENCES of this metric, never keys.
```

**Operator decision (2026-05-28):** risk-adjusted total $ extracted is the gold standard — *"I don't care if I get 1 payout of $10k or 10 of $1k; whatever brings the maximum dollars from an account before it's blown."* Speed has real value (a strategy that works this month may not next) and enters via `discount(t)`. Payout-count is a useful diagnostic, **not** the rank key.

- **Extraction is discrete and quantized** (consistency, qualifying days, cadence, caps, splits) — not a smooth function of equity. This is what current backtest-stream scoring most ignores.
- **Fees belong in the score.** A 30%-survival strategy is net-negative once the account fee is counted.
- **Design params to fix in Phase 1:** the discount rate (calibrate to observed strategy half-life / regime length), the risk measure (downside-deviation vs CVaR quantile), and the bootstrap segmentation (the A1 fix that makes the expectation real rather than one-path).

## 3. Root cause (the smoking gun)

`scripts/refresh_bench.ts:1709-1717` pulls candidates with **no `winner_mode` filter**, `ORDER BY w.apex_potential_score DESC` (firm-agnostic, Apex-cadence, eval-leaning). FindStrategy/RecommendPA ranks by `pa_score × pa_survival_rate` at Apex-default 30% consistency. **Both bypass `winner_firm_scores` entirely.** The per-firm scaffold exists; nothing consumes it.

## 4. Architecture reframes (decisive)

1. **A winner is `(strategy, instrument, params)` — NOT `(…, size)`.** Size is a **per-(account, firm, state) runtime policy**, resolved at deploy time against the firm-faithful payout model. Baking size into the winner forces re-discovery per firm and wastes bandit samples. *"Score strategies; size live."*
2. **Eval and funded are one lifecycle** (shared account + trailing-DD floor; eval drawdown narrows the funded cushion). **Operator chose the CORRECT fix, not the minimum** (2026-05-28): the END STATE is a single lifecycle EV objective `E[lifecycle $] = P(pass eval) × E[funded extraction | post-eval balance/DD state]`, optimized end-to-end. The firm-faithful funded score (Phase 0/1) is the stepping stone; Phase 2 discovery optimizes the whole lifecycle, which means eval and funded modes are jointly optimized rather than scored by two independent workers. This raises Phase 2 scope (see §6) — accepted.
3. **Keep discovery firm-AGNOSTIC; put firm-specialization in a rescoring/ranking layer.** This is what avoids a bandit/optimizer reset. Existing winners re-score offline by replaying stored trades.
4. **Promote the experiment's faithful simulator** (`calculate_trader_extracted`, `gross_withdrawable_amount`, locked-floor `max_threshold`) as the canonical funded sim; keep the fast numba kernel for the high-volume eval pass.

## 5. The two CRITICAL gates before the full objective

- **A1 — Single-stream survivorship (CRITICAL).** `run_sweep` resamples ONE winner's ONE `trades` array across N start indices and reports P(≥1)/P(≥2) as a distribution. It's a moving window over one rope, not 90 independent ropes; the trades are autocorrelated, regime-bound, and already conditioned on having become a winner. **Fix:** block-bootstrap / regime-stratified resampling (or Monte Carlo over the parameter-implied return distribution); report CIs not point values; require ≥K independent segments before emitting a PA score.
- **A2 — Linear size scaling (CRITICAL).** `scale_trade_values` multiplies Profit AND MAE by `size/2.0`. Slippage is super-linear; micro-vs-full contracts differ in tick *value* not just multiple; the linear MAE understates tail risk at size. Net: the optimizer over-recommends size — the single highest-leverage live parameter. **Fix:** per-instrument tick-value table (no raw scaling across contract classes); empirical slippage curve by size from `nt_executions`; cap recommended size at observed fill depth.

Until A1 + A2 are solved, the new score is **not trustworthy as a discovery objective.**

## 6. Phasing

- **Phase 0 — deploy-path fix (ship now, near-zero risk).** Add `winner_mode='pa'` filter; switch `refresh_bench.ts:1716` + RecommendPA to rank by `winner_firm_scores`. Flag `RALPH_FUNDED_RANKING=firm_table|legacy` (rollback = flip flag). Fixes the eval-winners-in-funded-seats bug. Bundle the #404 config fix + a per-firm `firm_configs.py` completeness audit (add `min_payout`, `split_first_limit`; fix `lock_drawdown_after`).
- **Phase 1 — firm-faithful rescoring layer (read-only).** Generalize the Bulenox experiment to all firms; backfill `funded_score` + `best_size_policy` into `winner_firm_scores` via `firm_score_worker.py`. **Includes the A1 + A2 fixes** (real distribution + nonlinear size). No live impact until Phase 0 points at it.
- **Phase 2 — discovery integration (gated, last; targets the LIFECYCLE objective per decision 2).** Wire the **lifecycle EV** objective (`P(pass eval) × E[funded extraction | post-eval state]`, risk-adjusted/time-discounted per §2) into discovery only after Phase 0/1 validate — this jointly optimizes eval+funded rather than the two independent `optimization_mode` workers today. Keep discovery firm-agnostic; firm-specialization stays in the rescoring layer → **no bandit reset** (decision 4). Shadow-score against **realized live payout receipts for ≥60 days**; cut over only when the new objective beats the old on realized (not simulated) $ extracted. Keep size a **runtime** decision; do not bake static optimal size into discovery.
  - **Bandit-reset revisit (decision 4 caveat):** once the lifecycle objective is proven, evaluate whether a deliberate bandit reset improves discovery. Operator's prior: likely marginal — strategies winning under the old objective probably also win on the rescored layer — and avoiding the ~weeks of warm-up is worth more. Revisit with data, do not reset preemptively.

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
| A3 | Payout-count ranking breeds tiny-edge "metronomes" over earners | ~~HIGH~~ **RESOLVED** | Decision 1: risk-adjusted $ extracted is the primary objective; payout-count is NOT a rank key → metronome incentive eliminated by construction |
| A4 | Firm-rule drift → confidently-wrong faithful model | HIGH | `FirmConfig` single source; version+date-stamp rules; drift alarm vs live payout receipts |
| A5 | From-scratch sweep ≠ live mid-stream optimal size | HIGH | Size as runtime decision; score strategies, size live |
| A6 | Low-freq strategies, consistency-reset, news lockouts, regime | MED | News/session modeling; low-freq carve-out; ≥2-regime stress |
| A7 | Phase 2 subtly-wrong objective steers discovery invisibly after bandit reset | HIGH (deferred) | Shadow ≥60d vs realized payouts; never reset bandit until new beats old on realized $ |

**Red Team steelman:** `survival × avg_total_extracted` is robust and hard to game; the eval-winners-in-funded-seats *deploy bug* is the real problem, not the formula. Fixing the deploy path may recover most of the value at near-zero risk — which is why it's Phase 0.

## 9. Decisions — RESOLVED (operator, 2026-05-28)

1. **Objective = risk-adjusted, time-discounted expected $ extracted (§2).** *"Payout count is high, but risk-adjusted $$ is the most important. I don't care if I get 1 payout with 10k or 10 payouts of 1k each — whatever is most likely to bring the maximum dollar amount from a given account before it's blown. There's some advantage to speed (a strategy that works this month may not next month), but total $$ extracted on a risk-adjusted basis is the gold standard."* → $ extracted is primary; speed is the time-discount; payout-count is a diagnostic, not a key.
2. **Correct fix, not minimum.** Phase 2 targets the single eval→funded **lifecycle EV** objective (§4 reframe #2, §6). The firm-faithful funded score is the stepping stone, not the end state.
3. **One strategy per account — multi-strategy is OUT OF SCOPE.** *"Gets too complex — not all backtested together, they may share down days and have extreme drawdown or other issues."* No portfolio-in-account; the consistency-smoothing upside is not worth the correlated-drawdown risk on un-jointly-tested strategies.
4. **No bandit reset — keep the rescoring-layer architecture.** *"If we have a rescoring layer we don't need the bandit reset... a reset may help discovery in the future, although the winning strategies found are likely also winners on the re-scored layer. Not having to rebuild the bandits is helpful, so let's stick with that."* → No reset; **revisit with data** once the lifecycle objective is proven (see §6 bandit-reset revisit), do not reset preemptively.

### Out of scope (consequences of the above)
- Multiple strategies per funded account (decision 3).
- Preemptive bandit/optimizer-state reset (decision 4).
- Baking contract size into the winner tuple — size is a runtime per-account policy (§4 reframe #1).

## 10. References
- Analyses: `MEMORY/WORK/20260528-pa-scoring-overhaul/analysis/{architect,redteam,firstprinciples}.md`
- Prototype: `engine/scripts/bulenox_payout_sizing_experiment.py` (branch `experiment/bulenox-payout-sizing`)
- Code: `apex.py` (`:1620,:1722,:1906`), `firm_configs.py` (`:850,:999`), `main.py` (`:1981,:2162,:2229`), `refresh_bench.ts` (`:550,:1709-1717`)
- Issues: #405 (epic), #404 (DD-lock config bug)
