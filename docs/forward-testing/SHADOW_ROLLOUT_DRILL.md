# Shadow Rollout Drill — Evidence & Runbook

This document records the operational evidence for the three-session observe-only shadow rollout and staged bounded-write/canary/rollback drill required before production activation of the evidence-velocity allocator.

## Requirement (GAP-4)

Before enabling `bounded_write` or `campaign` modes, the system must demonstrate:

1. **Three distinct shadow sessions** — each session must:
   - Complete the full producer chain (link roundtrip → execution verify → edge validate → archetype verify → bench refresh)
   - Record a fresh, clean `observe` plan via `evidence_velocity_allocator.ts`
   - Show no unresolved classifier or freshness failures
   - Cover distinct NY RTH trading sessions (weekend/holiday reruns don't count)

2. **Staged activation drill** — a controlled exercise demonstrating:
   - Bounded-write mode activation with explicit `--confirm --plan-hash`
   - Canary deployment verification via `canary_slo_verify.py`
   - Rollback execution using `rollback_evidence_velocity_action(...)`
   - Database audit before/after each state change

## Shadow Session Evidence

### Session 1

**Date:** `YYYY-MM-DD` (NY RTH session)
**Plan ID:** `<plan_id>`
**Mode:** `observe`
**Status:** ⬜ Not Run | ⬜ Failed | ⬜ Passed

**Evidence artifacts:** Save all command outputs to `evidence/session-1/YYYY-MM-DD/`

**Producer chain verification:**
```bash
# 1. Verify forward-test-bench-refresh completed
journalctl --user -u forward-test-bench-refresh --since 'today 00:00 UTC' --no-pager \
  > evidence/session-1/YYYY-MM-DD/bench-refresh.log

# 2. Check ralph-edge-validate (23:45 UTC)
journalctl --user -u ralph-edge-validate --since 'yesterday 23:45 UTC' --until 'today 00:00 UTC' --no-pager \
  > evidence/session-1/YYYY-MM-DD/edge-validate.log

# 3. Check ralph-execution-verify (22:45 UTC)
journalctl --user -u ralph-execution-verify --since 'yesterday 22:45 UTC' --until 'yesterday 23:45 UTC' --no-pager \
  > evidence/session-1/YYYY-MM-DD/execution-verify.log

# 4. Query the persisted allocator plan
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  "SELECT id, mode, input_as_of, generated_at, plan_hash
   FROM evidence_velocity_plans
   WHERE id = <plan_id>;" \
  > evidence/session-1/YYYY-MM-DD/plan.txt

# 5. Verify producer freshness
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  "SELECT producer, is_fresh, blockers
   FROM evidence_velocity_producer_freshness
   WHERE plan_id = <plan_id>
   ORDER BY producer;" \
  > evidence/session-1/YYYY-MM-DD/freshness.txt

# 6. Check allocator actions and classifier state
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  "SELECT action_key, disposition, blocker_count
   FROM evidence_velocity_actions
   WHERE plan_id = <plan_id>
   ORDER BY action_key
   LIMIT 50;" \
  > evidence/session-1/YYYY-MM-DD/actions.txt
```

**Reviewer:** `<operator_name>`
**Review date:** `YYYY-MM-DD`
**Review notes:**
```
<Summary of review findings>
- All producer services completed? (bench-refresh / edge-validate / execution-verify)
- All producers fresh? (yes/no — from freshness.txt)
- Blocker count: <N>
- Any classifier failures? (yes/no/details — from actions.txt)
- Artifacts saved to: evidence/session-1/YYYY-MM-DD/
```

---

### Session 2

**Date:** `YYYY-MM-DD` (NY RTH session, distinct from Session 1)
**Plan ID:** `<plan_id>`
**Mode:** `observe`
**Status:** ⬜ Not Run | ⬜ Failed | ⬜ Passed

**Evidence artifacts:** Save all command outputs to `evidence/session-2/YYYY-MM-DD/`

**Producer chain verification:**
```bash
# 1. Verify forward-test-bench-refresh completed
journalctl --user -u forward-test-bench-refresh --since 'today 00:00 UTC' --no-pager \
  > evidence/session-2/YYYY-MM-DD/bench-refresh.log

# 2. Check ralph-edge-validate (23:45 UTC)
journalctl --user -u ralph-edge-validate --since 'yesterday 23:45 UTC' --until 'today 00:00 UTC' --no-pager \
  > evidence/session-2/YYYY-MM-DD/edge-validate.log

# 3. Check ralph-execution-verify (22:45 UTC)
journalctl --user -u ralph-execution-verify --since 'yesterday 22:45 UTC' --until 'yesterday 23:45 UTC' --no-pager \
  > evidence/session-2/YYYY-MM-DD/execution-verify.log

# 4. Query the persisted allocator plan
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  "SELECT id, mode, input_as_of, generated_at, plan_hash
   FROM evidence_velocity_plans
   WHERE id = <plan_id>;" \
  > evidence/session-2/YYYY-MM-DD/plan.txt

# 5. Verify producer freshness
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  "SELECT producer, is_fresh, blockers
   FROM evidence_velocity_producer_freshness
   WHERE plan_id = <plan_id>
   ORDER BY producer;" \
  > evidence/session-2/YYYY-MM-DD/freshness.txt

# 6. Check allocator actions and classifier state
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  "SELECT action_key, disposition, blocker_count
   FROM evidence_velocity_actions
   WHERE plan_id = <plan_id>
   ORDER BY action_key
   LIMIT 50;" \
  > evidence/session-2/YYYY-MM-DD/actions.txt
```

**Reviewer:** `<operator_name>`
**Review date:** `YYYY-MM-DD`
**Review notes:**
```
<Summary of review findings>
- All producer services completed? (bench-refresh / edge-validate / execution-verify)
- All producers fresh? (yes/no — from freshness.txt)
- Blocker count: <N>
- Any classifier failures? (yes/no/details — from actions.txt)
- Artifacts saved to: evidence/session-2/YYYY-MM-DD/
```

---

### Session 3

**Date:** `YYYY-MM-DD` (NY RTH session, distinct from Sessions 1 & 2)
**Plan ID:** `<plan_id>`
**Mode:** `observe`
**Status:** ⬜ Not Run | ⬜ Failed | ⬜ Passed

**Evidence artifacts:** Save all command outputs to `evidence/session-3/YYYY-MM-DD/`

**Producer chain verification:**
```bash
# 1. Verify forward-test-bench-refresh completed
journalctl --user -u forward-test-bench-refresh --since 'today 00:00 UTC' --no-pager \
  > evidence/session-3/YYYY-MM-DD/bench-refresh.log

# 2. Check ralph-edge-validate (23:45 UTC)
journalctl --user -u ralph-edge-validate --since 'yesterday 23:45 UTC' --until 'today 00:00 UTC' --no-pager \
  > evidence/session-3/YYYY-MM-DD/edge-validate.log

# 3. Check ralph-execution-verify (22:45 UTC)
journalctl --user -u ralph-execution-verify --since 'yesterday 22:45 UTC' --until 'yesterday 23:45 UTC' --no-pager \
  > evidence/session-3/YYYY-MM-DD/execution-verify.log

# 4. Query the persisted allocator plan
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  "SELECT id, mode, input_as_of, generated_at, plan_hash
   FROM evidence_velocity_plans
   WHERE id = <plan_id>;" \
  > evidence/session-3/YYYY-MM-DD/plan.txt

# 5. Verify producer freshness
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  "SELECT producer, is_fresh, blockers
   FROM evidence_velocity_producer_freshness
   WHERE plan_id = <plan_id>
   ORDER BY producer;" \
  > evidence/session-3/YYYY-MM-DD/freshness.txt

# 6. Check allocator actions and classifier state
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  "SELECT action_key, disposition, blocker_count
   FROM evidence_velocity_actions
   WHERE plan_id = <plan_id>
   ORDER BY action_key
   LIMIT 50;" \
  > evidence/session-3/YYYY-MM-DD/actions.txt
```

**Reviewer:** `<operator_name>`
**Review date:** `YYYY-MM-DD`
**Review notes:**
```
<Summary of review findings>
- All producer services completed? (bench-refresh / edge-validate / execution-verify)
- All producers fresh? (yes/no — from freshness.txt)
- Blocker count: <N>
- Any classifier failures? (yes/no/details — from actions.txt)
- Artifacts saved to: evidence/session-3/YYYY-MM-DD/
```

---

### Shadow Gate Verification

After completing three sessions, run the automated shadow gate evaluator:

```bash
cd /path/to/ralph-trades-v3
AS_OF="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
bun scripts/evidence_velocity_shadow_gate.ts --as-of "$AS_OF" --assert
```

**Gate run date:** `YYYY-MM-DD HH:MM:SS UTC`
**Exit code:** `<0 for pass, non-zero for fail>`
**Output:**
```
<Paste full output here>
```

**Verdict:** ⬜ PASS | ⬜ FAIL
**Reviewer:** `<operator_name>`

---

## Staged Activation Drill

A checklist is not proof. The executable drill writes one append-only receipt row to
`campaign_activation_drill_runs`; that row is the durable proof of a reversible control-plane change.

```bash
DATABASE_URL="$DATABASE_URL" bun scripts/campaign_activation_drill.ts run \
  --actor '<operator_name>' \
  --reason 'scheduled staged activation drill'
```

Use `--mode controller_bounded_write` to state the target explicitly (it is the default), or
`--dry-run` to evaluate and print only the observe-only baseline; dry-run makes no change and writes no receipt.
The runner performs six recorded steps:

1. `observe_only_baseline`: the registry is complete, the mode is disabled, and it is exactly the next stage.
2. `bounded_write_armed`: the enable transition is recorded and advances the contiguous armed stage.
3. `bounded_write_authority_granted`: the **real** production gate (`assertPlannerModeActivated`) grants the
   drilled stage's planner authority while it is armed.
4. `canary_blast_radius_verified`: exactly the planned mode changes, exactly one transition is appended, and
   the next planner stage up is still refused — the grant's blast radius is exactly one capability.
5. `rolled_back_to_baseline`: the linked rollback transition restores every mode, not merely the drilled one.
6. `bounded_write_authority_revoked`: the same production gate now refuses, **with its own disabled-mode
   message**. This is the negative control: a gate that always granted would pass steps 1–5 unchanged.

Steps 3, 4, and 6 execute the production gate rather than reimplementing it, so the drill proves the
*authority* the stage confers was granted and withdrawn — not merely that a boolean column moved. Step 6
demands the exact refusal string because a registry-integrity fault (`missing activation mode …`) also makes
the gate throw; accepting any throw would let a broken registry impersonate a successful revocation.

Step reasons are `ok`, `registry_incomplete`, `drilled_mode_already_enabled`,
`armed_stage_not_immediately_below_drilled_stage`, `transition_not_recorded`,
`transition_receipt_malformed`, `armed_stage_did_not_advance`, `unexpected_modes_changed`,
`drilled_mode_unchanged`, `unexpected_transition_count`, `canary_blast_radius_exceeded`,
`higher_stage_refusal_misattributed`, `no_higher_stage_capability_probe`, `rollback_not_linked_to_enable`,
`rollback_transition_missing`, `rollback_transition_malformed`, `state_not_restored`,
`drill_aborted_before_step`,
`authority_not_granted_while_armed`, `authority_probe_inconsistent`,
`authority_still_granted_after_rollback`, `authority_refusal_misattributed`, and
`no_capability_probe_for_mode`.

The receipt records the actor, drilled mode/stage, baseline and final state arrays, full step ledger,
enable and rollback transition IDs, latest reverse-check context, outcome, and failure reason. It is append-only.
New server-owned passed receipts leave `git_head` NULL rather than accepting a client claim;
the independently verified executor commit is carried in the canary evidence. Historical
client-written receipts retain their original `git_head` values.
The campaign SLO's blocking `activation_reversibility_drill_proven` check requires the latest receipt to pass,
be no more than 90 days old, prove at least the currently armed stage, and carry each of the six required step
ids exactly once with `ok:true`. That last clause reads the receipt's own evidence ledger rather than a version
number the producer asserts about itself: a receipt written by an older drill build made a weaker claim, so it
is reported `drill_proof_missing_capability_steps` with `unproven_steps` naming the claims it never made
(absent, duplicated, or failed).

The drill is self-reverting: rollback runs in a `finally` block and state is freshly reloaded before declaring it
restored. If it cannot restore the registry, it pages at WARNING severity before attempting to persist a
`failed_unreverted` receipt; if that receipt write fails, its JSON payload is emitted to stderr and the run exits non-zero.

### Recorded production drill — 2026-08-05 (ralph-live `ralph`)

First execution against the production registry, which until this run had **zero** rows in
`campaign_activation_transitions`: the control plane had never been reversed.

| Receipt | Outcome | Stage | Transitions | Note |
|---|---|---|---|---|
| `id=1` | `failed` | 3 | enable `1`, rollback `2` | `rolled_back_to_baseline:rollback_not_linked_to_enable` — the step asserted `rolled_back_from` against `set_campaign_activation_mode`'s receipt, which never returns that column. The registry was still restored exactly. |
| `id=2` | `passed` | 3 | enable `3` → rollback `4` | After reading the link from the persisted `campaign_activation_transitions` row. |
| `id=3` | `passed` | 3 | enable `5` → rollback `6` | Re-run at the fix commit so `git_head` names the code that produced the pass. |
| `id=4` | `passed` | 3 | enable `7` → rollback `8` | 2026-08-09. First run of the six-step build; all three capability probes recorded the production gate's own messages. |
| `id=5` | `passed` | 3 | enable `9` → rollback `10` | 2026-08-09. Re-run after the review fixes so `git_head` names the code that produced the pass. |

Receipts `id=1..3` predate the capability steps, so the current SLO check reports them
`drill_proof_missing_capability_steps` with `unproven_steps = [bounded_write_authority_granted,
bounded_write_authority_revoked]`. They are retained, not rewritten — an older receipt is weaker evidence, not
false evidence.

Every historical run finished with `controller_bounded_write` disabled and the registry map
byte-identical to its baseline; `armed_stage` returned to 2. At that time `ralph` held
`SELECT, INSERT`. The hardened migration now leaves it `SELECT` only on drill receipts;
new receipts are written through the session-bound server functions. An owner
`UPDATE`/`DELETE` still raises `campaign activation drill runs are append-only`.

The first receipt is the point of the artifact: a manual checklist would have been ticked "passed"
on a drill whose proof step could not succeed for any input. The failing run is preserved because
the ledger cannot be rewritten.

## Drill Completion Checklist

Mark each item when complete:

- [ ] Three shadow sessions executed and reviewed (all PASS)
- [ ] Shadow gate automated verifier ran successfully
- [ ] Executable activation drill completed with `outcome='passed'`
- [ ] Receipt links both enable and rollback transitions and restores the full registry baseline
- [ ] `activation_reversibility_drill_proven` is green on the campaign surface
- [ ] Receipt is attached or referenced in this document

## Sign-off

**Drill lead:** `<name>`
**Date:** `YYYY-MM-DD`

**Review board:**
- `<reviewer_1_name>` — Date: `YYYY-MM-DD` — ⬜ Approved | ⬜ Rejected
- `<reviewer_2_name>` — Date: `YYYY-MM-DD` — ⬜ Approved | ⬜ Rejected

**Final verdict:** ⬜ PASSED — Ready for production bounded-write activation | ⬜ FAILED — See issues below

**Issues found (if any):**
```
<List any failures, blockers, or concerns discovered during the drill>
```

---

## Runbook for Executing This Drill

If the drill has not yet been run, follow these steps:

### A. Schedule the Drill

1. Choose **three consecutive non-holiday weekdays** when NY markets are open
2. Coordinate with all operators and reviewers
3. Ensure staging/test database is available and has the `campaign_activation_modes` table (from `migrate_2026-07-27_campaign_activation_controls.sql`)
4. **Shadow sessions (B) run against production** to observe real allocator behavior; **staged drill (D) runs against staging** to safely test bounded-write/canary/rollback

### B. Execute Shadow Sessions (Days 1–3)

On each of the three scheduled days:

1. Wait for the existing `forward-test-bench-refresh` timer to complete (~00:00 UTC)
2. Verify successful completion via:
   ```bash
   journalctl --user -u forward-test-bench-refresh --since 'today 00:00 UTC' --no-pager
   ```
3. Query for the new plan:
   ```bash
   psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
     "SELECT id, mode, input_as_of, generated_at
      FROM evidence_velocity_plans
      ORDER BY id DESC LIMIT 1;"
   ```
4. Review freshness and actions for that plan
5. Document findings in this file (Session 1/2/3 sections above)

### C. Run Shadow Gate Verification

After three sessions are documented:

```bash
cd /path/to/ralph-trades-v3
bun scripts/evidence_velocity_shadow_gate.ts --as-of "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --assert
```

Record output above. Gate must PASS before proceeding.

### D. Execute Staged Activation Drill

Run the executable drill from the "Staged Activation Drill" section above against the approved database. Its append-only receipt, not a hand-maintained checklist, is the proof of the enable/canary/rollback sequence.

### E. Complete Sign-off

Once all steps pass:
1. Fill in all checkboxes
2. Obtain reviewer sign-offs
3. Attach/link all evidence artifacts
4. File final verdict

---

**Last updated:** 2026-08-03
**Related issues:** #1098 (GAP-4), #1099 (evidence-velocity allocator), #1097 (remediation/canary)
**Related docs:** `EVIDENCE_VELOCITY_ALLOCATOR.md`, `EVIDENCE_VELOCITY_CAMPAIGN_OPERABILITY.md`, `docs/prop-farming/00-INDEX.md`
