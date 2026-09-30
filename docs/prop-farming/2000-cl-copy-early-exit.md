# Issue #2000: CL follower early exit

> **Current policy (#2023):** This is the historical incident and rollout record,
> not current operator instructions. Existing unrearmed route rows remain evidence;
> they do not veto entries, and no rearm is required to resume an enabled strategy.
> Do not repeat the SQL, allowlist, or restart steps below. Continue investigating
> copier divergence through alerts, native fills, and position reconciliation.

On 2026-09-22, strategy 1308's source `SimCT-Bulenox-3` earned $3,720 on
two CL positions while active follower `BX103090-09` earned $160 in the
post-market fill reconstruction. The $3,560 net / $3,680 gross divergence is
real. `follower_copy_episodes.id=1941` independently records the follower
flat at 18:37 UTC with the source still short two contracts until 19:35 UTC.

The mirror's second exit was a 2-contract market buy at 18:35:39 UTC, order
name `External`, while the source's actual NT exit did not occur until
19:34:57 UTC. NT canceled the copied bracket orders when the external buy
flattened the follower. The order origin is external to Ralph's normal
CrossTrade source order path; the available NT records do not establish who
initiated it. The first mirrored position also has incomplete execution
telemetry: the copied close order reached `Filled` for two contracts in NT,
but only one exit execution was persisted in `nt_executions`. Its `$-40`
reconstruction is therefore a lower-confidence estimate, not proof of a
still-open follower contract.

The live copy-episode detector already classified the second trade as
`follower_early_exit`, but the source was observe-only. The systemd drop-in
`1663-copy-episode.conf` allowed only `SimCT-Bulenox-1`. The reviewed unit
adds `SimCT-Bulenox-3`; the historical episode must also be armed as an
exact-route halt so a restart cannot forget the incident. The gate then
blocks new normal entries for source `SimCT-Bulenox-3`, follower
`BX103090-09`, contract `CL.v.0`. Exits, protection, flattening, and
reconciliation remain available.

## Attended rollout

1. Confirm the current broker positions and working orders for both accounts
   are flat/clear. Check exact-route copier coverage with
   `copier_coverage_reconcile.py --check-seat SimCT-Bulenox-3 --check-instrument CL --check-follower BX103090-09 --check-firm Bulenox`.
2. On `ralph-live`, pull the merged commit. Install
   `scripts/systemd/ralph-live.service` to `/etc/systemd/system/ralph-live.service`.
   Remove the older `1663-copy-episode.conf` override, which otherwise wins
   over the new base-unit allowlist. Run `systemctl daemon-reload` and inspect
   `systemctl cat ralph-live` to confirm both sources are armed.
3. Run `scripts/ops/contain_2000_copy_route.sql` once with `psql -v ON_ERROR_STOP=1`
   after the flatness check. It requires the exact persisted early-exit
   evidence and refuses to overwrite an existing or rearmed halt.
4. Restart `ralph-live`, verify that the process is active, the exact route
   halt is present with `rearmed_at IS NULL`, and its new-entry gate returns
   `copy_episode_route_halted`. Verify other routes are not halted by this row.

Rearm requires the established attended `rearm_copy_route_halt` workflow with
verified copier configuration, account flatness, and native order evidence.
The cause of the external buy must be resolved before that rearm.

This change activates an existing unattended write path for future terminal
copy episodes on the newly allowed source. The one-time historical route
halt is an attended production DB write. No deploy trigger changes.
