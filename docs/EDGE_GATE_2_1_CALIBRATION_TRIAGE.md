# `edge_validate/2.1` calibration triage — issue #1496

**Verdict: the gate is not miscalibrated. The premise of #1496 is refuted by live data.**

All figures below were read from the money-path database on ralph-live (`ralph`, port 5432)
read-only on 2026-08-09. Every query is reproducible; the query is given with each finding.

---

## TL;DR

| # | Issue claim | Verdict | Evidence |
|---|---|---|---|
| 1 | `edge_validate/2.1` is miscalibrated | **REFUTED** | 2.1's expectancy estimate is ~7.8× more accurate than the prior gate's, measured against 912 realized live trades |
| 2 | "0% → 96% rejection" is a step change | **REFUTED — it is a selection artifact** | All 4,721 rescored winners were selected *because* they were `edge_validated`. The "0%" is definitional, not a measurement |
| 3 | Prior verdicts came from a different (unrecorded) fill model | **REFUTED** | `edge_prior_fill_model` and `edge_fill_model` are the same value on all 4,721 rows |
| 4 | The `MASS_REJECTION` tripwire was silent | **REFUTED — it fired and delivered** | Two `edge_validate_mass_rejection` rows in `alert_fires`, `delivered=t`, the first at 2026-08-07 01:35:43 UTC — 2h24m *before* the crash loop began |
| 5 | The guard weaponises a demotion into an outage | **CONFIRMED — and it is the real defect** | Fixed by `scripts/migrate_2026-08-09_1496_guard_promotion_only.sql` |
| 6 | This batch may have consumed the #1473 one-shot appeal | **REFUTED — no appeal was spent** | `edge_appeal_count = 0` on all 4,721 rows |

The issue correctly identified **one** genuine defect (the guard), and the write-up's own
caution about invalid decomposition was well-placed. But the headline — a miscalibrated
gate — does not survive contact with the live data.

---

## 1. Is `edge_validate/2.1` calibrated? (AC1)

The book's live seats have been trading continuously, so we do not have to argue about
which gate *sounds* right — we can score both gate generations against realized money.

```sql
WITH seat AS (
  SELECT ls.id, w.edge_prior_oos_expectancy AS prior_exp, w.oos_expectancy AS new_exp,
         count(lp.id) AS n, avg(lp.realized_pnl) AS live_avg
    FROM live_strategies ls JOIN winners w ON w.id = ls.winner_id
    LEFT JOIN live_positions lp ON lp.live_strategy_id = ls.id AND lp.realized_pnl IS NOT NULL
   WHERE ls.role = 'live' AND ls.is_enabled
   GROUP BY 1,2,3 HAVING count(lp.id) > 0)
SELECT sum(n) AS live_trades,
       sum(n*live_avg)/sum(n)  AS realized_per_trade,
       sum(n*prior_exp) FILTER (WHERE prior_exp IS NOT NULL)
         / sum(n)       FILTER (WHERE prior_exp IS NOT NULL) AS pre20_gate_predicted,
       sum(n*new_exp)/sum(n)   AS gate21_predicted
  FROM seat;
```

| Live trades | **Realized** per trade | `edge_validate/pre-2.0?` predicted | `edge_validate/2.1` predicted |
|---|---|---|---|
| 912 | **$24.85** | $168.35 | $6.54 |

- The **prior** gate over-predicted realized per-trade P&L by **$143.50 (6.8×)**.
- **2.1** under-predicts by **$18.31 (3.8×)**.
- 2.1's absolute error is **~7.8× smaller**.

2.1 is conservative — it under-states live edge — which is the correct direction of bias for
a gate that decides what may trade real money, and is consistent with the rest of
`edge_validate.py` (pessimistic slippage tier, worst-case TP fill, fail-safe DEFER on every
uncomputable mark). **What the data does not support is the claim that 2.1 is wrong.** It
says the *prior* verdicts were the miscalibrated ones, and that they had been miscalibrated
for as long as the pre-2.0 gate was writing them.

### Was it #1471's clustered bootstrap?

No. Two independent reasons:

1. **The CI method cannot move the point estimate.** A bootstrap's mean *is* the sample mean
   regardless of resampling unit. Yet on the rejected cohort `oos_expectancy` fell from
   **+235.52 to −5.28** — a sign flip in the estimate itself, which no CI method can cause.
2. **`compute_expectancy_ci` returns `min(ci_low_clustered, ci_low_iid)`**
   (`scripts/edge_validate.py`). It is deliberately one-directional: it can only reject more,
   never validate more. So it can be an *accelerant*, never the cause of an expectancy
   collapse.

```sql
SELECT edge_status, count(*), avg(edge_prior_oos_expectancy), avg(oos_expectancy),
       avg(edge_prior_oos_ci_low), avg(oos_ci_low), avg(edge_prior_oos_n), avg(oos_trade_count)
  FROM winners WHERE edge_rescore_batch = 'rescore-1474-apply' GROUP BY 1;
```

| verdict | n | prior exp | new exp | prior ci_low | new ci_low | prior OOS n | new OOS n |
|---|---|---|---|---|---|---|---|
| `edge_validated` | 212 | +143.19 | +66.49 | +80.83 | +29.06 | 363 | 397 |
| `edge_rejected` | 4,480 | +235.52 | **−5.28** | +138.95 | −64.36 | 358 | 543 |
| `discovered` | 29 | +176.48 | −20.84 | +48.42 | −82.76 | 81 | 160 |

And the gate that actually fired:

```sql
SELECT CASE WHEN oos_ci_low IS NULL THEN 'null_ci'
            WHEN oos_ci_low <= 0 THEN 'gate3_ci_le_zero'
            ELSE 'gate4or5_baseline_or_bound' END, count(*)
  FROM winners WHERE edge_rescore_batch = 'rescore-1474-apply' AND edge_status = 'edge_rejected'
 GROUP BY 1;
```

3,951 of 4,480 (88%) rejected at gate 3 (`ci_low <= 0`) — but with a cohort mean of −5.28,
those samples had a *negative point estimate*. They do not need a wide interval to fail;
they fail because the measured edge is gone under the extended window.

### Reproduced, not asserted

`scripts/test_edge_validate_1496_calibration.py` re-runs `decide_edge_verdict` over the
frozen persisted numbers for all 18 money-path seats in the batch. **All 18 verdicts
reproduce exactly from their own inputs**, and every rejected seat has `ci_low <= 0` — they
fell at the CI gate, not the expectancy-bound gate. **9 of the 15 rejected seats have a
non-positive point estimate**, which no CI method of any width can rescue.

The same file measures #1471 directly on 1,000+ trade series, which is what the issue asked
for. Two results, and the second one is *not* a clean exoneration:

| 1,200-trade series | i.i.d. `ci_low` | shipped `ci_low` |
|---|---|---|
| homogeneous day means | −0.6667 | −0.6667 (clustered bound discarded by `min()`) |
| heterogeneous day means | **+1.5500** | **−17.3729** |

On the homogeneous shape the memory note warns about, clustering *is* narrower — and
`min(clustered, iid)` throws that away, so the gate does not loosen. But on a
**day-heterogeneous** high-n series clustering widens enough to flip `+1.55` (validate) to
`−17.37` (reject). **So #1471 genuinely can turn a validation into a rejection on 1,000+
trade series**, and on a book whose OOS windows span real regime variation it will do so
more often than not. That is the change working as designed — it is one-directional by
construction (verified across five high-n shapes: the clustered path never raises `ci_low`)
— but it is fair to say #1471 is an *accelerant* of this batch's rejection count. What it
cannot be is the *cause*: it does not touch the point estimate, and the cohort's point
estimate went +235.52 → −5.28.

**Not a fill-model change either.** The issue's point 3 assumed both sides of the comparison
were untrusted because `edge_prior_fill_model` carries the inferred-marker `?`. The inferred
value turns out to equal the current one:

```sql
SELECT edge_fill_model, edge_prior_fill_model, count(*)
  FROM winners WHERE edge_rescore_batch = 'rescore-1474-apply' GROUP BY 1,2;
--  pessimistic+conservative_tp | pessimistic+conservative_tp? | 4721
```

The `?` marks provenance that was *inferred*, not a model that was *different*.

---

## 2. Explaining the 0% → 96% step change (AC2)

There was no step change. **The comparison is between a selected pool and an unselected
re-score of it.**

```sql
SELECT edge_prior_verdict, count(*) FROM winners
 WHERE edge_rescore_batch = 'rescore-1474-apply' GROUP BY 1;
--  edge_validated | 4721      ← 100%, by construction

SELECT CASE WHEN edge_prior_oos_ci_low <= 0 THEN 'prior_ci_le_0' ELSE 'prior_ci_gt_0' END, count(*)
  FROM winners WHERE edge_rescore_batch = 'rescore-1474-apply' GROUP BY 1;
--  prior_ci_gt_0 | 4721       ← 100%, also by construction
```

#1474 re-scores "the June-validated pool". Every row in it had `edge_prior_verdict =
edge_validated` and `edge_prior_oos_ci_low > 0` **because that is the definition of the pool**.
A prior rejection rate of 0% is therefore not a measurement of the old gate's selectivity —
it is a tautology. Comparing it to a fresh 95.5% and calling the difference a step change is
a conditioning error, not evidence of malfunction.

The book-wide rate settles it:

```sql
SELECT edge_status, count(*) FROM winners GROUP BY 1;
--  edge_rejected 20537 | discovered 14788 | edge_validated 273 | edge_rejected_final 11
```

### Why the expectancy itself collapsed — the pre-2.0 numbers were not measuring OOS

The selection argument explains the *rate*. It does not explain why the point estimate moved
+235.52 → −5.28, and attributing that to the extended window alone would be inference: the
window grew ~52% (358 → 543 trades), which would require the added trades to average about
**−$471/trade** to drag the mean that far. That is not credible.

The actual cause is measurable. Correlate each gate generation's "OOS" expectancy against the
winner's **discovery-time** (in-sample) per-trade P&L:

```sql
SELECT corr(edge_prior_oos_expectancy, net_profit / NULLIF(fresh_total_trades,0)) AS prior_vs_insample,
       corr(oos_expectancy,            net_profit / NULLIF(fresh_total_trades,0)) AS gate21_vs_insample
  FROM winners WHERE edge_rescore_batch = 'rescore-1474-apply' AND fresh_total_trades > 0;
```

| n | `corr(prior_OOS, in-sample)` | `corr(2.1_OOS, in-sample)` |
|---|---|---|
| 4,721 | **+0.786** | **−0.166** |

A genuine out-of-sample measurement of a *discovery-selected* population should be close to
**uncorrelated** with the in-sample number — regression to the mean is the entire reason OOS
testing exists. **+0.79 means the pre-2.0 "OOS" expectancy was largely re-measuring the
in-sample edge.** 2.1's is uncorrelated, which is what an honest OOS estimate looks like.

That single fact explains all three symptoms at once, with no appeal to edge decay:

- **the 0% rejection rate** — a gate scoring in-sample performance rejects almost nothing on a
  population that was selected for in-sample performance;
- **the 6.8× over-prediction** against realized live P&L (§1) — in-sample expectancy is exactly
  the number that does not survive contact with live execution;
- **the +235.52 → −2.15 shift** — it is not a collapse in edge, it is the difference between an
  in-sample number and an out-of-sample one. Mean discovery per-trade across the batch is
  **+$617.43**, against a prior "OOS" mean of **+$231.01** and a 2.1 mean of **−$2.15**.

Across the whole book the rejection rate among **decided** verdicts is
**20,537 / 20,810 = 98.7%**. The 4,721-winner pool re-scored at **95.5%** — *below* the
book's standing rate. Far from being an anomalous outlier, this batch brought a pool that had
been validated under an over-optimistic gate **into line with the rest of the book**. This is
also exactly what epic #1469 recorded ("98–99.8% rejection for three consecutive discovery
cohorts") — the anomaly was always the 4,721 survivors, not the rejections.

---

## 3. The `MASS_REJECTION` tripwire (AC4)

**The claim that it never fired is wrong.**

```sql
SELECT id, alert_type, severity, delivery_action, delivered, source, fired_at
  FROM alert_fires WHERE alert_type ILIKE '%edge%' ORDER BY fired_at;
```

| id | alert_type | severity | delivered | fired_at (UTC) |
|---|---|---|---|---|
| 493 | `edge_validate_mass_rejection` | WARNING | **t** | **2026-08-07 01:35:43** |
| 780 | `edge_validate_mass_rejection` | WARNING | **t** | 2026-08-07 20:55:49 |

It fired at 01:35:43 UTC and delivered — **2h24m before** the 04:00 `risk_daily_reset` that
started the crash loop. The alarm worked; what failed afterwards was the guard.

(The issue notes this was "unverified: I could not read the edge-validate journal (unit name
did not match `ralph-edge-validate`)". The unit is real, but it lives on **ralph-discovery**,
not ralph-live: `ralph-edge-validate.timer`, 23:45 UTC. Looking on the wrong box is what made
the alert look absent.)

### There *is* a real defect here, just not the one described

`scripts/edge-validate-wrapper.sh` computed `MASS_REJECT` unconditionally but sent the page
only inside the `if [ "$EXIT_CODE" -eq 0 ]` branch. On the **exit-124 timeout path** — which
the wrapper's own comments document as an *expected* nightly outcome ("healthy backlog-drain")
— the tripwire was grepped and then silently discarded. That directly contradicts
`_print_mass_rejection_tripwire`'s docstring, which explains that the block is emitted early
*precisely* so it survives the rc=124 kill. A timed-out run could bank 100+ rejections and
page nothing. The `🚨 KILL-SWITCH` page already gets this right and says so in its own comment.

**Fixed:** the mass-rejection page now sits alongside the kill-switch page, outside the
exit-code branch, and goes through a new `send_telegram_receipted` that writes an
`ALERT-RECEIPT ok|FAILED` line to the run log — so "did it even fire?" is answerable from the
log instead of reconstructed from `alert_fires` two days later. Regression coverage:
`scripts/test_edge_validate_wrapper.sh` case `timeout124_massreject`, which **fails against
the pre-fix wrapper** and passes after.

---

## 4. The guard (AC3) — the one confirmed defect

`live_strategies_verification_guard_fn()` evaluated its cross-product invariant on **every**
INSERT and **every** UPDATE of a `role='live' AND is_enabled` row. So the executor's routine
`UPDATE live_strategies SET daily_pnl = 0` was re-adjudicated against the winner's *current*
`edge_status`, and a nightly demotion turned unrelated bookkeeping into a trigger exception —
485 fatal restarts over ~9h.

**Fixed** in `scripts/migrate_2026-08-09_1496_guard_promotion_only.sql`: the invariant now runs
only on promotion-shaped writes (INSERT into live, a role/`is_enabled` move into live, a
verified-tier identity change, or an `execution_status` transition). Housekeeping passes
through.

Two things this deliberately gives up, both stated in the migration header:

1. A winner demoted **after** its seat went live no longer trips anything. Detection moves to
   the new `ft_live_seats_unvalidated_winner` view plus the L3 fidelity monitor.
2. The same narrowing applies to **grandfather TTL expiry** — it now raises only on a
   promotion-shaped write. (No live exposure: all 20 enabled seats are `execution_verified`,
   and the exemption does not lapse until 2026-09-13.) The view covers this case too.

Verified behaviourally against a real Postgres in
`scripts/__tests__/ft_guard_promotion_only.test.sh`: 16/16, including reproducing the original
crash against the **pre-fix** guard and a 6-case differential proving every write the guard
blocked before is still blocked.

---

## 5. Re-arming the invariant (AC5)

`ft_pipeline_config.invariant_enforced` has been **FALSE since 2026-08-07 12:55 UTC** — the
money-path guard is currently suspended. Re-arming it under the *old* guard immediately
recreates the crash loop, so the re-arm is performed **inside the same transaction** as the
guard fix. It takes effect when the migration is applied; there is no separate step to
forget.

---

## 6. Disposition of the demoted seats (AC6)

**Decision: do not mass-disable. Let per-seat live evidence retire them individually.**

17 of the 20 enabled seats now ride a non-`edge_validated` winner. Reasoning:

- The gate is trustworthy in aggregate (§1), but it is **conservative**: it predicted
  $6.54/trade against $24.85 realized. Treating a single conservative re-score as a
  liquidation trigger for 85% of the money-path book inverts the risk it is meant to manage.
- Per-seat realized P&L does **not** agree with a uniform "these are all dead" reading. Of the
  17, twelve are realizing positive per-trade P&L (seat 641 at **+$267/trade** against a 2.1
  estimate of −$17.7; 620 at +$131 against −$6.4; 491 at +$68 against −$2.9). Five are
  genuinely bleeding — 755 (−$61.6), 784 (−$24.1), 543 (−$22.7), 321 (−$5.7), 756 (−$320 on
  a single trade).
- The #1473 one-shot appeal is the mechanism the epic already designed for exactly this, and
  it is fully intact (§7).

Concretely: keep them enabled, watch them through `ft_live_seats_unvalidated_winner` and the
L3 fidelity monitor, and let the appeal path re-adjudicate each at ripeness. The five bleeding
seats are the ones to retire first, on their own live evidence — that is a per-seat decision
with a per-seat number behind it, not a book-wide reaction to one batch.

## 7. Voiding this batch's rejections (AC7)

**Moot — no appeal was consumed.**

```sql
SELECT coalesce(edge_appeal_count,0), count(*) FROM winners
 WHERE edge_rescore_batch = 'rescore-1474-apply' GROUP BY 1;
--  0 | 4721
```

The rescore wrote `edge_status` only; it did not touch `edge_appeal_count`. Every one of the
4,480 rejected winners still holds its single #1473 look. And per §1 the rejections are sound,
so voiding them would re-introduce the over-optimistic population the rescore corrected.
**Recommendation: void nothing.**

---

## What would change this conclusion

The live sample is 912 trades across 20 seats, and live seats are a survivor-selected
population — a genuinely adversarial reading of §1 is that we are scoring 2.1 against the
seats it was *least* wrong about. The measurement that would settle it is the #1473 appeal
overturn rate: `APPEAL_OVERTURN_KILL_SWITCH = 0.40` over `APPEAL_OVERTURN_MIN_SAMPLE = 50`
decided appeals. If 2.1 really is rejecting real edges at scale, the overturn rate is the
instrument that will say so with a bigger sample than this triage had, and the kill-switch
already pages CRITICAL when it does. That data does not exist yet; it accrues as appeals ripen.
