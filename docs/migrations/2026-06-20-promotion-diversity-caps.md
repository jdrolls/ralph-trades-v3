# 2026-06-20 — Promotion-time diversity caps + L0–L3 funnel surface (#724)

**Epic:** #695 (pipeline-levels) · **PRD:** §4, §8, §11, §14 · **Migration:** `scripts/migrate_2026-06-20_promotion_diversity_caps.sql`

## What shipped

Diversity caps + the #698 payout-unsafe hard-exclude are now enforced **atomically inside the
guarded `promote_live_strategy()` write** — the single chokepoint every promotion path goes
through — instead of a bench-target-denominator copy in `refresh_bench.ts` that only the
refresh-bench promote phase honored and that never bound at the small live book (it let the
~73% orb+donchian concentration through).

| Object | Change |
|--------|--------|
| `promotion_cap_block_reason(ls_id, instr_frac=0.20, strat_frac=0.25)` | **NEW** read-only fn — the single source of cap truth. Returns NULL (may promote) or a blocker reason. Hard-exclude (`instruments.active=false`), strategy-type cap (25%), single-instrument cap (20%), all vs the **resulting** live cohort (N+1). |
| `promote_live_strategy()` | **CREATE OR REPLACE** — body byte-preserved, one cap gate inserted after the L1 edge + L2 verify checks, before the write, under the existing advisory lock. Signature unchanged (no overload → no capless 4-arg path). |
| `refresh_bench.ts` (promote phase) | Removed the divergent bench-target cap math; the guarded fn now enforces. `--dry-run` previews via `promotion_cap_block_reason`. |
| `ft_funnel.py` | AC-9: surfaces the promotion blocker per promotable bench seat (feature-detected; degrades on a pre-migration DB). |

## Design decisions

- **Denominator = live cohort (N+1)**, not the bench target — matches the issue's "% of live
  seats" framing. The bench-target denominator is exactly why the old TS caps were toothless.
- **Caps gate NEW promotions only.** A row already `role='live'` (a re-enable) is exempt;
  existing over-concentration is grandfathered (never retroactively disabled).
- **Hard-exclude via `instruments.active`** (the live #440 authority), not a materialized
  snapshot table. Today `is_payout_safe_excluded ≡ instruments.active=false` because no
  per-firm DISALLOWED override exists. `engine/tests/test_firm_matrix_sql_equivalence.py` pins
  that equivalence and fails loud the day a per-firm DISALLOWED is added (the signal to
  materialize a per-firm layer into SQL).
- **Fractions reuse `DIVERSITY_*_CAP_FRACTION`** (owner ground-truth). They live as SQL
  defaults, pinned in lockstep with the TS exports by `promotion_cap_fraction_drift.test.ts`.

## Verification

- `scripts/__tests__/migrate_promotion_diversity_caps.test.sh` — ephemeral pg:16, 12 checks
  (caps block/allow, hard-exclude, re-enable exempt, grandfather, single overload, end-to-end promote).
- `scripts/__tests__/integration_promote_autobump.test.ts` — 7/7 against the real dora schema dump.
- `engine/tests/test_firm_matrix_sql_equivalence.py` — 3/3 (SQL≡Python hard-exclude drift).
- `scripts/__tests__/promotion_cap_fraction_drift.test.ts` — 2/2 (SQL default ≡ TS export).
- Migration applies clean against the real dora schema; `promote_live_strategy` end-to-end
  promote + funnel `promotion_block` annotation confirmed on the real schema.

## Deploy

```bash
git fetch origin main && git log origin/main --oneline -1   # confirm squash landed first
git show origin/main:scripts/migrate_2026-06-20_promotion_diversity_caps.sql \
  | ssh dora 'PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -v ON_ERROR_STOP=1'
# verify on dora:
ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -tAq -c \
  \"SELECT proname FROM pg_proc WHERE proname IN ('promotion_cap_block_reason','promote_live_strategy')\""
```
Code deploy (`refresh_bench.ts`, `ft_funnel.py`) is file-synced as usual. No service restart
needed for the SQL (functions are resolved per-call); `refresh_bench` picks up the new TS on
its next scheduled run.

## Calibration follow-ups (surfaced, not forced — issue §8 "starting points")

- Archetype-coverage cap (≥1 live seat per `archetype_verified` archetype before a 2nd
  anywhere) — `live_strategies.archetype_*` columns are inert today (0/266 populated).
- §8 extra caps: single-instrument ≤10%, instrument-root-family ≤20%.
- Auto-bump seat-tenure floor + slow-strategy quota (§15.9).
- Materialize per-firm DISALLOWED overrides into SQL when the first one is added (drift test
  is the tripwire).
