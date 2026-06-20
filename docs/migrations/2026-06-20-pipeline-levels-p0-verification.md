# Issue #721 — pipeline-levels P0 schema foundation: verification & re-scope

> **Date:** 2026-06-20 · **Issue:** [#721](https://github.com/jdrolls/ralph-trades-v3/issues/721) · **Epic:** #695 · **PRD:** `docs/prd/pipeline-levels-rebuild.md`

## TL;DR

Issue #721 specifies the full P0 schema foundation as **NEW**. An OBSERVE diagnosis against the
live `ralph` DB on dora (2026-06-20) found that **the prior forward-test-verification-pipeline
epic already shipped all of it except the three archetype-pooling columns on `live_strategies`.**
The PRD (authored 2026-06-18) marks these "NEW" because it was written to *supersede* the FT
pipeline PRD — but the schema foundation those two PRDs share was built across the intervening
weeks (#485, #492, #520, #526/#528, #530, #641, #664).

The genuine net-new gap is **`live_strategies.archetype_key / archetype_status / inherited_status`**
(§12 item 5), delivered by `scripts/migrate_2026-06-20_live_strategies_archetype_columns.sql`.

This document is the AC-4 / AC-5 / AC-8 / AC-10 evidence that the rest of P0 is **already
satisfied by existing infrastructure** — so no fresh migration re-creates (and risks clobbering)
the live, harness-tested FT-pipeline guard and promotion functions.

## What the issue says is NEW vs. what live dora has

| #721 P0 deliverable | Live state on dora (2026-06-20) | AC / §4 req |
|---|---|---|
| `winners.edge_status` | ✅ exists; **100% populated** — 8625 discovered / 4534 edge_validated / 2907 edge_rejected | §12.1 |
| `winners.discovery_data_end, oos_trade_count, oos_expectancy, oos_ci_low` | ✅ all exist; populated 98.8% / 61.1% / 54.8% / 54.1% of 16066 rows | §12.2-3 |
| **DB invariant trigger** | ✅ `live_strategies_verification_guard_fn()` + `trg_live_strategies_verification_guard` | **AC-4** / §4.2 |
| **Guarded transitions** (no L0→L3 jump) | ✅ legal-transition `CASE` inside the guard | §4.3 |
| **Guarded promotion fn** | ✅ `promote_live_strategy()` | **AC-5** / §4.5-6 |
| **`grandfathered` state** + deliberate cutover | ✅ `grandfathered` status + `begin_grandfather_verification()` + `ft_pipeline_config` flag | **AC-8** / §4.4 |
| `live_strategies.archetype_key / archetype_status / inherited_status` | ❌ **MISSING** — existed only on `archetype_shadow_verdicts` → **added by this migration** | §12.5 |

## AC-4 — DB rejects `role='live' AND is_enabled AND NOT execution_verified`

`live_strategies_verification_guard_fn()` (BEFORE INSERT OR UPDATE on `live_strategies`)
implements the cross-product invariant. Abbreviated control flow (full body via
`SELECT pg_get_functiondef('live_strategies_verification_guard_fn'::regproc)`):

```
IF NEW.role = 'live' AND NEW.is_enabled = TRUE THEN
    IF NEW.execution_status = 'grandfathered' THEN
        -- honored ONLY as an unexpired CONTINUATION of an already-live+enabled seat with
        -- UNCHANGED winner_id/sim_account_id (Forge #1 identity pin); re-enable / fresh INSERT /
        -- winner swap is REJECTED; expired grandfather is REJECTED (TTL via grandfather_ttl_days)
    ELSIF NEW.execution_status = 'execution_verified' THEN
        SELECT edge_status INTO w_edge FROM winners WHERE id = NEW.winner_id;
        IF w_edge IS DISTINCT FROM 'edge_validated' THEN
            RAISE EXCEPTION '... requires its winner edge_validated ...';   -- REJECT
        END IF;
    ELSE
        RAISE EXCEPTION '... requires execution_status=execution_verified ...';   -- REJECT
    END IF;
END IF;
```

So `role='live' AND is_enabled AND execution_status NOT IN ('execution_verified'[+valid
grandfather continuation])` is **rejected**, and even `execution_verified` is rejected unless the
winner is `edge_validated`. This is the §4-req-2 invariant exactly.

**Enforcement gate:** the cross-product block sits behind `IF NOT enforced THEN RETURN` where
`enforced := ft_pipeline_config.invariant_enforced` (fails CLOSED if the config row is missing).
Production currently runs `invariant_enforced = FALSE` (pass-through) — the flip is **deliberately
deferred to the P5 cutover** (config seed note "Flip invariant_enforced=true at P5 cutover" +
memory #492: do not flip until the soak accrues more `execution_verified` verdicts). The trigger
*logic* that rejects the illegal cross-product exists and is harness-tested
(`scripts/__tests__/migrate_ft_verification_pipeline.test.sh` against ephemeral pg with
`invariant_enforced=true`). The P0 gate "the invariant trigger **rejects** the illegal
cross-product" is met by the tested trigger; turning it on live is a separate operator decision,
not a P0 build step.

## AC-5 — guarded promotion to L3 (scoped, capped, audited, advisory-locked)

`promote_live_strategy()` (abbreviated, full body via `pg_get_functiondef`):

- **Advisory lock (single-writer):** `PERFORM pg_advisory_xact_lock(1163218053)` — xact-scoped,
  auto-released on COMMIT/ROLLBACK; kept in lockstep with the test harness.
- **Scoped WHERE (no unscoped promotion):** refuses with an exception when the target id-list is
  empty; all writes are `WHERE ls.id = ANY(p_target_ids)`.
- **Row-count cap:** `eff_cap := LEAST(COALESCE(p_max_rows, 5), hard_cap)` with
  `hard_cap CONSTANT := 10`; counts the scoped set before any write and refuses if `n_targets >
  eff_cap`.
- **Eligibility, TOCTOU-safe:** per row, requires `execution_status='execution_verified'` AND the
  winner `edge_status='edge_validated'`, then **re-asserts both inside the UPDATE predicate** so a
  concurrent change can't slip an ineligible row through (`UPDATE ... WHERE
  execution_status='execution_verified' AND EXISTS(... edge_status='edge_validated')`).
- **Audited:** the resulting UPDATE fires `trg_live_strategies_audit_upd` →
  `live_strategies_audit_fn()`.

This is §4 requirements 5 (single writer + advisory lock) and 6 (scoped + row-count-capped +
audited) exactly.

## AC-8 — migration runs with zero unintended disables / zero silent grandfathering

This migration only `ADD COLUMN IF NOT EXISTS` (nullable, no default) — it touches no row, flips
no `is_enabled`, and creates no grandfathered row. Zero disables, zero grandfathering by
construction. The grandfather cutover itself (the part AC-8 most concerns) is the **existing**
`begin_grandfather_verification()` path + the `grandfathered` state, already in production (10
live rows currently carry `grandfathered`), governed by the deliberate `invariant_enforced` flip
— not a mass-disable.

## AC-10 — information_schema existence + row-COUNT probe against live ralph

Captured at apply time (see the PR description / VERIFY section of this run). Existence:

```sql
SELECT column_name, data_type FROM information_schema.columns
 WHERE table_name='live_strategies'
   AND column_name IN ('archetype_key','archetype_status','inherited_status');
```

Population (a column existing ≠ a column populated — expected 0 here; these are inert until the P2
pooling consumer writes them):

```sql
SELECT COUNT(archetype_key)   AS key_pop,
       COUNT(archetype_status) AS status_pop,
       COUNT(inherited_status) AS inherited_pop
  FROM live_strategies;
```

## Deferred / out of scope for #721 P0 (tracked elsewhere)

- **Promote `archetype_shadow_verdicts` → a live `archetype_verdicts` table** + flip
  `INHERITANCE_ENABLED=True` (§12.6) — **P2** per §13; consumes these columns, does not belong to
  P0 schema foundation.
- **Flipping `invariant_enforced=true`** — the P5 cutover operator decision; gated on soak
  accruing more `execution_verified` verdicts (memory #492).
