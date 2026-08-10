# Evidence-velocity allocator (#1099)

The allocator is a deterministic, evidence-first planner for forward-test bench seats. Its initial production posture is **observe-only with immutable plan recording**, and it stays there until an operator arms a write stage. It creates no timer and does not change the existing bench-refresh service/timer.

**Posture is a function of the armed stage, not of the wrapper (#1242).** The scheduled run resolves its planner mode from the #1240 activation registry through the read-only `scripts/evidence_velocity_controller_mode.ts`. While `controller_bounded_write` is disabled — the seeded state — the resolved mode is exactly the observe-only record described below. Once an operator arms stage 3 or 4 with a receipt, the same daily run drives bounded campaign progress; nobody has to remember a separate manual invocation for the campaign to move.

## Schedule and current target universe

The authoritative evening chain is deliberately unchanged:

```text
link roundtrip 22:35 UTC
  -> execution verify 22:45
  -> edge validate 23:45
  -> archetype verify 23:55
  -> existing forward-test bench refresh 00:00
     -> controller-mode resolve (read-only, from the activation registry)
     -> allocator: observe + record        (stage <3, the seeded posture)
        | bounded_write/campaign + record + apply   (stage 3/4, once armed)
```

The allocator is called only after `refresh_bench.ts full --emit-telegram` succeeds inside the existing 00:00 wrapper. Before it records a plan, the wrapper runs the canonical read-only catalog exporter, deterministic snapshot builder, and dry-run validator using the engine venv; it then publishes that validated snapshot (`--apply --unattended --expect-current-hash auto`) and passes its hash to the allocator. There is no new timer: adding one would race the already ordered producer chain. Refresh or catalog-verification failure skips the allocator; allocator failure fails that same service and sends a named Telegram failure. Successful allocator runs do not add Telegram noise.

Publication is scheduled rather than operator-initiated because the catalog's content changes continuously — every nightly rebuild produces a distinct `snapshot_hash` — so a pointer that only moves on operator initiative makes `catalog_stale` permanent and AC-9 unsatisfiable. A publication refused by its shape envelope is not fatal: the published catalog stays put, the wrapper exits 9 with a named Telegram, and the allocator then reports `catalog_stale` on its own, so the session cannot count as clean. The envelope, its refusal reasons, and the operator recovery path are specified in [../prop-farming/18-ARCHETYPE-CATALOG.md](../prop-farming/18-ARCHETYPE-CATALOG.md).

The old 136 figure was a count-only planning baseline, not a historical manifest. It is corrected by the catalog's current generated universe. **Observation dated 2026-07-17:** the catalog had 990 keys and 1,485 exact targets. Those are reporting observations, never runtime constants: the current catalog snapshot is the source of truth.

## Inputs, classification, and persisted shape

The CLI reads the one current catalog snapshot and its targets, current archetype verdict/certificate facts, enabled bench/live seat and position state, and execution evidence. Freshness is assessed at the supplied `input_as_of`: the catalog is fresh only when the persisted current snapshot hash exactly matches a hash rebuilt from current authoritative inputs by `archetype_catalog_export.py` → `archetype_catalog_snapshot.py`; `archetype_verifier` and `seat_evidence` retain independent age gates.

Its classifier is an ordered, total partition: no counterfactual signal; signal not emitted; expected gate block; order not sent; broker not filled; fill not reconciled; fidelity failed; healthy accruing; certified; blocked data; or unknown/degraded. It does not infer health from missing data.

`evidence_velocity_plans` stores the immutable plan body/hash/mode/input time. Its insert trigger expands the body into immutable producer-freshness records, target allocations (four lanes per exact target), and target blockers; `evidence_velocity_actions` records disposition and classifier payload. Actions are `keep`, `repair`, `replace_candidate`, `release_certified`, or `blocked`. Applied writes, when separately authorized, get exact before/after states in `evidence_velocity_applied_actions` and immutable `evidence_velocity_rollback_manifests`. Repair evidence is append-only in `evidence_velocity_repair_cycles`.

The plan body and every action payload are JSONB **objects**. Postgres.js callers must bind them with `sql.json(value)` (or transaction-scoped `tx.json(value)`), never `${JSON.stringify(value)}::jsonb`: the latter stores a JSONB string and is rejected transactionally before any child evidence is persisted.

## Modes, freshness, and gates

| Mode | Permission | Intended use |
|---|---|---|
| `observe` | plan only; `--record` persists it | Initial scheduled posture |
| `bounded_write` | explicit reviewed application only | Small, independently reviewed changes |
| `campaign` | explicit reviewed application only | A deliberate, separately approved campaign |

`--apply` is never valid for `observe`; it requires `--record --confirm --plan-hash` and either `bounded_write` or `campaign`. The scheduled wrapper reaches those flags only through an armed stage (#1242): with stages 3 and 4 disabled it emits no `--apply`, no bounded mode, and no campaign mode at all.

The planner modes are now one leg of a fail-closed, ten-stage activation chain
(#1240), persisted in `campaign_activation_modes`. The migration seeds only
`catalog_report_only` and `controller_observe_only` armed. `bounded_write`
requires `controller_bounded_write`; `campaign` requires
`controller_full_campaign`. The remaining stages govern the remediation and
automatic-rollout surfaces:

| Stage | Activation mode | Initial state |
|---:|---|---|
| 1 | `catalog_report_only` | armed |
| 2 | `controller_observe_only` | armed |
| 3 | `controller_bounded_write` | disabled |
| 4 | `controller_full_campaign` | disabled |
| 5 | `remediation_judge_observe_only` | disabled |
| 6 | `auto_file` | disabled |
| 7 | `auto_patch_draft_pr` | disabled |
| 8 | `auto_merge_classifier_infra` | disabled |
| 9 | `auto_merge_sim_canary_executor` | disabled |
| 10 | `full_automatic_rollout` | disabled |

Every transition goes through `set_campaign_activation_mode(...)`, records an
append-only receipt with actor, reason, evidence, and rollback procedure, and
enforces a contiguous chain. Arming above a disabled prerequisite or disarming
below an armed dependent is refused. The campaign API reports the contiguous
armed prefix and treats an out-of-order row as a blocking condition.

The scheduled record uses `--max-age-hours 26`. Catalog snapshot age is intentionally exempt: an old snapshot with a matching recomputed content hash is fresh, while a missing hash, missing snapshot, or hash mismatch is `catalog_stale`. A stale verifier or seat source still blocks on its 26-hour age gate. Even a fresh explicit write is stopped by the database's **at most 10 seat changes per UTC day** breaker, checks flat/open-position state and ledger invariants, and records an inverse manifest before it reports success.

Before an operator can request bounded writes, three distinct **real shadow sessions** must be observed end-to-end: the existing producer chain completes, the allocator records a fresh plan, and the resulting evidence is reviewed without an unresolved classifier/freshness failure. Synthetic smoke orders, manual SQL, and repeated checks of one session do not satisfy this activation gate.

Since #1242 that gate is also enforced in code on every scheduled run, and it is evaluated **at the arming receipt's instant** rather than at "now". The gate counts clean *observe* plans; an armed controller stops producing them, so a nightly re-evaluation would decay below three sessions, flap back to observe, resume observe plans, re-meet the gate, and flip again. Anchoring on `campaign_activation_modes.updated_at` for `controller_bounded_write` asks the only question that stays stable while the stage is armed: *was the three-session rollout actually complete when a human armed write authority?* An armed stage whose receipt carries no timestamp, or whose arming instant fails the gate, resolves back to observe with a named blocker.

## Operator commands

Run from the repository root with the intended `DATABASE_URL` exported. The timestamp is mandatory so a plan is deterministic. **Direct allocator calls must supply a current canonical content verification; omitting `--catalog-content-hash` fails closed.** Use the same read-only pipeline as the wrapper (the engine venv, not host `/usr/bin/python3`):

```bash
AS_OF="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
CATALOG_PYTHON_BIN="${CATALOG_PYTHON_BIN:-$PWD/engine/.venv/bin/python}"
CATALOG_EXPECT_DATABASE="${CATALOG_EXPECT_DATABASE:-ralph}"
CATALOG_WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/evidence-velocity-catalog.XXXXXX")"
trap 'rm -rf "$CATALOG_WORKDIR"' EXIT
SOURCE_JSON="$CATALOG_WORKDIR/source.json"
SNAPSHOT_JSON="$CATALOG_WORKDIR/snapshot.json"

"$CATALOG_PYTHON_BIN" scripts/archetype_catalog_export.py \
  --database-url "$DATABASE_URL" --expect-database "$CATALOG_EXPECT_DATABASE" --output "$SOURCE_JSON"
chmod 0444 "$SOURCE_JSON"
"$CATALOG_PYTHON_BIN" scripts/archetype_catalog_snapshot.py --input "$SOURCE_JSON" --output "$SNAPSHOT_JSON"
chmod 0444 "$SNAPSHOT_JSON"
# Validation only. An ad-hoc read-only allocator run must not republish the catalog:
# scheduled publication belongs to the wrapper (see 18-ARCHETYPE-CATALOG.md).
"$CATALOG_PYTHON_BIN" scripts/archetype_catalog_sync.py "$SNAPSHOT_JSON"
CATALOG_CONTENT_HASH="$("$CATALOG_PYTHON_BIN" - "$SNAPSHOT_JSON" <<'PY'
import json
import sys
print(json.load(open(sys.argv[1], encoding="utf-8"))["snapshot_hash"])
PY
)"
```

Dry-run (no persistence):

```bash
"${BUN_BIN:-bun}" scripts/evidence_velocity_allocator.ts \
  --mode observe --catalog-content-hash "$CATALOG_CONTENT_HASH" \
  --input-as-of "$AS_OF" --max-age-hours 26
```

Record the initial, write-free plan:

```bash
"${BUN_BIN:-bun}" scripts/evidence_velocity_allocator.ts \
  --mode observe --record --catalog-content-hash "$CATALOG_CONTENT_HASH" \
  --input-as-of "$AS_OF" --max-age-hours 26
```

This is the manual form of the sequence the scheduled run performs for itself once a write stage is armed (#1242); it stays the operator's tool for an out-of-band apply. After the three-session gate, first record a new bounded plan for review. Do not try to promote the prior observe plan: plan rows are immutable, including mode, and `plan_hash` is UNIQUE without covering the mode — an observe record of the same plan is resolved by `ON CONFLICT DO NOTHING` and pins the row to `observe`, after which every apply against it refuses as `stale: persisted plan is not write-fresh`. That is why the armed scheduled run records once, in the armed mode, and never also records an observe plan for the same input time. Capture the returned hash, then rerun with the same input time and hash. If source changes make the hash differ, the apply refuses and the new plan must be reviewed again.

```bash
AS_OF="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
PLAN_JSON="$(mktemp "${TMPDIR:-/tmp}/evidence-velocity-plan.XXXXXX")"
"${BUN_BIN:-bun}" scripts/evidence_velocity_allocator.ts \
  --mode bounded_write --record --catalog-content-hash "$CATALOG_CONTENT_HASH" \
  --input-as-of "$AS_OF" --max-age-hours 26 | tee "$PLAN_JSON"
PLAN_HASH="$(jq -er '.plan_hash' "$PLAN_JSON")" # review this exact plan before continuing

"${BUN_BIN:-bun}" scripts/evidence_velocity_allocator.ts \
  --mode bounded_write --record --apply --confirm --plan-hash "$PLAN_HASH" \
  --catalog-content-hash "$CATALOG_CONTENT_HASH" \
  --input-as-of "$AS_OF" --max-age-hours 26
```

The current CLI applies only persisted `release_certified` actions; a candidate replacement is a separately reviewed stored-procedure action tied to its immutable action payload. Audit before and after any approved write:

```bash
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c 'SELECT * FROM audit_evidence_velocity_allocator();'
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c 'SELECT assert_evidence_velocity_audit();'
```

Rollback is exact-action only and refuses stale/conflicting state:

```bash
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 \
  -v plan_id=123 -v action_key='reviewed-action-key' \
  -c "SELECT * FROM rollback_evidence_velocity_action(:'plan_id'::bigint, :'action_key');"
```

## Deployment and verification

Apply the reviewed #1099 persistence migration and runtime grants first, then
apply `scripts/migrate_2026-07-27_campaign_activation_controls.sql` **before
pulling code that imports the activation registry**. The allocator fails closed
when the registry is missing. Deploy the wrapper through the normal git-only
release path; do not add, enable, or modify a timer. On the next existing 00:00
run, verify the existing service exits successfully and an observe-mode
immutable plan appears:

```bash
journalctl --user -u forward-test-bench-refresh --since 'today 00:00 UTC' --no-pager
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  "SELECT id,mode,input_as_of,generated_at FROM evidence_velocity_plans ORDER BY id DESC LIMIT 5;"
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  "SELECT producer,is_fresh,blockers FROM evidence_velocity_producer_freshness WHERE plan_id=(SELECT max(id) FROM evidence_velocity_plans) ORDER BY producer;"
```

With no write stage armed the first plan must show `mode = observe`; no applied action is expected. The journal also carries one `evidence-velocity controller: mode=... apply=... armed_stage=... reasons=...` line per run, which is the record of why that posture was chosen. If the allocator exits nonzero, the wrapper sends `evidence-velocity-allocator FAILED` and exits nonzero so systemd exposes the failure.

Inspect activation state and receipts without changing them:

```bash
"${BUN_BIN:-bun}" scripts/campaign_activation_controls.ts status
"${BUN_BIN:-bun}" scripts/campaign_activation_controls.ts history --limit 20
```

An operator-authorized transition requires all three audit strings. Enable
stages in ascending order and disable them in descending order:

```bash
"${BUN_BIN:-bun}" scripts/campaign_activation_controls.ts enable \
  --mode controller_bounded_write \
  --actor '<operator>' --reason '<reviewed evidence>' \
  --rollback-procedure '<exact rollback procedure>'
```

Arming stage 3 is what promotes the daily controller; there is no second switch to flip. Ask the resolver what the next scheduled run will do, without changing anything:

```bash
"${BUN_BIN:-bun}" scripts/evidence_velocity_controller_mode.ts        # JSON verdict on stderr, env allowlist on stdout
"${BUN_BIN:-bun}" scripts/evidence_velocity_controller_mode.ts --bench-refresh-degraded   # what a guard-refused refresh would resolve to
```

What the armed run then does, and how each safety property is preserved:

| Armed stage | Scheduled mode | Per-run seat-change budget | Dispositions dispatched |
|---:|---|---:|---|
| ≤2 | `observe` (record only) | 0 | none |
| 3 | `bounded_write` | 3 | `release_certified` |
| ≥4 | `campaign` | 10 (the database's own daily breaker) | `release_certified`, `replace_candidate` |

`repair` actions are never auto-applied at any stage: they still require an operator's `--repair <key>=<outcome>:<issue>` resolution, and are recorded as `deferred` otherwise. The nightly write is bounded by the per-run cap *and* the database's at-most-10-seat-changes-per-UTC-day breaker, refuses open positions and stale/divergent state, and writes an inverse manifest for every applied action. Any of these conditions — plus a resolver failure, an unparsable decision, a missing arming receipt, an unmet arming-instant shadow gate, or a `--bench-refresh-degraded` run — resolves back to observe, alerts, and still records the nightly plan. A failed apply rolls its transaction back, sends `evidence-velocity <mode> APPLY FAILED`, and fails the service so systemd surfaces it.

To stop nightly writes without unwinding anything, disarm the stage; the next run resolves to observe:

```bash
"${BUN_BIN:-bun}" scripts/campaign_activation_controls.ts disable \
  --mode controller_bounded_write --actor '<operator>' --reason '<why>' \
  --rollback-procedure '<exact rollback procedure>'
```

Rollback records a new linked transition; it never edits the original receipt:

```bash
"${BUN_BIN:-bun}" scripts/campaign_activation_controls.ts rollback \
  --transition <TRANSITION_ID> \
  --actor '<operator>' --reason '<rollback reason>'
```

### Runtime privilege boundary

After the #1099 persistence migration, apply the additive runtime-grant migration through an administrative or owning database connection. `runtime_role=ralph` identifies the scheduled grantee; do **not** run this migration through the runtime `DATABASE_URL`.

```bash
psql "$ADMIN_DATABASE_URL" -X -v ON_ERROR_STOP=1 -v runtime_role=ralph \
  -f scripts/migrate_2026-07-17_evidence_velocity_runtime_grants.sql
```

The observe runtime can write and reread immutable allocator plans/actions and their trigger-expanded freshness, allocation, and blocker records. It can read baseline, applied-action, and rollback evidence. Only the plan/action default sequences receive `USAGE`; it has no repair-cycle table or sequence privileges. This migration adds no new direct grants on `forward_test_bench`, `live_strategies`, source tables, trading tables, or accounts; it does not revoke or describe pre-existing application-owner rights on those tables. The boundary is against newly introduced allocator-artifact and allocator-function privileges, not complete isolation of the existing application database owner.

The parent allocator migration may be reapplied after the runtime-grant migration; PostgreSQL preserves the managed-function ACLs across `CREATE OR REPLACE FUNCTION`. The disposable migration test verifies that order, including that `PUBLIC` and the observe runtime remain unable to execute managed allocator functions and that the narrow observe grants remain intact.

Observe runtime cannot execute apply, replacement, repair, rollback, or audit functions. In particular, persisting a fabricated `bounded_write` plan/action does not authorize a bench/live mutation. Those functions remain `SECURITY INVOKER`, are not executable by `PUBLIC`, and are owner/admin-only operations pending separately authorized apply-mode gates.

## Explicit non-scope

This slice does not change certification thresholds, NinjaTrader account provisioning or account state, or LLM-driven SQL. It also does not weaken legality, eligibility, fill-reconciliation, or certificate gates. Any future bounded/campaign activation remains an explicit operator decision after the shadow-session gate; it is not authorized by the scheduled integration.
