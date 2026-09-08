# Alert triage activation (#1312)

R1 (`repeat_alert_killer.py`, #1311) runs nightly on `ralph-live` at 09:00 UTC.
R2 (`critical_alert_promoter.py`, #1312) remains uninstalled and manifest-inert
until R1 has a verified clean live week. A closed #1311 issue, old alert data,
or successful dry runs do not establish that week.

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

R1 is classified DENY by `smoke-audit-timers.sh`: the audit checks its last run
and wiring but does not force additional filings with `--run`.

## Evidence required before R2

After at least 168 elapsed hours from the first successful R1 live invocation:

1. Inspect `engine/repeat_alert_killer.log` and the user service journal for the
   whole interval. Require a successful live run on every scheduled UTC date,
   no failed or missing runs, no truncated input, and zero reported errors or
   collisions. Investigate any failure and start a fresh clean-week interval
   after its fix. Dry-run and disabled/skipped invocations do not count.
2. Fetch issue bodies directly (including closed issues created during the
   interval) and verify that no key was duplicated while its earlier issue
   remained open. Do not use GitHub full-text search for HTML markers.
3. Run R2 with `--dry-run` under the same intended-host credential, review its
   actual candidate list, and select a real overlapping R1 case. Its action
   must be a comment on R1's issue, never a new R2 issue.
4. Land the R2 activation manifest change through review and the git deploy
   plane. Set `CRITICAL_ALERT_PROMOTER_LIVE=1` in the host-local
   `~/.config/ralph/alert-triage.env` only after the evidence above is
   recorded. Verify two live runs, bounded writes, acknowledged-key skips,
   unique markers, and exactly one critical-note comment on the overlapping
   R1 issue. Classify R2 for history-only timer smoke auditing when arming it.
5. Verify `smoke-audit-timers.sh live` and service/timer state before closing
   #1312. Document unrelated smoke failures separately; do not claim a clean
   audit if its exit code is nonzero.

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

These previews do not establish the clean week or live overlap acceptance.
Subsequent live receipts belong on #1312, with the actual timestamps.
