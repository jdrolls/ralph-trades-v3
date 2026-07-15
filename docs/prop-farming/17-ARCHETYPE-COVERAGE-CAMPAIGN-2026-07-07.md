# Archetype-Coverage Campaign — 2026-07-07

Issue: #696  
Lane: safe — read-only analysis and enrollment plan only; no production live-executor deploy, no service restart, no live order-path mutation, no live row write.

## Executive summary

The current L2 archetype pool is still not promotable: the latest shadow run has **0 verified archetype keys** and **0 inheritable rows**. The fastest safe move is not to flip inheritance or weaken gates; it is to enroll a deliberately diverse verification cohort that adds real-signal fills to under-covered execution archetypes.

This plan selects candidates from **edge-validated winners only**, excludes inactive instruments, excludes already-active bench/live winners, uses the #698 per-firm instrument matrix as a hard validity filter, and dry-run verifies every proposed command through the guarded `enroll-verification-cohort` path. Because this run is in the safe lane, the deliverable is a ranked plan plus approval commands — not auto-enrollment.

## Source probes

Run time: 2026-07-07 19:48 MDT

Read-only probes used:

- `gh issue view 696`, `gh issue view 695`, `gh issue view 698`, `gh issue view 723`
- `ssh ralph-live "PGPASSWORD=ralph psql ..."` against `current_database()=ralph`, `inet_server_port()=5432`
- Latest `archetype_shadow_verdicts.run_at = 2026-07-07 20:07:17.855826`
- Canonical matrix: `engine/src/core/firm_instrument_matrix.py`
- Coverage picker source: `scripts/refresh_bench.ts` (`runCoverageEnrollment`, `enroll-verification-cohort`)
- Guard dry-runs: `PATH=${HOME}/.bun/bin:${PATH} bun scripts/refresh_bench.ts enroll-verification-cohort ... --dry-run --json`

## Current L2 archetype coverage

Latest shadow run:

| Metric | Value |
|---|---:|
| Shadow rows | 264 |
| Distinct archetypes | 80 |
| Verified archetype keys | 0 |
| Inheritable rows | 0 |
| Inherit-pending rows | 0 |

Closest / most useful current archetypes:

| Archetype key | Seats | Winners | Pooled matched | Regimes | Distinct seats | Verified seats | Gap |
|---|---:|---:|---:|---:|---:|---:|---|
| `ES|standard|type:trend_mtf|mid` | 30 | 10 | 688 | 1 | 26 | 3 | Needs second regime; do not weaken gate. |
| `RTY|standard|stop_breakout|tight` | 17 | 8 | 42 | 3 | 4 | 1 | Needs more verified seats. |
| `MNQ|standard|stop_breakout|wide` | 9 | 8 | 210 | 3 | 6 | 0 | Needs verified seats. |
| `NQ|standard|limit_revert|wide` | 13 | 7 | 188 | 2 | 8 | 0 | Needs verified seats. |
| `CL|standard|stop_breakout|tight` | 16 | 3 | 147 | 2 | 8 | 0 | Needs verified seats; current CL/QM candidates roll within 14 days. |
| `GC|standard|stop_breakout|wide` | 7 | 5 | 67 | 3 | 4 | 0 | Needs verified seats. |
| `NQ|standard|type:stoch_pop|wide` | 5 | 4 | 48 | 2 | 2 | 0 | Needs distinct seats + verified seats. |
| `ES|standard|limit_scalp|tight` | 2 | 2 | 2 | 1 | 1 | 0 | Thin scalping coverage. |

## Missing / under-covered families

Current testing and shadow evidence remain breakout-heavy. The plan deliberately adds:

- **Volatility:** `bb_squeeze`, `keltner`
- **Mean-reversion / scalping:** `grid_scalp`, `micro_scalp`
- **Trend:** `trend_mtf` outside the already-crowded ES standard-mid archetype
- **Momentum/time-based:** `stoch_pop` with real-signal but no verified seats
- **Breakout:** only where an archetype is already close to verification or opens a different instrument/band

## Diversity and firm-validity constraints

Applied constraints:

- Candidate must be `winners.edge_status = 'edge_validated'`.
- Candidate instrument must be `instruments.active = true`.
- Candidate winner must not already be active in `forward_test_bench.status IN ('testing','graduated')`.
- Candidate winner must not already have an enabled `live_strategies` row.
- Candidate root must be `allowed` for the target firm in `engine/src/core/firm_instrument_matrix.py`.
- Unknown firm/instrument cells are not selected in this safe-lane plan.
- Candidate must pass the guarded dry-run path: stop-loss floor, contract-roll, live-account, blown-recently, and free-seat checks.
- Existing concentration was inspected before ranking. Apex is already heavy `donchian`/`MNQ`; this plan avoids adding Apex MNQ and prefers Apex metal/scalp/volatility keys.
- Synthetic/pre-market test-trade evidence is not counted. The plan targets real-signal L2 evidence via bench fills; any PreMarketCheck/order-path tests remain order-path smoke only.

## Ranked enrollment plan — dry-run verified

| Rank | Firm | Winner ID | Strategy | Instrument | Archetype key | Current pool | Dry-run result | Why this fills the gap |
|---:|---|---|---|---|---|---|---|---|
| 1 | apex | `9145346a-a243-4ce7-b556-76dea61e1f01` | `grid_scalp` | `GC.v.0` | `GC|standard|limit_scalp|mid` | 0 matched / 0 regimes / 0 verified seats | would enroll | High-frequency scalp archetype; Apex metals allowed by #698. |
| 2 | apex | `66a20c8d-bcd9-49b1-b35d-3be495f68a5c` | `stoch_pop` | `MGC.v.0` | `MGC|standard|type:stoch_pop|wide` | 12 matched / 3 regimes / 0 verified seats | would enroll | Momentum/time-based metal coverage with existing pooled evidence. |
| 3 | apex | `23409222-2cc4-443a-82df-a61cec321108` | `orb` | `YM.v.0` | `YM|standard|stop_breakout|wide` | 71 matched / 1 regime / 0 verified seats | would enroll | Adds YM breakout evidence without adding more Apex MNQ. |
| 4 | apex | `e1920d63-b2da-456a-a89f-50cce911e5f4` | `orb` | `HG.v.0` | `HG|standard|stop_breakout|tight` | 1 matched / 1 regime / 0 verified seats | would enroll | Adds Apex-valid HG tight-breakout coverage. |
| 5 | bulenox | `979fd118-018c-4be9-b9da-2f5d69713829` | `orb` | `ES.v.0` | `ES|standard|stop_breakout|tight` | 38 matched / 3 regimes / 0 verified seats | would enroll | Under-covered ES breakout key; passes stop-floor where earlier ES candidate failed. |
| 6 | bulenox | `359a0ab5-9b68-4bc7-82e6-692bd3f644ea` | `bb_squeeze` | `NQ.v.0` | `NQ|standard|limit_revert|wide` | 188 matched / 2 regimes / 0 verified seats | would enroll | High-evidence volatility/limit-revert archetype needs verified seats. |
| 7 | bulenox | `636e3776-2272-4619-828b-6d7b27ce2b97` | `stoch_pop` | `NQ.v.0` | `NQ|standard|type:stoch_pop|wide` | 48 matched / 2 regimes / 0 verified seats | would enroll | Momentum/time-based coverage with existing real-signal depth. |
| 8 | bulenox | `97df1450-9651-4cf3-9496-9928c2a02791` | `donchian` | `SI.v.0` | `SI|standard|stop_breakout|tight` | 5 matched / 2 regimes / 0 verified seats | would enroll | Metals breakout coverage; SI allowed for Bulenox in #698 matrix. |
| 9 | bulenox | `5e506fbc-bc4a-4684-b7ef-ba72ba06e857` | `micro_scalp` | `ES.v.0` | `ES|standard|limit_scalp|tight` | 2 matched / 1 regime / 0 verified seats | would enroll | Adds scaler evidence without sub-floor override. |
| 10 | bulenox | `fc961db7-43b9-4800-9f1d-8a68d4351705` | `keltner` | `NQ.v.0` | `NQ|micro|type:keltner|tight` | 0 matched / 0 regimes / 0 verified seats | would enroll | Volatility coverage on NQ micro key. |
| 11 | tradeify | `23409222-2cc4-443a-82df-a61cec321108` | `orb` | `YM.v.0` | `YM|standard|stop_breakout|wide` | 71 matched / 1 regime / 0 verified seats | would enroll | Tradeify-valid YM breakout; second firm may be used if Apex seats are reserved. |
| 12 | tradeify | `8a654b0b-402a-4a6c-b9b4-d642c0978f2b` | `grid_scalp` | `YM.v.0` | `YM|micro|limit_scalp|tight` | 0 matched / 0 regimes / 0 verified seats | would enroll | Adds YM micro-scalp path to Tradeify. |
| 13 | tradeify | `8cc1b525-407a-482d-bdce-b36a788e7d77` | `trend_mtf` | `ES.v.0` | `ES|micro|type:trend_mtf|tight` | 0 matched / 0 regimes / 0 verified seats | would enroll | Trend multi-timeframe micro ES coverage. |
| 14 | goat | `0280eaba-609f-4879-b9e5-f8a7780bb465` | `trend_mtf` | `MGC.v.0` | `MGC|standard|type:trend_mtf|mid` | 0 matched / 0 regimes / 0 verified seats | would enroll | Adds Goat-valid MGC trend coverage. |

## Guard-rejected candidates worth knowing

These were plausible by coverage math but rejected by the real guarded dry-run path, so they are intentionally **not** in the final cohort:

| Winner ID | Firm | Strategy / instrument | Rejection |
|---|---|---|---|
| `c984ef5f-22d1-498b-89ee-3f01f89d263c` | bulenox/tradeify | `orb` / `RTY.v.0` | `sub_sl_floor` or `blown_within_30d` depending firm. |
| `8a6bb222-f170-4583-8e30-fcb2bf451df2` | tradeify | `orb` / `ES.v.0` | `sub_sl_floor`. |
| `06e5f920-12a7-457b-bd4d-e45354a50229` | tradeify | `donchian` / `CL.v.0` | Contract rolls within 14 days. |
| `30fbd6d0-3be1-43f3-9eeb-a811c0bf8ec3` | tradeify | `trend_mtf` / `QM.v.0` | Contract rolls within 14 days. |
| `1ed9c646-bc87-4d2a-81a3-86c0be35646d` | apex/bulenox | `grid_scalp` / `GC.v.0` | `sub_sl_floor`. |
| `5fbad75b-050e-4f6e-8c93-a853fcb4e40c` | apex | `keltner` / `PL.v.0` | `sub_sl_floor`. |
| `e6ed75bc-0f8b-46fb-8976-067e7e450a68` | apex | `orb` / `YM.v.0` | `sub_sl_floor`. |

## Enrollment commands for approval

Dry-run verified commands are below. The `PATH=...` prefix is required in non-interactive SSH shells on `ralph-live` because Bun is installed under `${HOME}/.bun/bin` and is not on the default SSH PATH.

```bash
# Apex cohort — 4/4 dry-run would enroll
PATH=${HOME}/.bun/bin:${PATH} bun scripts/refresh_bench.ts enroll-verification-cohort \
  --firm apex \
  --winners 9145346a-a243-4ce7-b556-76dea61e1f01,66a20c8d-bcd9-49b1-b35d-3be495f68a5c,23409222-2cc4-443a-82df-a61cec321108,e1920d63-b2da-456a-a89f-50cce911e5f4 \
  --dry-run --json

# Bulenox cohort — 6/6 dry-run would enroll
PATH=${HOME}/.bun/bin:${PATH} bun scripts/refresh_bench.ts enroll-verification-cohort \
  --firm bulenox \
  --winners 979fd118-018c-4be9-b9da-2f5d69713829,359a0ab5-9b68-4bc7-82e6-692bd3f644ea,636e3776-2272-4619-828b-6d7b27ce2b97,97df1450-9651-4cf3-9496-9928c2a02791,5e506fbc-bc4a-4684-b7ef-ba72ba06e857,fc961db7-43b9-4800-9f1d-8a68d4351705 \
  --dry-run --json

# Tradeify cohort — 3/3 dry-run would enroll
PATH=${HOME}/.bun/bin:${PATH} bun scripts/refresh_bench.ts enroll-verification-cohort \
  --firm tradeify \
  --winners 23409222-2cc4-443a-82df-a61cec321108,8a654b0b-402a-4a6c-b9b4-d642c0978f2b,8cc1b525-407a-482d-bdce-b36a788e7d77 \
  --dry-run --json

# Goat cohort — 1/1 dry-run would enroll
PATH=${HOME}/.bun/bin:${PATH} bun scripts/refresh_bench.ts enroll-verification-cohort \
  --firm goat \
  --winners 0280eaba-609f-4879-b9e5-f8a7780bb465 \
  --dry-run --json
```

If the dry-runs remain green and a write-capable lane approves enrollment, remove `--dry-run` only for the chosen cohort. That action writes `forward_test_bench` and enabled `live_strategies` bench rows, so it is intentionally outside this safe-lane run.

## Verification cadence after enrollment

After approval/enrollment in a write-capable lane:

1. Let bench rows accrue real fills for at least one full market session.
2. Run the normal per-seat execution verifier.
3. Run the archetype verifier; it publishes current verdicts and performs guarded inheritance.
4. Re-run the accumulator proof report as a fleet-fidelity monitor.
5. If results are anomalous, set `RALPH_ARCHETYPE_INHERITANCE_ENABLED=0` before the next run and investigate.

Read-only check commands:

```bash
# Current shadow summary
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \
  \"SELECT max(run_at), count(DISTINCT archetype_key), count(DISTINCT archetype_key) FILTER (WHERE archetype_status='archetype_verified') FROM archetype_shadow_verdicts WHERE run_at=(SELECT max(run_at) FROM archetype_shadow_verdicts);\""

# Proof gate, read-only, on discovery host when explicitly running verification
ssh ralph-discovery 'cd ${HOME}/live/ralph-trades-v3 && engine/.venv/bin/python scripts/prove_archetype_accumulator.py'
```

## Decision notes

- **No auto-enrollment in this PR:** safe-lane explicitly forbids live row mutations. `enroll-verification-cohort` writes `forward_test_bench` and enabled `live_strategies` bench rows when not dry-run.
- **No gate weakening:** the nearest key (`ES|standard|type:trend_mtf|mid`) already has matched trades and verified seats but only one regime. Lowering `pooled_regimes` would be a money-path gate weakening, not a coverage campaign.
- **No synthetic evidence counted:** synthetic/pre-market tests can prove webhook/order-path plumbing, but they never count toward real-signal L2 archetype verification.
- **Unknown firm cells excluded:** mffu/lucid candidates exist in `forward_test_bench`, but the #698 matrix has no allowed overrides for those firms; this plan does not spend verification capacity there until operator evidence moves cells out of `unknown`.
