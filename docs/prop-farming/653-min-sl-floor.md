# Per-instrument minimum stop-loss floor (issue #653, Components 1–3)

**Status:** All three components shipped.
- Component 1 (deploy gate + canary): PR #655
- Component 2 (discovery hard-block): PR #653
- Component 3 (reject→flatten safety net): PR #659 (issue #658)

## Problem

A too-tight stop on a fast instrument (e.g. a 5-tick RTY/YM ORB) plus the ~3.5s order
round-trip latency means the market can move more than the stop distance adverse between
the entry fill and the protective-stop acceptance. The resolved stop then lands on the
**wrong side of the market** and NinjaTrader rejects it:

- `Buy stop ... can't be placed below the market` (long protective stop)
- `Sell stop ... can't be placed above the market` (short protective stop)

The position can then sit **naked** until reconcile catches it. This is the root cause
behind #574 (a 2-tick QM follower stop). The rejection is a function of **tightness vs.
latency**, not stop representation (we already send a relative tick offset, which NT
resolves to an absolute price and side-checks).

## The floor

A per-instrument minimum stop-loss floor, in ticks, derived **only** from data already on
the `instruments` table (no guessing, no un-measured latency term):

```
min_sl_ticks = GREATEST(
    4,                                              -- STRUCTURAL_MIN: no stop tighter
    CEIL( 2 * (slippage_pessimistic_ticks + 1) )    -- K=2 * (pessimistic entry slip + 1-tick spread)
)
```

- **K = 2** mirrors `engine/src/core/session_deploy_gate.py::DEFAULT_TIGHT_STOP_K` (the
  non-RTH Gate D #636). The latency-window adverse move over a 3.5s gap of continuous
  adverse drift can exceed a single-fill slip, so 2× the pessimistic entry slip is the
  conservative proxy until the latency-companion issue measures it directly.
- **+1 tick spread** = `DEFAULT_SPREAD_TICKS`, the structural minimum spread; it can only
  ADD to the floor.
- **#83 folded in automatically:** the cross-broker doctrine `sl_ticks >= 2 *
  median_cross_broker_slip` (median proxy = `slippage_ticks`) is satisfied for free —
  `slippage_pessimistic_ticks >= slippage_ticks` always, so `2*(pess+1) >= 2*median`.

The floor is a **SQL view** (`instrument_sl_floor`, created by
`scripts/migrate_2026-06-16_instrument_sl_floor.sql`) computed from the instrument columns
— a single source of truth with no stored value to go stale. **Fail-closed:** an
instrument missing from the view (or a NULL pessimistic slip) produces no row, and every
consumer treats an absent floor as *block*, never allow.

This shares the floor *math* with Gate D, not the *predicate* (#599/#636): Gate D is the
window-scoped non-RTH gate reading per-session measured p95; this is the always-on RTH
gate reading the per-instrument pessimistic slip.

## Enforcement (every write path, all fail-closed)

Every code path that puts a strategy onto the bench or live is gated. Fail-closed means an
unknown floor (instrument absent / pess NULL), a non-number `sl_ticks`, or `sl_ticks <
floor` all block (`sl_floor_unknown` / `sl_ticks_unknown` / `sub_sl_floor`).

**Bench-enroll paths (overridable with `--allow-sub-floor` — bench/sim is where a tight
strategy may legitimately be forward-tested):**
1. `refresh_bench.ts` `tryEnrollOne` — the authoritative choke point every *automated*
   new-enrollment path (picker, coverage, rotate, auto-bump) routes through. Fresh winner
   read, bypass-proof.
2. `refresh_bench.ts` `enroll-verification-cohort` — manual cohort enroll.
3. `refresh_bench.ts` `--re-enroll` (`reEnrollOne`) — manual retired-winner re-enroll.

**Live paths (UNCONDITIONAL — a sub-floor stop on a *live* seat is the #574 hazard, never a
casual override):**
4. `refresh_bench.ts` `promoteVerifiedBenchRows` — withholds a sub-floor eligible row
   before `promote_live_strategy`, recorded in the digest.
5. `api/src/routes/live.ts` `POST /api/live/strategies/:winnerId/enable` — the manual /
   FindStrategy deploy path; returns `422` on a sub-floor enable.

**Runtime backstop:**
6. `live-trading-check.sh` **Gate 14** — pre-market canary CRITICALs (exit 2, blocks the
   trading day) any *enabled* seat (live **or** bench) below its instrument floor;
   fail-closed on psql error. Uses `IS DISTINCT FROM 'number'` so a **missing** `sl_ticks`
   key is flagged (not silently dropped), with the numeric cast in a CASE `ELSE` so a bad
   value can never throw and drop the whole gate.

### Why `promote_live_strategy()` (the DB function) is not itself gated

The sl-floor predicate lives at the function's *authoritative caller* (`promoteVerifiedBenchRows`,
the only production caller) and at the other live-writer (the API route), not inside the
`promote_live_strategy()` PL/pgSQL body. Reasons: (a) the function is consumed by
`integration_promote_autobump.test.ts` via the dora schema dump with `parameters='{}'`
winners — an in-function gate would couple the function to the `instrument_sl_floor` view
and break that test on the next fixture refresh; (b) the codebase's existing posture
(`promote_source_contract.test`) is that **raw DML / direct function calls are explicit
operator-superuser actions outside the automated gates**, with Gate 14 as the runtime
backstop that CRITICALs any sub-floor seat however it was enabled. A future hardening could
move enforcement into a single `live_strategies` trigger (the verification-guard pattern),
but that is a larger blast-radius change for its own PR.

## Cohort audit (2026-06-16, read-only against prod)

8 enabled seats are below their instrument floor. The two named offenders (id=303 RTY,
id=285 YM) are caught; ES 6-tick (297) correctly clears (floor 6); CL/GC/MGC/MNQ clear.

| id | role | instrument | sl_ticks | floor | note |
|----|------|-----------|----------|-------|------|
| 269 | bench | SI.v.0 | 2 | 10 | micro_scalp |
| 291 | bench | RTY.v.0 | 5 | 10 | ORB |
| 244 | bench | PL.v.0 | 5 | 10 | ORB |
| 295 | bench | YM.v.0 | 5 | 8 | ORB |
| 285 | bench | YM.v.0 | 5 | 8 | ORB (named) |
| 303 | bench | RTY.v.0 | 5 | 10 | ORB (named) |
| 170 | bench | PL.v.0 | 8 | 10 | ORB |
| 190 | **live** | SI.v.0 | 4 | 10 | **funded** stoch_pop |

### Remediation (operator action at deploy time — NOT auto-applied by this PR)

Per the money-path safety rules (never mass-disable on a running executor; never disable a
row with an open `live_positions`; a funded-seat retire is a real-money decision), this PR
does **not** mutate prod. After applying the migration:

- **Bench seats (7):** retire or re-parametrize via `refresh_bench` (the stop must reach
  `>= floor`, or retire the seat). These are forward-test/sim — low-risk.
- **Live funded seat 190 (SI 4-tick):** operator decision — re-parametrize the stop to
  `>= 10`, retire the seat, or accept the risk explicitly. Do not auto-retire a funded seat.

After remediation, Gate 14 reports `0 enabled seats below their per-instrument stop-loss
floor`.

## Deploy

1. Apply the migration on dora:
   `git archive origin/main -- scripts/migrate_2026-06-16_instrument_sl_floor.sql | ssh ralph-live 'tar -xO' | ssh ralph-live 'PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph'`
   (additive view; zero live-trading behavior change on apply — nothing reads it until the
   guards run).
2. Deploy `scripts/refresh_bench.ts` + `scripts/live-trading-check.sh` (git-only; no
   service restart — refresh_bench is cron-spawned, the canary runs from the pre-market job).
3. Refresh `scripts/__tests__/fixtures/dora_schema_snapshot.txt` if the Sunday drift check
   flags the new view.
4. Remediate the cohort above.

## Out of scope (follow-ups)

- **Component 2 (#653):** discovery hard-block — stop `realism.py` ranking sub-floor
  tightness as edge (currently only penalizes via #314).
- **Component 3 (#653):** execution-side reject→flatten net — on a stop-through-market
  rejection, immediately market-flatten the entry instead of leaving it naked.
- Order-round-trip latency reduction (companion issue).
