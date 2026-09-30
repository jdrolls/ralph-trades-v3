> **Historical for #2022 activation/deploy behavior:** The internal `instrument_sl_floor` activation and deploy-veto descriptions below are superseded by [19-ACTIVATION-CONTRACT.md](19-ACTIVATION-CONTRACT.md). Retain this audit's researched bar-noise measurements and known broker stop-through rejection as observability evidence. They are not an assertion of an exchange minimum, and they do not independently refuse activation under #2022.

# Issue #1336 — bar-range term on the per-instrument `sl_ticks` floor

**Status:** shipped (code) · seat retirement + engine restart are deploy actions, see [Deploy runbook](#deploy-runbook)
**Incident:** 2026-07-29, live seat 755 (ORB · PL.v.0 · 5m · SimCT-Apex-2, follower APEX2573690000059) — **−$330**
**Companion:** #1337 (naked-position remediation — the executor-side backstop; out of scope here)
**Predecessor:** #653 (the original slippage-only floor: `scripts/migrate_2026-06-16_instrument_sl_floor.sql`)

---

## What the issue asked for vs. what was already there

The issue proposed building a per-instrument `sl_ticks` floor from scratch, on the premise
that the floor is *"4 ticks, instrument-agnostic, in every strategy schema"* and therefore
*"discovery is allowed to find strategies whose stop distance is below the instrument's
spread/noise floor."*

**The first half is literally true; the inference is not.** Issue #653 already shipped a
per-instrument floor and wired it into both gates that matter:

| Layer | Artifact | State before #1336 |
|---|---|---|
| Floor definition (single source) | `instrument_sl_floor` view — `GREATEST(4, ceil(2*(slippage_pessimistic_ticks+1)))` | ✅ existed |
| Discovery hard-block | `engine/src/learning/realism.py::check_sl_floor` → `engine/src/main.py` at winner emission | ✅ existed, fail-closed on unknown floor |
| Bench-enrollment chokepoint | `scripts/refresh_bench.ts::slFloorCheck` (`sub_sl_floor`) + `--allow-sub-floor` bypass | ✅ existed |
| Bench verdict-grant (in-DB) | SQL function — raises *"winner sl_ticks is below its instrument stop-loss floor"* | ✅ existed, fail-closed |
| Allocator seat replacement (in-DB) | SQL function — `(w.parameters->>'sl_ticks')::numeric >= sf.min_sl_ticks` in its legality predicate | ✅ existed, fail-closed |

**Five consumers, and this change edits none of them.** All five read `min_sl_ticks` from
the view, so tightening the view's derivation propagates everywhere at once. That is the
whole reason the fix is one `GREATEST` term rather than a floor table copied into ten
strategy schemas.

So the 10 schemas' `min: 4` is not the operative floor — it is only the *search-space*
lower bound, and a post-hoc gate catches sub-floor winners before they graduate.

**The real defect is the floor's calibration, not its absence.** PL's floor was **10
ticks**. Seat 755 ran `sl_ticks=14`. It passed the gate legitimately, and still produced an
unplaceable stop. Every one of the six seats the issue flagged as *"below a plausible
floor"* passes the existing floor — that is the actual finding.

## Root cause: the floor had no noise term

The floor's only non-structural term is **per-fill slippage** (`slippage_pessimistic_ticks`).
That models *one fill's* adverse price, which is the wrong quantity for this failure mode.

The failure mode is a **traversal race**: between the entry fill and the broker accepting
the protective-stop leg (~0.3–3.5 s, see #409), price can cover the entire stop distance.
When it does, the stop resolves to the wrong side of the market and NinjaTrader rejects it
outright — *"Sell stop orders can't be placed above the market"* — taking the TP leg down
with the ATM set. The position is then naked until something else flattens it.

What bounds travel over a seconds-to-a-minute horizon is **short-horizon noise amplitude**,
and the natural measure of that is the **median 1-minute bar range**. Measured on
ralph-discovery's 1m exports:

```
PL.v.0   median 1m range = 20 ticks   (p25 12, p75 35; 72,253 bars, PL_APR26 + PL_JAN26)
```

Seat 755's 14-tick stop was **0.70× a single ordinary minute of PL range**. The signal bar
itself spanned 1634.4–1637.2 = **28 ticks**, and the entry filled 11 ticks above the signal
close — the fill alone consumed 11 of the 14-tick budget in the adverse direction. The stop
was inside the noise; the rejection was a coin-flip, not bad luck.

`engine/src/learning/realism.py::compute_bar_range_realism_score` (#314) already computes
exactly this ratio — but it is a **soft derate** (`apex_potential_score × 0.5` below
`ralph_realism_threshold = 0.5`), never a block. At 14/20 = 0.70 seat 755 was above even
that threshold, so nothing fired. In fact all six audited winners carry
`bar_range_realism_score IS NULL` — the score never computed for them at all.

## The fix

Add a **third term** to the existing view. One line of derivation change; both consumers
inherit it with zero code change.

```sql
min_sl_ticks = GREATEST(
    4,                                                  -- structural (unchanged)
    CEIL(2.0 * (slippage_pessimistic_ticks + 1))::int,  -- slippage/spread (#653, unchanged)
    COALESCE(median_1m_range_ticks, 0)                  -- NEW: noise amplitude (#1336)
)
```

**K_bar = 1.0** — the stop must survive one typical minute. `COALESCE(..., 0)` is
load-bearing: a bare NULL would make `GREATEST` return NULL and crash `check_sl_floor`'s
`int(row[0])`. Coalescing to 0 means an unmeasured instrument keeps *exactly* today's
floor, so the term can only ever ADD.

Two additions beyond the view:

1. **`instruments.median_1m_range_ticks`** (new nullable int column), seeded from a real
   measurement and reproducible via `scripts/measure_median_bar_range.py`.
2. **The floor now also shapes the search space**, not just the emission gate — issue
   #1336's explicit ask. `effective_int_parameter_range()` in
   `engine/src/learning/bayesian.py` is the single function every integer parameter range
   flows through; it gains an `sl_floor_ticks` kwarg applied **last**, so the floor wins
   over both `INSTRUMENT_PARAM_OVERRIDES` (#169) and V3.15.1 tick-value scaling. The map is
   bulk-loaded once at engine startup (`load_instrument_sl_floors()`).

   **The param-space floor is deliberately NOT fail-closed.** A missing floor leaves the
   range untouched. The emission gate (`check_sl_floor`) remains the fail-closed authority,
   so an unmeasured instrument still cannot graduate a sub-floor winner; making the *search
   space* fail closed would instead halt discovery for that instrument, which is strictly
   worse.

### Rejected alternatives

| Option | Why not |
|---|---|
| Model "stop unplaceable → unbounded loss" in the backtest | Simulates the pathology instead of banning it; the issue rejected this and it is right — a deterministic param floor is cheaper and cannot be optimized around. |
| New executor entry gate | `sl_bar_overlap_observed` stays a warn. #1337 backstops the residual with auto-flatten. |
| Per-instrument `min` in all 10 strategy schemas | Ten copies of a value that must not drift, and the schemas have no instrument context anyway. The view is already the single source. |
| Harden the #314 soft derate to a block at k=0.5 | Would not have caught this incident (14/20 = 0.70 > 0.5), and re-purposing a scoring signal as a safety gate conflates two jobs. |

## Measured floor changes

Seven instruments tighten; 24 are unchanged. Everything else in the table is proof the new
term did not loosen anything.

| Instrument | median 1m range | old floor | **new floor** | note |
|---|---|---|---|---|
| PL.v.0 | 20 | 10 | **20** | ⬆ the incident instrument |
| MNQ.v.0 | 25 | 10 | **25** | ⬆ |
| NQ.v.0 | 24 | 10 | **24** | ⬆ |
| MGC.v.0 | 18 | 10 | **18** | ⬆ |
| GC.v.0 | 14 | 10 | **14** | ⬆ |
| MYM.v.0 | 10 | 8 | **10** | ⬆ |
| YM.v.0 | 9 | 8 | **9** | ⬆ |
| CL.v.0 | 3 | 12 | 12 | slippage term dominates |
| MCL.v.0 | 3 | 12 | 12 | slippage term dominates |
| RTY.v.0 | 8 | 10 | 10 | slippage term dominates |
| SI.v.0 | 9 | 10 | 10 | slippage term dominates |
| M2K.v.0 | 8 | 10 | 10 | slippage term dominates |
| MNG.v.0 | 8 | 10 | 10 | slippage term dominates |
| NG.v.0 | 6 | 10 | 10 | slippage term dominates |
| HG.v.0 | 6 | 10 | 10 | slippage term dominates |
| ES.v.0 / MES.v.0 | 5 | 6 | 6 | slippage term dominates |
| QM.v.0 | 2 | 10 | 10 | slippage term dominates |
| 6C.v.0, UB.v.0, ZF.v.0, ZT.v.0 | 1 | 10 | 10 | tick-coarse; no effect |
| ZB.v.0 | 1 | 6 | 6 | tick-coarse; no effect |
| ZN.v.0 | 1 | 4 | 4 | tick-coarse; no effect |
| 6A.v.0, 6B, 6J.v.0, 6S, M6E.v.0, SIL.v.0, MBT, ZC, ZS | *unmeasured* | — | unchanged | no recent 1m exports → NULL → no bar term |

Measurement: `scripts/measure_median_bar_range.py` on ralph-discovery, 2026-07-29 — 2 most
recent contract files per symbol, bars with `volume >= 10`, median of `(high-low)/tick_size`.

### Pool impact — 1.4% of winners, 2 seats

Newly sub-floor winners (were in-floor under the slippage-only floor, now blocked):

| Instrument | pool | already blocked | **newly blocked** |
|---|---|---|---|
| PL.v.0 | 1,571 | 538 | **194** (12.3%) |
| GC.v.0 | 1,910 | 88 | **96** (5.0%) |
| NQ.v.0 | 1,905 | 52 | **76** (4.0%) |
| YM.v.0 | 1,972 | 231 | **31** (1.6%) |
| MNQ, MGC, MYM | 2,950 | 0 | **0** |
| all others | ~19,000 | — | **0** |

**397 newly-blocked winners of ~28,000 (~1.4%).** PL retains 839 in-floor winners, so
enrollment has plenty to draw from. MNQ's floor rising 10→25 blocks *nothing* — every MNQ
winner already runs ≥25 ticks.

---

## Seat audit (AC4)

All six seats the issue flagged, re-checked against the **new** floors. The issue listed
them as *"below a plausible floor"*; measurement says only two are genuinely sub-noise.

| Seat | Strategy | Instrument | `sl_ticks` | Role | Account | New floor | `sl` ÷ median 1m | Verdict |
|---|---|---|---|---|---|---|---|---|
| **755** | orb | PL.v.0 | 14 | **live** | SimCT-Apex-2 | **20** | **0.70×** | 🔴 **RETIRE** |
| **391** | orb | PL.v.0 | 14 | bench | SimRalph-1 | **20** | **0.70×** | 🔴 **RETIRE** |
| 744 | donchian | SI.v.0 | 19 | bench | SimRalph-120 | 10 | 2.11× | ✅ keep |
| 321 | orb | RTY.v.0 | 12 | bench | SimRalph-24 | 10 | 1.50× | ✅ keep |
| 556 | donchian | CL.v.0 | 12 | bench | SimRalph-37 | 12 | 4.00× | ✅ keep |
| 752 | orb | RTY.v.0 | 11 | bench | SimRalph-63 | 10 | 1.38× | ✅ keep |

**Decision: retire 755 and 391; keep the other four.**

**Retire, not reparam.** `sl_ticks` is baked into the winner row that the seat points at, so
"reparam" means pointing the seat at a different winner — which is what ordinary enrollment
does, better, using backtested candidates. Hand-editing a live winner's parameters would
ship an un-backtested configuration to a funded account. Once the migration is applied,
`refresh_bench.ts` refuses to re-enroll either winner (`sub_sl_floor`), so the seats refill
from the 839 in-floor PL winners on the normal path.

**Both seats are safe to disable — verified, not assumed.** Gotcha #83 forbids disabling a
`live_strategies` row with an open `live_positions` row. Both are closed:

```
live_strategy_id | contract | qty | avg_entry | opened_at            | closed_at            | realized_pnl
             755 | PL       |   1 |    1637.1 | 2026-07-29 18:45:33  | 2026-07-29 19:35:09  |  -330.0
             391 | PL       |   1 |    1636.9 | 2026-07-29 18:45:36  | 2026-07-29 18:47:01  |   -70.0
```

### One issue-body detail corrected

The issue states seat 391 *"hit the same rejection same minute."* It did not. 391 entered
3 seconds after 755 and its stop **filled normally** at −$70 (14 ticks × $5/tick), as did
two further 391 entries at 18:50 and 18:55. Only 755's stop lost the traversal race. This
does not change the diagnosis — it *confirms* it: the same configuration on the same
instrument in the same minute produced a clean stop once and an unplaceable stop once.
That is the definition of a coin-flip, and it is why the fix is a param floor rather than
an executor retry.

---

## Deploy runbook

Ordered. Steps 3–5 are the ones that actually change behavior.

```bash
# 1. Land the PR, then pull on both boxes (git is the only deploy plane — #743)
ssh ralph-live      "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"
ssh ralph-discovery "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"

# 2. Apply the migration against the canonical DB (ralph-live)
ssh ralph-live "cd ~/live/ralph-trades-v3 && PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph \
  -f scripts/migrate_2026-07-29_instrument_bar_range_sl_floor.sql"
#    The migration's DO-block self-verify RAISEs if any expected floor is wrong.

# 3. Confirm the new floors landed
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \
  \"SELECT instrument_id, min_sl_ticks FROM instrument_sl_floor \
     WHERE instrument_id IN ('PL.v.0','NQ.v.0','MNQ.v.0','GC.v.0','RTY.v.0') ORDER BY 1;\""
#    Expect PL.v.0=20, NQ.v.0=24, MNQ.v.0=25, GC.v.0=14, RTY.v.0=10.

# 4. Gotcha #1 — the effective parameter space changed, so cached GP models are stale.
#    TRUNCATE then restart. Gotcha #5: stop and start as SEPARATE ssh commands, never `&&`.
ssh ralph-live      "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c 'TRUNCATE optimizer_state;'"
ssh ralph-discovery "systemctl --user stop ralph-engine"
ssh ralph-discovery "systemctl --user start ralph-engine"
ssh ralph-discovery "ps aux | grep coordinator | grep -v grep | wc -l"   # expect 17

# 5. Retire the two sub-floor seats — guarded against gotcha #83 (open position).
#    Re-run the open-position check at deploy time; do NOT trust the snapshot above.
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"
DO \\\$\\\$
BEGIN
  IF EXISTS (SELECT 1 FROM live_positions
              WHERE live_strategy_id IN (755,391) AND closed_at IS NULL) THEN
    RAISE EXCEPTION 'gotcha #83: seat 755/391 has an OPEN position — do not disable';
  END IF;
  UPDATE live_strategies SET is_enabled = false WHERE id IN (755, 391);
END \\\$\\\$;\""

# 6. Confirm the executor dropped them (hot-reloads within 60s — see knowledge_executor_hot_reload_60s)
ssh ralph-live "journalctl -u ralph-live.service --since '-3m' | grep -iE 'strateg|reload' | tail"
```

**Do not skip step 4.** `optimizer_state` pickles encode a GP surrogate fit over the *old*
`sl_ticks` range. Leaving them in place means the seven tightened instruments keep sampling
a space that no longer exists, and the cached optimizers never see the new lower bound.

---

## Doctrine (for the next person)

**The `sl_ticks` floor has exactly one definition: the `instrument_sl_floor` view.** It now
has three terms — structural (4), slippage (#653), noise (#1336). Consumers read the view;
they never re-derive it. If you find yourself writing a fourth floor check, add a term to
the view instead. The Python param-space floor is not a second source — it is a *consumer*
that bulk-loads the view at startup.

Because it is loaded once at startup, **changing any floor requires an engine restart**,
which gotcha #1 already mandates after any parameter-space change.

## References

- Issue [#1336](https://github.com/jdrolls/ralph-trades-v3/issues/1336) — this work
- Issue [#1337](https://github.com/jdrolls/ralph-trades-v3/issues/1337) — naked-position remediation (companion)
- Issue [#653](https://github.com/jdrolls/ralph-trades-v3/issues/653) — original slippage-only floor; `scripts/migrate_2026-06-16_instrument_sl_floor.sql`
- Issue [#314](https://github.com/jdrolls/ralph-trades-v3/issues/314) — bar-range realism score (soft derate)
- Issue [#169](https://github.com/jdrolls/ralph-trades-v3/issues/169) — `INSTRUMENT_PARAM_OVERRIDES` (the floor outranks these)
- Issue [#409](https://github.com/jdrolls/ralph-trades-v3/issues/409) — order round-trip latency (the traversal window)
- `docs/prop-farming/12-COPY-TRADE-SLIPPAGE.md` — the `sl_ticks >= 2 × median_slip_ticks` cross-broker floor, folded into the slippage term
- Gotchas #1 (schema sync), #5 (atomic restart), #83 (open position)
