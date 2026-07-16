# NinjaTrader sim-account provisioning and capacity ramp

Issue #1101 provisions `SimRalph-N` accounts through the normal NinjaTrader desktop UI. It does **not** use an internal NinjaTrader method, touch `NinjaTrader.sqlite`, create strategies, or submit orders.

## Safety contract

- Run only in the logged-in `Administrator` desktop session on `nt-windows` (`NINJATRADER-JDR`). SSH is a launcher only; it cannot drive the desktop.
- The provisioner accepts only the numbered `SimRalph-<N>` namespace. `SimRalph-test` and every `SimCT-*` account are excluded.
- It reads visible account names before each creation, checkpoints after every new name, and skips names already present.
- Any missing/changed UI element, duplicate creation, unavailable Control Center, or unexpected post-create state stops the run and saves a desktop screenshot plus a result manifest. Do not bypass that failure by manually continuing the script.
- The PowerShell task uses Windows PowerShell 5.1's `Interactive` logon type; no password or other credential is stored in the task definition.
- No account is usable capacity until the read-only NT ↔ CrossTrade ↔ Ralph audit exits 0.

## Install and pilot

Copy `scripts/ninjatrader-provisioning/` to the Windows host, then in an elevated PowerShell session **while the intended operator is logged on**:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\Install-RalphNtProvisionTask.ps1
```

Confirm the task is constrained correctly:

```powershell
schtasks /Query /TN RalphNtSimProvision /V /FO LIST
```

Update `simulation-defaults.json` only after the five-account UI spike has captured the approved visible label/value pairs for this NT build. It starts with `{ "settings": {} }`, which means no guessed defaults are silently applied.

Run the five-account pilot from the desktop first:

```powershell
.\Provision-SimRalphAccounts.ps1 -From 52 -To 56 -BatchSize 5 -DryRun
.\Provision-SimRalphAccounts.ps1 -From 52 -To 56 -BatchSize 5
```

To launch the installed task remotely, stage a bounded request and trigger it only after an operator has logged on:

```bash
ssh nt-windows 'powershell -NoProfile -ExecutionPolicy Bypass -File C:\ProgramData\Ralph\NtProvisioning\Set-RalphNtProvisionRequest.ps1 -From 52 -To 100 -BatchSize 50 -DryRun -Start'
```

`Set-RalphNtProvisionRequest.ps1` writes only the bounded request JSON, then `schtasks /Run` starts the InteractiveToken task. The scheduled task reads the request and drives the desktop only in the logged-on session. It is not an unattended scheduler.

## Reconcile each batch

Copy the checkpoint or result JSON from `C:\ProgramData\Ralph\NtProvisioning` to a trusted Ralph host. Then run this command on that host with explicit non-production test/readonly database configuration as appropriate:

```bash
bun scripts/audit_sim_account_capacity.ts \
  --nt-manifest ./checkpoint.json --from 52 --to 56 --json
```

The command makes only three reads: the NT manifest, CrossTrade `GET /accounts`, and `sim_accounts`. It returns:

- `0`: exact agreement for every requested name (earlier/later provisioned ranges are reported as out-of-scope context);
- `2`: discrepancy; stop expansion and investigate;
- `1`: malformed input, credentials, API, or DB connection failure.

After a green read-only audit, use the existing capped reconciler to make the required Ralph rows. It remains separately write-capable and defaults to at most 50 inserts:

```bash
bun scripts/reconcile_sim_accounts.ts --dry-run --from 52 --to 56 --limit 5 --json
# Review names, then run the same bounded command without --dry-run.
```

`--from` and `--to` are an inclusive closed range and must be supplied together.
The range width must fit within `--limit`; a malformed, incomplete, reversed, or
over-cap range fails before any API or database access. In range mode, only exact
numbered `SimRalph-N` names inside that range are eligible; bare and legacy names
remain supported only by the reconciler's pre-existing unscoped mode.

Run the three-way audit again after reconciliation. It is intentional that the audit fails before the database rows exist.

## Capacity stages and stop policy

Do not skip stages: `5 → 50 → 100 → 200 → 400 → 600`. For each stage, run the provisioner in bounded batches (maximum 50), reconcile, then capture a baseline report:

```powershell
.\Invoke-CapacityStage.ps1 -Stage 50 -AuditCommand '<the audited command for this stage>'
```

The JSON report records process working set, CPU, handles, UI responsiveness, audit result, and the manual evidence checklist. Add the following measured values to the same stage report before approving the next stage:

| SLO | Required evidence | Stop condition |
| --- | --- | --- |
| NT health | startup/reconnect duration; crash/error count; UI responsiveness | crash, disconnect, or unresponsive UI |
| Process capacity | working set, CPU, handles before/after | locally approved ceiling exceeded or material regression |
| CrossTrade | `/accounts`, webhook, position and execution latency/error rate | errors or latency outside the approved baseline |
| Provider recovery | complete account list after reconnect | any missing/duplicate generated name |
| Ralph | zero-diff three-way audit | any mismatch or reserved/manual name |
| Market data | active-seat and idle-seat test | idle account cannot originate until the documented warmup/restart remedy succeeds |
| Order plumbing | one operator-created disposable sim-order smoke test | failed order or an order placed on an unintended account |

Stop expansion on any SLO failure. Leave excess accounts cold and exclude them from allocation; never delete accounts or alter NinjaTrader data files as rollback. Existing gotcha #92 applies: idle sim accounts may lose market-data subscriptions. Only explicitly allocated seats may originate trades or subscriptions, and synthetic smoke orders are plumbing evidence only, never archetype-certification evidence.

Record the final safe ceiling and stage reports in the #1101 issue, then feed that ceiling back to #1095 before enabling more active seats.

## 2026-07-15 interactive-spike handoff

The same-session launcher, pywinauto runtime, and AutoHotkey bridge are installed on `nt-windows` at `C:\ProgramData\Ralph\NtProvisioning`. The scheduled task `RalphNtSimProvision` is constrained to the logged-in `Administrator` session. No NinjaTrader password is stored in the task, scripts, repository, or request JSON; an operator signs in directly to NinjaTrader and leaves its normal session active.

Verified UI facts for this NinjaTrader build:

- The Accounts-grid context menu contains **Add Simulation Account...**. It is owner-drawn/transient, so opening it and selecting its visible first item must happen in one interactive helper process.
- The Account form is exposed as a transient subtree of the Control Center, not a separately titled UIA window. Its Name editor is `AccountWrapperPropertyGridEditorName`; its visible OK button has automation id `btnOk`.
- NinjaTrader owns the visible `Sim` prefix for simulation accounts. The provisioner accepts and records the canonical `SimRalph-N` name, but supplies the form suffix `Ralph-N`; entering `SimRalph-N` into the editor creates the unintended visible name `SimSimRalph-N`.
- `SimRalph-53` was accepted by the normal Account form. A subsequent normal-UI retry returned NinjaTrader's duplicate-name error, proving the account exists. It is **not yet a completed pilot**: its post-create reconnect/display and the required CrossTrade/Ralph reconciliation are still unverified.
- NinjaTrader emits a post-create notice requiring a **connection disconnect/reconnect** to make the account change effective. Prefer that native connection lifecycle; do not force-kill NinjaTrader after creation, because that can discard pending UI persistence.
- The `Connections` menu can be obscured by NinjaTrader's unrelated Auto Rollover Notification. Dismiss that informational popup before selecting the target connection's visible disconnect/connect action, and capture a screenshot after each transition.

### Fresh-session continuation

1. Confirm NinjaTrader is already logged in by running `capture-desktop` through `RalphNtSimProvision`; do not retrieve or write credentials.
2. Use the visible Accounts UI to verify `SimRalph-53`; if it is not listed, retry only its normal UI creation and treat NinjaTrader's duplicate-name dialog as evidence it already exists. Clear the Error and Account dialogs with `recover-dialog` before further attempts.
3. Complete the native disconnect/reconnect and prove `SimRalph-53` is visible and connected. Capture both the Accounts-grid screenshot and a new `nt-ui-inspection.json` lookup result.
4. Only then create `SimRalph-54` through `SimRalph-56`, one account at a time, checkpointing and reconnecting as required. Do not advance to the 50-account stage.
5. Run the read-only NT ↔ CrossTrade ↔ Ralph audit and stop if it does not exit 0. A production reconciliation write requires its own bounded, reviewed step.

The helper scripts are troubleshooting aids for this spike; the durable safety contract remains the PowerShell provisioner, machine-readable checkpoint/audit artifacts, and the staged capacity policy above. Keep all task logs and screenshots under `C:\ProgramData\Ralph\NtProvisioning` and attach only sanitized evidence to the issue.
