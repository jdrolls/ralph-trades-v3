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

This drill demonstrates the bounded-write → canary → rollback sequence in a controlled, reversible manner.

### Prerequisites

- [ ] Shadow gate passed (three sessions verified above)
- [ ] Staging/test database available (NOT production)
- [ ] Campaign activation modes table initialized via `migrate_2026-07-27_campaign_activation_controls.sql`
- [ ] All reviewers briefed on drill plan

### Drill Execution Log

**Evidence artifacts:** Save all drill outputs to `evidence/staged-drill/YYYY-MM-DD/`

#### Step 1: Pre-drill Audit

**Date:** `YYYY-MM-DD HH:MM:SS`
**Operator:** `<operator_name>`

```bash
# Capture baseline state
psql "$STAGING_DATABASE_URL" -X -v ON_ERROR_STOP=1 -c 'SELECT * FROM audit_evidence_velocity_allocator();' \
  > evidence/staged-drill/YYYY-MM-DD/pre-audit.txt
psql "$STAGING_DATABASE_URL" -X -v ON_ERROR_STOP=1 -c 'SELECT assert_evidence_velocity_audit();' \
  >> evidence/staged-drill/YYYY-MM-DD/pre-audit.txt

# Record campaign activation status
DATABASE_URL="$STAGING_DATABASE_URL" bun scripts/campaign_activation_controls.ts status \
  > evidence/staged-drill/YYYY-MM-DD/campaign-status-pre.txt
```

**Baseline captured:** ⬜ Yes | ⬜ No
**Audit artifacts:** `evidence/staged-drill/YYYY-MM-DD/pre-audit.txt`, `campaign-status-pre.txt`

---

#### Step 2: Enable Bounded-Write Mode

**Date:** `YYYY-MM-DD HH:MM:SS`
**Operator:** `<operator_name>`

```bash
# Activate controller_bounded_write
DATABASE_URL="$STAGING_DATABASE_URL" bun scripts/campaign_activation_controls.ts enable \
  --mode controller_bounded_write \
  --actor '<operator_name>' \
  --reason 'Staged drill — GAP-4 activation evidence' \
  --rollback-procedure 'DATABASE_URL="$STAGING_DATABASE_URL" bun scripts/campaign_activation_controls.ts rollback --transition <ID> --actor <operator> --reason <reason>' \
  | tee evidence/staged-drill/YYYY-MM-DD/enable-bounded-write.txt
```

**Transition ID:** `<transition_id>`
**Activation successful:** ⬜ Yes | ⬜ No
**Evidence artifact:** `evidence/staged-drill/YYYY-MM-DD/enable-bounded-write.txt`

---

#### Step 3: Generate and Record Bounded-Write Plan

**Date:** `YYYY-MM-DD HH:MM:SS`
**Operator:** `<operator_name>`

```bash
# Generate plan
AS_OF="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
PLAN_JSON="evidence/staged-drill/YYYY-MM-DD/bounded-plan.json"
DATABASE_URL="$STAGING_DATABASE_URL" bun scripts/evidence_velocity_allocator.ts \
  --mode bounded_write \
  --record \
  --catalog-content-hash "$CATALOG_CONTENT_HASH" \
  --input-as-of "$AS_OF" \
  --max-age-hours 26 | tee "$PLAN_JSON"

PLAN_HASH="$(jq -er '.plan_hash' "$PLAN_JSON")"
echo "Plan hash: $PLAN_HASH"
```

**Plan ID:** `<plan_id>`
**Plan hash:** `<plan_hash>`
**Plan recorded:** ⬜ Yes | ⬜ No
**Plan artifact:** `evidence/staged-drill/YYYY-MM-DD/bounded-plan.json`

**Review findings:**
```
<Operator review of the bounded plan before apply>
- Seat change count: <N>
- Action types: keep=<N>, repair=<N>, replace_candidate=<N>, release_certified=<N>
- Any blockers? (yes/no/details)
```

---

#### Step 4: Apply Bounded-Write Plan (Canary)

**Date:** `YYYY-MM-DD HH:MM:SS`
**Operator:** `<operator_name>`

```bash
# Apply the plan with confirmation
DATABASE_URL="$STAGING_DATABASE_URL" bun scripts/evidence_velocity_allocator.ts \
  --mode bounded_write \
  --record \
  --apply \
  --confirm \
  --plan-hash "$PLAN_HASH" \
  --catalog-content-hash "$CATALOG_CONTENT_HASH" \
  --input-as-of "$AS_OF" \
  --max-age-hours 26 \
  | tee evidence/staged-drill/YYYY-MM-DD/apply-result.txt
```

**Apply successful:** ⬜ Yes | ⬜ No
**Applied actions count:** `<N>`
**Applied actions evidence:**
```bash
psql "$STAGING_DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  "SELECT plan_id, action_key, applied_at, before_state, after_state
   FROM evidence_velocity_applied_actions
   WHERE plan_id = <plan_id>;" \
  > evidence/staged-drill/YYYY-MM-DD/applied-actions.txt
```

---

#### Step 5: Canary SLO Verification

**Date:** `YYYY-MM-DD HH:MM:SS`
**Operator:** `<operator_name>`

```bash
# Run SLO checks against applied changes
PYTHON_BIN="${PWD}/engine/.venv/bin/python"
"$PYTHON_BIN" scripts/canary_slo_verify.py \
  --database-url "$STAGING_DATABASE_URL" \
  --plan-id <plan_id> \
  | tee evidence/staged-drill/YYYY-MM-DD/slo-verify.txt
```

**SLO verdict:** ⬜ PASS | ⬜ FAIL
**SLO artifact:** `evidence/staged-drill/YYYY-MM-DD/slo-verify.txt`

---

#### Step 6: Rollback Drill

**Date:** `YYYY-MM-DD HH:MM:SS`
**Operator:** `<operator_name>`

```bash
# Capture pre-rollback state
psql "$STAGING_DATABASE_URL" -X -v ON_ERROR_STOP=1 -c 'SELECT * FROM audit_evidence_velocity_allocator();' \
  > evidence/staged-drill/YYYY-MM-DD/pre-rollback-audit.txt

# Execute rollback for one applied action
psql "$STAGING_DATABASE_URL" -X -v ON_ERROR_STOP=1 \
  -v plan_id=<plan_id> \
  -v action_key='<reviewed-action-key>' \
  -c "SELECT * FROM rollback_evidence_velocity_action(:'plan_id'::bigint, :'action_key');" \
  > evidence/staged-drill/YYYY-MM-DD/rollback-result.txt

# Verify post-rollback state
psql "$STAGING_DATABASE_URL" -X -v ON_ERROR_STOP=1 -c 'SELECT assert_evidence_velocity_audit();' \
  > evidence/staged-drill/YYYY-MM-DD/post-rollback-audit.txt
```

**Rollback successful:** ⬜ Yes | ⬜ No
**Rollback artifacts:** `evidence/staged-drill/YYYY-MM-DD/rollback-result.txt`, `pre/post-rollback-audit.txt`

---

#### Step 7: Post-drill Audit & Campaign Mode Rollback

**Date:** `YYYY-MM-DD HH:MM:SS`
**Operator:** `<operator_name>`

```bash
# Final audit
psql "$STAGING_DATABASE_URL" -X -v ON_ERROR_STOP=1 -c 'SELECT * FROM audit_evidence_velocity_allocator();' \
  > evidence/staged-drill/YYYY-MM-DD/post-drill-audit.txt
psql "$STAGING_DATABASE_URL" -X -v ON_ERROR_STOP=1 -c 'SELECT assert_evidence_velocity_audit();' \
  >> evidence/staged-drill/YYYY-MM-DD/post-drill-audit.txt

# Disable bounded-write mode to return to observe-only
DATABASE_URL="$STAGING_DATABASE_URL" bun scripts/campaign_activation_controls.ts rollback \
  --transition <bounded_write_transition_id> \
  --actor '<operator_name>' \
  --reason 'Drill complete — returning to observe-only posture' \
  | tee evidence/staged-drill/YYYY-MM-DD/rollback-campaign-mode.txt
```

**Post-drill audit passed:** ⬜ Yes | ⬜ No
**Campaign mode rolled back:** ⬜ Yes | ⬜ No
**Final audit artifacts:** `evidence/staged-drill/YYYY-MM-DD/post-drill-audit.txt`, `rollback-campaign-mode.txt`

---

## Drill Completion Checklist

Mark each item when complete:

- [ ] Three shadow sessions executed and reviewed (all PASS)
- [ ] Shadow gate automated verifier ran successfully
- [ ] Bounded-write plan generated and reviewed
- [ ] Bounded-write plan applied with `--confirm`
- [ ] Canary SLO verification executed (PASS)
- [ ] Rollback procedure executed successfully
- [ ] Pre-drill and post-drill audits match expected state
- [ ] Campaign activation mode returned to observe-only
- [ ] All drill evidence attached or referenced in this document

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

Follow Steps 1–7 in the "Staged Activation Drill" section above, using a **staging/test database**, not production.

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
