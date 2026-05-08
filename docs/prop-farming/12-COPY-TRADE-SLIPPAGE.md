# Copy-Trade Cross-Broker Slippage — Pre-Deployment Gate

**Issue:** [#196](https://github.com/jdrolls/ralph-trades-v3/issues/196)
**Date:** 2026-05-07
**Status:** Active rule — applies to all future prop deployments.

---

## Why this rule exists

On 2026-05-07, Crimson Defender (s92, donchian SI 5m, sl_ticks=2, tp_ticks=35) ran on `SimCT-Bulenox-2 → BX-M103090052061`. The sim master entered short on silver and rode it down 2.03 points (+$10,150 unrealized at peak). The PA follower entered the same trade 148 ticks worse (sim 81.88, PA 81.14) and was stopped out 248 milliseconds later for ~-$75.

This was not a one-off. Sixty days of `nt_executions` show that SI cross-broker entry-slippage between CrossTrade sim and Rithmic PA is **structural**: median 35.5 ticks worse for the PA, P95 130.5 ticks worse, max 148 ticks. Every other instrument we trade — GC, MES, MCL, MNQ, ES, MYM, M2K, QM — shows median 0 ticks across the same query window. Silver is uniquely affected.

The math:

| SL width | Result |
|----------|--------|
| 5–20 ticks | Below median slippage (35.5). Follower stops out almost instantly. |
| 50 ticks | Covers median, fails P95. Half of trades still impossible. |
| 130+ ticks (covers P95) | $3,263 single-trade risk on SI. **Exceeds Bulenox 50K daily loss limit ($2,500).** Account blown in one trade. |

There is no SL width that simultaneously absorbs cross-broker slippage **and** fits inside the prop firm's daily loss limit. Silver doesn't work on copy-trade prop deployment. Period.

---

## Rule — Pre-Deployment Cross-Broker Slippage Gate

**Before any new instrument is deployed to a prop follower account, verify:**

1. **Slippage measurement period.** ≥30 trading days of paired sim+follower fills in `nt_executions`, OR pre-deployment test trades on the candidate account.
2. **Floor 1 — SL width vs median slippage.** Strategy's `sl_ticks` MUST be at least **2× median cross-broker slippage** for the instrument. (Median is the robust number — outliers in the mean are query artifacts.)
3. **Floor 2 — P95 single-trade risk vs DLL.** `p95_slippage_ticks × tick_value × contract_size` MUST be ≤ **50% of the firm's daily loss limit** for that account size. The DLL is a per-day envelope; one bad fill must not consume more than half of it.
4. **Veto.** If either floor fails, the strategy is **sim-only** for that account / firm pair. The sim master may keep running for discovery; the follower stays detached.

Same query, gated:

```sql
WITH entries AS (
  SELECT account, side, price, nt_time,
         SPLIT_PART(instrument, ' ', 1) AS root
  FROM nt_executions
  WHERE classification IN ('matched_order','matched_position','mirror')
    AND nt_time >= NOW() - INTERVAL '30 days'
),
paired AS (
  SELECT s.root,
    CASE
      WHEN s.side='Long'  THEN ROUND((f.price - s.price) / <tick_size>)
      WHEN s.side='Short' THEN ROUND((s.price - f.price) / <tick_size>)
    END AS slip_ticks
  FROM entries s
  JOIN entries f
    ON f.account != s.account
   AND ABS(EXTRACT(EPOCH FROM (s.nt_time - f.nt_time))) < 5
   AND f.side = s.side
   AND s.account LIKE 'SimCT-%'
   AND f.account NOT LIKE 'SimCT-%'
   AND f.account NOT LIKE 'SimRalph-%'
)
SELECT root,
  COUNT(*)                                                        AS n,
  ROUND(percentile_cont(0.5)  WITHIN GROUP (ORDER BY slip_ticks), 1) AS median,
  ROUND(percentile_cont(0.95) WITHIN GROUP (ORDER BY slip_ticks), 1) AS p95
FROM paired
WHERE slip_ticks IS NOT NULL
GROUP BY root;
```

(Tick size per root: SI/SIL 0.005, NG 0.001, MNG 0.005, HG/MHG 0.0005, GC/MGC 0.10, CL/MCL 0.01, default 0.25.)

---

## What this rule does NOT cover

- **Single-broker direct deployment** (own-capital phase 3): cross-broker slippage doesn't apply. Silver may still be valid here.
- **Limit-order entry** (option 2 from issue #196): if backtester gains support for limit-entry semantics, the slippage problem disappears because both accounts wait for the same price. Reassess silver under that model.
- **Other thin-tick high-vol instruments** (NG, HG, PL): no current copy-trade pairs to measure. Check before any future deployment.

---

## Action taken on 2026-05-07

| Layer | Change | Reason |
|-------|--------|--------|
| `instruments.active` | `SI.v.0` → `false` | Stop discovery from generating new SI strategies |
| `live_strategies.is_enabled` | `id=92` (Crimson Defender) → `false` | Stop live signal flow on the only deployed SI strategy |
| `prop_farm_accounts.status` | `id=12` (`BX-M103090052061`) → `closed` | Detach Bulenox PA follower from copy-trade replication |
| `notes` | Append slippage-removal note | Audit trail |

`SIL.v.0` was already inactive — no change.

`scripts/migrate_2026-05-07_pull-silver-deployment.sql` is the idempotent migration that captures the change. Run on dora after the PR merges (or any time after the position is flat).

---

## Re-enabling silver

If/when one of the following becomes true, this rule unblocks:

1. **Limit-order entry support** in the backtester + executor (eliminates entry-side slippage)
2. **Single-broker direct deployment** (own-capital phase 3) where there is no copy-trade leg
3. **Different broker pair** (not CrossTrade-sim vs Rithmic-Bulenox) where the slippage is measurably below the gate

Re-evaluation requires a fresh 30-day cross-broker slippage measurement on the candidate account/firm pair, not historical Bulenox data.

---

## Related

- Issue [#196](https://github.com/jdrolls/ralph-trades-v3/issues/196) — original report
- CLAUDE.md gotcha #74 (V4.1.28 follower divergence — different failure mode, same family)
- Issue [#102](https://github.com/jdrolls/ralph-trades-v3/issues/102) — original follower-divergence detection
- `docs/prop-farming/09-FIRM-VERIFICATION-GATE.md` — companion firm-level gate
