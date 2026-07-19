# Context

Issue #1112 blocks #1099 bounded writes because production’s two forward-test ledgers diverge: the owner-only audit currently returns `bench_without_live=9`, `live_without_bench=0`, and `ledger_divergence=9`. Live evidence shows this is not one uniform corruption event: five rows were disabled before their winners became edge-rejected, two rows were omitted from a historical rotation retirement, one L3-demoted sim seat must be re-enabled to collect fresh L2 evidence, and one graduated bench record must be released after its exact strategy was promoted to `role='live'`.

All nine target accounts are active sim-only bench accounts, have zero `prop_farm_accounts` links, and are currently flat. The repair must preserve those distinct histories, mutate only exact rows, fail closed if live state drifts, and leave #1099’s immutable install-baseline evidence untouched.

## Recommended implementation

### 1. Add one exact-row owner migration

Create `scripts/migrate_2026-07-17_evidence_velocity_bench_reconciliation.sql`.

- Embed a closed nine-row manifest keyed by `bench_id`, `live_strategy_id`, full `winner_id`, and `sim_account_id`.
- Reuse the allocator’s advisory lock (`1163218053`), exact-row locking, open-position checks, row-count assertions, and post-write inverse audit patterns from `scripts/migrate_2026-07-15_evidence_velocity_allocator.sql`.
- Require the initial audit to equal exactly `0,0,0,0,9,0,9`; do not broaden the migration if production changes.
- Lock and validate all nine rows before the first mutation, including account role/activity, zero real-account links, no exact or account-wide open positions, winner state, L3 event provenance, and absence of competing enabled occupants.
- Apply the adjudicated changes atomically:
  - bench 109–113 / live 237–241: retire the active bench records as `upstream_demoted`; preserve the disabled live rows and record the edge-rejected + psql transaction provenance;
  - bench 115/live 244 and bench 136/live 269: complete the omitted `rotated_out` retirements from the historical batch;
  - bench 126/live 259: enable only the exact `role='bench'`, `execution_status='verifying'` sim seat; preserve its L3 demotion reason and evidence-reset epoch;
  - bench 239/live 381: retire/release the graduated certification record with `allocator_release_certified`; preserve the enabled, verified `role='live'` strategy unchanged.
- Add an owner-only append-only table, `evidence_velocity_ledger_reconciliation_decisions`, containing stable decision keys, exact identifiers, decision type, source transaction/event evidence, full before/after JSON objects, provenance, repair transaction, actor, and timestamp.
- Install an immutable `BEFORE UPDATE OR DELETE` trigger. Grant no runtime access and no new application-table privileges.
- Support only two safe paths: fresh atomic application, or exact all-nine idempotent reapply. Refuse partial/mismatched prior decisions.
- Before commit, require every inverse-audit counter to be zero, insert exactly nine immutable decisions, rerun the audit assertion, and print a compact receipt.
- Keep `evidence_velocity_baseline_audits` unchanged; it remains truthful historical install evidence.

### 2. Add a disposable PostgreSQL shell harness

Create `scripts/__tests__/migrate_evidence_velocity_bench_reconciliation.test.sh`, following the dynamic non-5432 PostgreSQL 16 Docker pattern in `scripts/__tests__/migrate_evidence_velocity_allocator.test.sh`.

- Seed production-shaped rows with the exact nine identifiers and lifecycle states plus a clean control seat.
- Apply the real allocator migration first so the test exercises the actual audit functions and constraints.
- Prove the initial `0,0,0,0,9,0,9` state, all nine exact outcomes, preserved L3/live provenance, immutable decision records, final `0,0,0,0,0,0,0`, and byte-stable idempotent reapply.
- Add loud refusal/atomicity cases for wrong identities, changed baseline counters, account role/activity drift, real-account linkage, open positions, competing occupants, changed winner/L3/promotion state, partial prior decisions, advisory/row lock contention, and a deliberately late invariant failure.
- Prove every refusal leaves all business rows unchanged and commits no decision records.
- Prove runtime/non-owner roles cannot execute owner audit functions or write the decision ledger.
- Include a test-only rollback transaction that restores only repair-owned fields from immutable snapshots and appends rollback decisions; do not add a permanent callable rollback function.

## Ideal State Criteria

1. **Stub-harness end-to-end:** the disposable shell harness runs against a dynamically published non-5432 PostgreSQL container and proves success plus loud failure/rollback behavior.
2. **Intended-file equality:** the staged file set is exactly the two files named above; no unrelated primary-checkout plan or runtime files enter the commit.
3. **Claim falsification preserved:** the migration refuses unless the live initial audit is exactly `0,0,0,0,9,0,9` and every embedded row identity/state still matches the observed evidence.
4. **Per-row authority:** all nine decisions are independently encoded and verified; no mass enable, mass retire, role-wide update, or fuzzy predicate exists.
5. **Position/account safety:** every mutation is protected by the shared advisory lock, exact row locks, zero-open-position checks, and zero prop-account-link checks.
6. **Durable provenance:** exactly nine immutable repair decisions preserve before/after state and the historical psql/L3/promotion evidence.
7. **Correct repaired state:** post-repair audit returns zero duplicate winners, zero multi-occupancy, zero bench/live inverse divergence, and zero aggregate ledger divergence.
8. **No rollout expansion:** allocator TypeScript, thresholds, wrappers, timers, and services are unchanged; the migration introduces no unattended production write path.
9. **Independent review:** security, code-quality, test-coverage, silent-failure, and cross-vendor/blinded closure gates find no blocking issue.
10. **Live evidence:** after merge/deploy, the owner migration applies on `ralph-live`, live strategy 259 hot-reloads into the enabled bench cohort, live strategy 381 remains enabled/live, and #1099 receives the SHA plus pre/post audit and decision receipts.

## Verification and delivery

1. Create an isolated worktree from fresh `origin/main`; delegate the E4 diff to Forge with the DB-safety preamble and read-only acceptance gates.
2. Run the new shell harness and any existing allocator migration tests it composes with; inspect the actual SQL diff and staged-file equality.
3. Open the PR early, then run `/security-review`, `/code-review high --comment`, targeted reviewer agents, and the E4 cross-vendor/blinded closure gate. Fix and re-run on any finding.
4. Squash-merge only after all gates pass; pull the merged SHA on `ralph-live` through the git-only deploy plane. No service/timer restart is expected.
5. Re-resolve `ralph-live` host identity, confirm all nine targets are still flat, echo `current_database()`, `inet_server_port()`, and `current_user`, then apply with the `postgres` owner connection.
6. Capture the exact pre-audit, nine decision receipts, post-audit, final target rows, privilege checks, and executor hot-reload evidence.
7. Comment the evidence on #1112 and #1099, verify #1112 closes, and leave #1099 bounded-write activation blocked on its remaining real-session shadow gate rather than implying this repair satisfies that separate prerequisite.
