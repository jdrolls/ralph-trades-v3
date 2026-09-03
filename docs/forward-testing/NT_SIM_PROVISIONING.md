# NinjaTrader sim-account capacity and reconciliation

Issue #1101 retires automated and computer-use account creation as an operating
path. The operator manually creates `SimRalph-<N>` accounts in NinjaTrader when
needed. This document covers the remaining safe, read-only evidence and
capacity-reporting path.

## Operating contract

Jonathan's full-agent authority is limited to the reviewed typed operational capability; it does not make this legacy provisioning/UI automation path a general command channel. The checked-in capability executor remains unavailable, so this document does not prove or direct a live agent lifecycle action.

- **Operator-managed creation is canonical.** Create accounts manually in the
  normal NinjaTrader UI, using only the numbered `SimRalph-<N>` namespace.
  `SimRalph-test` and all `SimCT-*` accounts are excluded.
- The account-creation scripts, interactive scheduled task, pywinauto runtime,
  and AutoHotkey bridge are retained as historical/troubleshooting components.
  They must not create additional accounts without fresh, explicit operator
  authorization for that specific use.
- The capacity reporter and audit do not create accounts, use NinjaTrader
  internals/SQLite, create strategies, or place orders. The audit is read-only
  and requires an explicit `DATABASE_URL`; it never falls back to a production
  database host.
- A reconciliation command is separately write-capable. Treat it as a reviewed
  operator action; it is capped at **50 or fewer** accounts per invocation.

## Provider-to-Ralph audit (canonical)

After manually creating a bounded range, reconcile the provider account list
with Ralph's `sim_accounts` rows. `--from` and `--to` must be supplied together
and form an inclusive closed range:

```bash
bun scripts/audit_sim_account_capacity.ts --from 53 --to 56 --json
```

The command reads CrossTrade `GET /accounts` and Ralph `sim_accounts`. It emits
`verification_scope: "provider_db"`, calculates `provider_db_agreement` from
complete, duplicate-free results in both sources, and sets `exact_agreement`
to `null`. CrossTrade is provider evidence, not a substitute for independent
NinjaTrader evidence.

Exit codes:

- `0`: complete, duplicate-free CrossTrade/Ralph agreement in the requested range.
- `2`: a provider/Ralph discrepancy; stop and investigate.
- `1`: bad input, missing credentials, API failure, or database connection failure.

Existing accounts outside the requested range are reported as context and do
not make the bounded audit fail.

## Optional stronger three-way audit

When an operator has a trusted, complete NT checkpoint/result manifest for the
same range, run the stronger audit:

```bash
bun scripts/audit_sim_account_capacity.ts \
  --nt-manifest ./checkpoint.json --from 53 --to 56 --json
```

The manifest must have `status: "complete"` and an identical `requested_range`.
This emits `verification_scope: "three_way"`. Only here is
`exact_agreement: true` a genuine NT ↔ CrossTrade ↔ Ralph verdict. A manifest
with missing or duplicate requested names causes exit `2`, even if the provider
and Ralph agree.

## Bounded Ralph reconciliation

If CrossTrade has the manually created accounts but Ralph does not, first review
the capped dry run:

```bash
bun scripts/reconcile_sim_accounts.ts --dry-run --from 53 --to 56 --limit 4 --json
```

Only after review may an authorized operator rerun that same closed range
without `--dry-run`. The range width must fit `--limit`, and `--limit` must not
exceed 50. A malformed, incomplete, reversed, or over-cap range fails before
network or database access. In range mode, only exact numbered `SimRalph-N`
names in that closed range are eligible. Rerun the provider-to-Ralph audit after
a successful reconciliation; use the optional three-way audit when trusted NT
evidence exists.

## Capacity reports and stop policy

`Invoke-CapacityStage.ps1` accepts any configured positive stage from 1 through
600. It is a read-only capacity reporter: it observes the NinjaTrader process,
runs the supplied read-only audit, and writes a report; it does not provision
accounts. Reports record `provisioning_mode: "operator_managed"` by default.
`ui_automation` is accepted only as an explicit legacy/troubleshooting label,
not authorization to create accounts.

This configured-capacity report does not direct or perform active-seat
market-data or order canaries; those controls are explicitly deferred to
#1095/#1100.

```powershell
.\Invoke-CapacityStage.ps1 -Stage 50 -AuditCommand '<provider-to-Ralph audit command>'
```

Fail closed: a nonzero or unparseable audit result, a scope/contract mismatch,
a missing/unresponsive NinjaTrader process, or any failed SLO stops expansion.
The report retains the audit's `verification_scope`; a green provider-to-Ralph
audit is not recorded as three-way agreement. Keep excess accounts cold rather
than deleting accounts or changing NinjaTrader data files. Capture process
working set, CPU, handles, responsiveness, provider reconnect/account-list
results, and the read-only audit output in each stage report. Any
missing/duplicate generated name, provider error, latency regression,
disconnect, crash, or unintended account activity stops the next expansion.

## Capacity ownership: #1095 and #1100

Account creation determines **configured** capacity; allocation and runtime
health determine **active** capacity. Keep those ownership boundaries explicit:

- **#1101** owns manual configured-account inventory, provider-to-Ralph
  reconciliation, optional NT-strengthened evidence, and capacity reports.
- **#1095/#1100** own active-seat allocation, activation/deactivation, and the
  configured-versus-active capacity decision used by the live system.

No audit or report automatically activates a seat. Only explicitly allocated
seats may originate trades or subscriptions; idle accounts remain cold until
#1095/#1100's active-capacity controls authorize them.

## Historical troubleshooting material

The existing UI automation components remain in the repository to inspect prior
incident evidence or troubleshoot an already-authorized legacy workflow. Their
presence is not standing authority to run them. Never use them to create more
accounts absent fresh explicit operator authorization, and never bypass a failed
or incomplete checkpoint by continuing automation manually.
