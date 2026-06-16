# Copy-Trade Cross-Broker Slippage — Pre-Deployment Gate

> **Per-session extension (#599 Gate C, deferred):** for a NON-RTH deploy the
> floors must be measured per-session and ET-hour-stratified (not the all-hours
> silver-calibrated floors below), counting unfilled + fill-then-instant-stop
> signals (survivorship). `n<30` = fail-closed. See
> [14-NONRTH-DEPLOY-GATES.md](14-NONRTH-DEPLOY-GATES.md).

**Issue:** [#196](https://github.com/jdrolls/ralph-trades-v3/issues/196)
**Date:** 2026-05-07
**Status:** Active rule — applies to all future prop deployments.

---

## Why this rule exists

On 2026-05-07, Crimson Defender (s92, donchian SI 5m, sl_ticks=2, tp_ticks=35) ran on `SimCT-Bulenox-2 → BX-M103090052061`. The sim master entered short on silver and rode it down 2.03 points (+$10,150 unrealized at peak). The PA follower entered the same trade 148 ticks worse (sim 81.88, PA 81.14) and was stopped out 248 milliseconds later for ~-$75.

This was not a one-off. Sixty days of `nt_executions` show that SI cross-broker entry-slippage between CrossTrade sim and Rithmic PA is **structural across n=8 paired SI trades**: median 35.5 ticks worse for the PA, P95 130.5 ticks worse, max 148 ticks. (Sample is small — directional signal, not statistically definitive on its own. The structural argument rests on every other instrument showing median 0 across the same 60-day query, which is a stronger comparator than the SI numbers alone.)

**Cross-broker slippage by instrument root** (`nt_executions`, last 60 days, sim ↔ non-sim follower entries paired within 5 seconds, ticks worse for the PA in trade direction):

| root | n | median ticks | P95 ticks | tick_value $ | median $ on 1 contract |
|------|---|--------------|-----------|--------------|------------------------|
| **SI** | **8** | **35.5** | **130.5** | **$25** | **$888** |
| GC | 28 | 0.0 | 3.0 | $10 | $0 |
| MES | 25 | 0.0 | 3.4 | $1.25 | $0 |
| MCL | 161 | 0.0 | 4.0 | $1 | $0 |
| MNQ | 28 | 0.0 | 1.0 | $0.50 | $0 |
| ES | 74 | 0.0 | 1.0 | $12.50 | $0 |
| MYM | 81 | 0.0 | 8.0 | $0.50 | $0 |
| M2K | 40 | 0.0 | 0.0 | $0.50 | $0 |
| QM | 26 | 0.0 | 0.0 | $1.70 | $0 |

SI is the only instrument with non-trivial cross-broker slippage. The other roots' median-0 baseline is what makes silver's 35.5-tick median a structural outlier rather than a small-sample artifact.

The math (per-contract, on Bulenox 50K with $2,500 daily loss limit):

| SL width | Single-trade risk | Result |
|----------|-------------------|--------|
| 5–20 ticks | $125–$500 | Below median slippage (35.5 ticks). Follower stops out almost instantly. |
| 50 ticks | $1,250 | Covers median, fails P95. Half of trades still impossible. |
| 130+ ticks (covers P95) | **130.5 × $25 × 1 = $3,263** | **Exceeds Bulenox 50K daily loss limit ($2,500).** Account blown in one trade. |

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

**Why `status='closed'` is sufficient to detach the follower:** the engine's executor reads follower accounts from `prop_farm_accounts` at strategy load time via the query at `engine/src/live/executor.py:267-275`, which filters `status IN ('eval','eval_passed','pa_pending','pa_active','funded','payout_received')`. Setting `status='closed'` removes the row from that filter, so on the executor's next 60-second strategy reload the BX follower is no longer in `LiveStrategy.follower_accounts` and CrossTrade copy-trade replication for that strategy stops at the engine boundary. Same mechanism CLAUDE.md gotcha #74 (V4.1.28) describes for follower-divergence detection.

---

## Re-enabling silver

If/when one of the following becomes true, this rule unblocks:

1. **Limit-order entry support** in the backtester + executor (eliminates entry-side slippage)
2. **Single-broker direct deployment** (own-capital phase 3) where there is no copy-trade leg
3. **Different broker pair** (not CrossTrade-sim vs Rithmic-Bulenox) where the slippage is measurably below the gate

Re-evaluation requires a fresh 30-day cross-broker slippage measurement on the candidate account/firm pair, not historical Bulenox data.

---

## Per-session, survivorship-aware variant (Gate C, #635)

For NON-RTH session deployment (EPIC #595 P2), the two floors above are applied
**per ET hour** (not all-hours) and against a **survivorship-aware** sample, because
the silver-calibrated all-hours floor does NOT transfer to thin overnight hours.

`scripts/session_slippage_record.py` measures one sim/bench seat's candidate window and
persists a `session_slippage_records` row. Beyond the both-filled-within-5s pairs that
`session_slippage_check.py` (#597) measures, it counts the adverse signals naive pairing
hides — **unfilled** (`nt_rejection_events`) and **fill-then-instant-stop**
(`live_positions` opened+closed within seconds at a loss) — as `survivorship_rate`. A
window over the survivorship cap fails even when the surviving pairs look clean (the
2026-05-07 silver killer). `n<30` in-window samples = fail-closed (no record → blocked).
Note: the issue named a `signal_emit` table; none exists (journalctl marker only), so
these durable rejection/instant-stop sources stand in. See
[14-NONRTH-DEPLOY-GATES.md](14-NONRTH-DEPLOY-GATES.md) → "Gate C".

**Tight-stop floor (Gate D, #636).** Floor 1 above (`sl_ticks ≥ 2 × median`) is calibrated
to silver's ~35-tick median and is too loose for the 4–8-tick stops common in thin non-RTH
hours. For NON-RTH deploys a stricter, window-scoped tight-stop floor applies on top:
`sl_ticks > K × (in-window **P95** entry slip + spread)`, K ≥ 2, using Gate C's per-window
`p95_ticks` (NOT the all-hours floor). Spread is not a measured series, so a conservative
1-tick structural minimum stands in. See
[14-NONRTH-DEPLOY-GATES.md](14-NONRTH-DEPLOY-GATES.md) → "Gate D".

## Related

- Issue [#196](https://github.com/jdrolls/ralph-trades-v3/issues/196) — original report
- CLAUDE.md gotcha #74 (V4.1.28 follower divergence — different failure mode, same family)
- Issue [#102](https://github.com/jdrolls/ralph-trades-v3/issues/102) — original follower-divergence detection
- `docs/prop-farming/09-FIRM-VERIFICATION-GATE.md` — companion firm-level gate
