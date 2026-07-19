# FixIssue #1101 — Operator-managed sim capacity

## Context

The original issue made resumable NinjaTrader UI automation responsible for creating up to 600 `SimRalph-N` accounts. That path proved brittle on the Windows desktop, and the operator has now explicitly taken account creation back: no further automated or computer-use-driven account creation should run. The remaining useful work is to make manually created accounts safely auditable and available to Ralph, record the currently demonstrated configured capacity, and hand active-seat capacity SLOs to the existing #1095/#1100 campaign instead of pretending UI automation proved them.

Live probes on 2026-07-17 establish the revised starting point:

- CrossTrade returns 160 `SimRalph`-pattern accounts, including a continuous manual range `SimRalph-57..160` plus `SimRalph-50`.
- Ralph has 55 pattern rows / 53 numbered rows and is missing `SimRalph-50` plus `SimRalph-57..160` (105 numbered accounts).
- The numbered provider-visible pool is 158 accounts (`1..50`, `53..160`; gaps `51..52`).
- NinjaTrader is running and responsive on `nt-windows` at roughly 1.0 GiB working set with 4,015 handles.
- PR #1104 already shipped bounded range reconciliation, transactional inserts, reserved-name guards, UI fail-closed behavior, and the original three-way audit.

## Ideal State Criteria

1. No automated account creation, desktop-driving creation, NinjaTrader internal API call, or SQLite write is performed by this run; operator-managed creation is the documented default.
2. The read-only capacity audit supports an explicit provider↔Ralph mode when no independent NT manifest is available, and its JSON/exit semantics never mislabel two-source evidence as three-way agreement.
3. Existing three-way NT ↔ CrossTrade ↔ Ralph audit behavior remains backward compatible when `--nt-manifest` is supplied.
4. Capacity reporting accepts the actual configured-account count rather than only the obsolete `5/50/100/200/400/600` automation stages and labels the provisioning mode.
5. The currently provider-visible manual pool is reconciled to Ralph only through exact bounded dry runs followed by transactional writes, with DB identity echoed before every production write.
6. Post-write read-only audits prove duplicate-free provider↔Ralph agreement for every reconciled range; reserved/manual/copy-master names remain excluded.
7. Issue #1101 and parent #1095 receive an honest handoff: current configured provider-visible capacity is 158 numbered accounts, automated creation is retired by operator decision, and active-seat load/canary SLOs remain owned by the existing campaign/dashboard rollout (#1095/#1100).
8. Targeted tests, PowerShell parsing/contract checks, Bun bundling, `git diff --check`, staged-file equality, and independent review pass with no unrelated file changes.

## Implementation

### 1. Add honest operator-managed audit semantics

Modify `scripts/audit_sim_account_capacity.ts`:

- Keep `--from/--to` mandatory.
- Make `--nt-manifest` optional.
- Reuse the existing `sourceReport` logic for a provider↔Ralph comparison.
- Emit an explicit `verification_scope` (`three_way` or `provider_db`).
- Emit `provider_db_agreement` in both modes.
- Preserve `exact_agreement` only for genuine three-way evidence; use `null`/omit it in provider-only mode rather than claiming NT was independently verified.
- Keep provider-only success exit `0` only when CrossTrade and Ralph are complete and duplicate-free for the requested range; discrepancy remains exit `2`, operational/input failure exit `1`.

Extend `scripts/__tests__/audit_sim_account_capacity.test.ts` for provider-only complete, missing, and duplicate cases while preserving the existing three-way tests.

### 2. Make capacity snapshots match operator-managed reality

Modify `scripts/ninjatrader-provisioning/Invoke-CapacityStage.ps1`:

- Replace the fixed stage set with a bounded positive configured-account count up to 600.
- Add a recorded provisioning mode, defaulting to `operator_managed` while retaining an explicit legacy `ui_automation` label for historical use.
- Keep the script read-only: process metrics + supplied audit command only; no account creation or order placement.
- Preserve fail-closed behavior when audit or NT responsiveness fails.

Extend `scripts/__tests__/test_nt_sim_provisioning_contract.py` to assert arbitrary configured counts, operator-managed labeling, and the continued absence of account-creation behavior from the capacity snapshot script.

### 3. Update the runbook without deleting shipped safeguards

Modify `docs/forward-testing/NT_SIM_PROVISIONING.md`:

- Make manual/operator-created accounts the canonical path.
- State plainly that automation is retained only as historical/troubleshooting tooling and must not be used to create additional accounts without a new explicit operator request.
- Document provider↔Ralph audit commands for manually created ranges and the stronger optional three-way command when an independent NT manifest exists.
- Document exact bounded reconciliation in ≤50-account transactions and post-write audit.
- Separate **configured provider-visible capacity** from **active trading-seat capacity**; route active-seat load, warmup, order-canary, and staged activation SLOs to #1095/#1100.

## Intended files

- `scripts/audit_sim_account_capacity.ts`
- `scripts/__tests__/audit_sim_account_capacity.test.ts`
- `scripts/ninjatrader-provisioning/Invoke-CapacityStage.ps1`
- `scripts/__tests__/test_nt_sim_provisioning_contract.py`
- `docs/forward-testing/NT_SIM_PROVISIONING.md`

## Build and delivery

1. Create `~/ralph-worktrees/fix-1101-operator-managed-capacity` from fresh `origin/main` on branch `fix/1101-operator-managed-capacity`.
2. Delegate the E2 implementation to Forge with the five-file manifest and mandatory DB-safety preamble; Forge must not run production writes.
3. Verify the diff locally, commit/push/open the PR early, then run the proportional review stack. Because Forge authors the diff, Claude-family review is the independent vendor check.
4. Merge only after tests and review are green. Pull merged `main` on `ralph-live`; no service restart is required because these are operator-invoked scripts/docs.

## Production reconciliation and evidence

After merge/deploy:

1. Run provider-only audits/dry runs for `50..50`, `57..106`, `107..156`, and `157..160`; confirm only the expected missing Ralph rows appear.
2. Before each write, echo `SELECT current_database(), inet_server_port();` and confirm `ralph|5432`.
3. Run the same exact ranges without `--dry-run`, each within the existing 50-row throttle and transaction.
4. Re-run provider-only audits for all four ranges and require agreement, zero missing names, and zero duplicates.
5. Capture a read-only NT process snapshot and a configured-count capacity report; do not reconnect, restart, drive the desktop, create accounts, or place a smoke order.
6. Comment the evidence and revised scope on #1101 and #1095, then close #1101 through the merged PR. Record that the current configured provider-visible ceiling is 158 numbered accounts and that future manual additions use the same bounded audit/reconcile flow.

## Verification commands

```bash
bun test scripts/__tests__/audit_sim_account_capacity.test.ts scripts/__tests__/reconcile_sim_accounts_range.test.ts
python3 -m pytest -q scripts/__tests__/test_nt_sim_provisioning_contract.py
bun build scripts/audit_sim_account_capacity.ts --target=bun --outfile=/tmp/audit-sim-capacity-1101.js
pwsh -NoProfile -Command '$null = [System.Management.Automation.Language.Parser]::ParseFile("scripts/ninjatrader-provisioning/Invoke-CapacityStage.ps1", [ref]$null, [ref]$null)'
git diff --check
git diff --name-only origin/main...HEAD
```

If local `pwsh` is unavailable, run the parser-only check over `ssh nt-windows` against the deployed script after merge; this is read-only and does not drive NinjaTrader.
