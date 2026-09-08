# Alert triage activation (#1312)

R1 (`repeat_alert_killer.py`, #1311) runs nightly on `ralph-live` at 09:00 UTC.
R2 (`critical_alert_promoter.py`, #1312) is owned by `ralph-live` and runs at
09:15 UTC. On 2026-09-08 the owner explicitly replaced the elapsed-week gate
with supervised spot testing. Activation still requires real-data previews,
live deduplication/overlap evidence, and an explicit host-local live flag.

R1 recognizes both routines' issue markers: if R2 files a one-off CRITICAL
before it becomes chronic, R1 reuses that issue. Where both issue markers
already exist, R1's issue takes precedence regardless of listing order.

Creation uses `gh api` against the REST issues endpoint. The host's older
`gh issue create` queries `defaultBranchRef` and fails with an Issues-only
credential even though issue reads and comments succeed. Keep the credential
scoped; do not add Contents access to accommodate that CLI implementation.
JSON request bodies use owner-only temporary files and never appear in argv.
Failed or ambiguous create requests consume R1's attempt cap, and any reported
GitHub error makes its process exit nonzero. R2 also counts failed writes
against its write-attempt cap.

## Credential and activation

Both service definitions require `%h/.config/ralph/alert-triage.env`. Provision
this host-local file as the `ubuntu` service user with mode `0600`. It contains
`GH_TOKEN` for a fine-grained token restricted to `jdrolls/ralph-trades-v3`, with
Issues read/write and metadata read. Never commit the token, print the file,
or put it in a command argument. Between `engine/.env` and the dedicated file,
the tracked `scripts/alert-triage-defaults.env` clears both GitHub token variables
and sets both live flags to zero. A missing credential file or an empty/missing
`GH_TOKEN` prevents service execution; a missing live flag stays dry-run even
if `engine/.env` has a stale live setting. The pre-start check uses bash's
builtin `test` so the secret is never expanded into an external command argument.

Keep `REPEAT_ALERT_KILLER_LIVE=0` in that file during the initial unit dry run.
Pull merged main on `ralph-live`, install R1's tracked service/timer into
`~/.config/systemd/user/`, and reload user systemd. Start the service and inspect
its journal before changing the host-local flag to `REPEAT_ALERT_KILLER_LIVE=1`.
Start the service twice, inspect the actual issues for unique routine markers,
then enable its timer. Record the live start timestamp and both summaries on
#1312. R1 limits new issues to five per invocation (growth comments are separate), so a second run may
legitimately file the next five deferred keys; it must never re-file an open key.

Both routines are classified DENY by `smoke-audit-timers.sh`: the audit checks their last runs
and wiring but does not force additional filings with `--run`.

## Supervised R2 activation

1. Run R2 with `--dry-run` under the intended-host credential and review its
   actual candidates. Select a real overlapping R1 case: the planned action
   must be a comment on R1's issue, never a second issue.
2. Land the R2 activation manifest change through complete-diff independent
   review and dedicated security review, then pull merged main on ralph-live.
   The manifest enables scheduling; the host-local flag still defaults to zero.
3. Start the tracked service in dry-run mode before setting
   `CRITICAL_ALERT_PROMOTER_LIVE=1` in the protected credential file. Run two
   consecutive live invocations, verify unique issue markers and the default
   five-write limit. For a bounded real overlap test, temporarily narrow the
   service's candidates with an `ExecStart` systemd drop-in appending the
   existing exclusion flags to the wrapper, run twice, and
   verify exactly one critical-note comment on the existing R1 issue. Remove
   temporary overrides before leaving the timer active.
4. Verify acknowledged-key exclusion with real SQL. A transaction-local
   temporary `alert_dedup` table can test a real candidate's acknowledgement
   without changing persistent production acknowledgements; roll back and
   close the connection afterward. Existing regression tests also cover caps
   and failures.
5. Verify service/timer state and the routine's history-only checks in
   `smoke-audit-timers.sh live`. Record timestamps and actual GitHub receipts on
   #1312 before closing it. Report unrelated fleet smoke failures separately.

For a failure or unwanted filing, stop and disable the affected timer, then
mask it (`systemctl --user mask ralph-repeat-alert-killer.timer` for R1).
Reset its host-local live flag to `0`. Existing issue bodies retain provenance;
this rollout does not close or delete routine-created issues automatically.

## Initial checks, 2026-09-08

The host-local credential authenticated as `jdrolls`; private repository
enumeration returned only `jdrolls/ralph-trades-v3`. Both routines completed
intended-host, read-only production dry runs with zero errors:

| Routine | Candidates | Would file | Deferred | Additional evidence |
| --- | ---: | ---: | ---: | --- |
| R1 | 97 | 5 | 92 | 35,589 rows; input not truncated; zero collisions |
| R2 | 102 | 5 | 97 | zero existing tracked keys or notes |

These previews alone do not establish live overlap acceptance.
Subsequent live receipts belong on #1312, with the actual timestamps.
