# Issue #2028: crossed Tradeify copier followers

The September 28 M2K source round trip from `SimCT-Tradeify-3` had no fill on
its DB-configured follower `TDFYSL50948981871`. NinjaTrader native executions
show its two-contract entry and exit copied to `TDFYSL50820595056` instead.
The reciprocal MNQ source route from `SimCT-Tradeify-1` copied to
`TDFYSL50948981871` instead of its configured `TDFYSL50820595056` (#2029).
This is a crossed live copier binding, not an absent copy.

Before the attended repair, saved `CopyTrading.xml` had empty follower lists
and produced `follower_off` alarms since September 14 despite native mirror
fills through September 25. That stale file did not attest runtime topology. The
`follower_missed_roundtrip` episode is valid for the configured follower, but
its durable entry halt does not repair the crossed bindings. PR #2031 added
`SimCT-Tradeify-3` to the source halt allowlist and inserted one exact route
halt on production; that entry veto conflicts with the owner-directed
activation policy in #2023. The follow-up release removes the Tradeify-3
allowlist addition. The historical halt row remains audit evidence and must
not be mistaken for proof of copier repair.

The operator corrected both exact tabs in the attended NinjaTrader UI and
saved the `CopyTrading` workspace on September 29. Screenshots show M2K from
`SimCT-Tradeify-3` ON only for `TDFYSL50948981871` and MNQ from
`SimCT-Tradeify-1` ON only for `TDFYSL50820595056`. Both crossed followers
are OFF. The newly saved file passes both exact copier coverage checks with
zero critical findings; the full coverage check also has zero critical
findings. DB positions and strict CrossTrade positions/orders were flat before
the attended rearm. The exact M2K halt row was durably rearmed at 02:05:50 UTC
and the live executor restarted at 02:05:58 UTC. This is configuration proof,
not new mirrored-fill proof. Keep #2028 and #2029 open until native fills prove
each source reaches only its configured follower and firm-side recent trades
agree.

## Tradeify-3 allowlist rollback

The operator chose to keep strategies 561 and 407 enabled. The exact route
halt is already rearmed, so this release removes the mistaken Tradeify-3
legacy auto-veto source allowlist entry rather than rearming it again. Before
the service restart, independently recheck global DB positions and strict
CrossTrade positions and working orders, as well as both corrected copier
tabs. A webhook acknowledgment is not a fill. Do not restart on unresolved
exposure or a degraded broker read.

The live unit is a system service. A git pull alone does not change its
effective environment. After the gate passes, install the reviewed unit at
`/etc/systemd/system/ralph-live.service`, run `systemctl daemon-reload`, and
inspect `systemctl cat ralph-live` including any drop-ins to confirm the
effective source allowlist no longer contains `SimCT-Tradeify-3`. Restart the
service and inspect its live process environment and an exact-route read-only
gate probe. The historical halt row is rearmed in the database. A future new
legacy copy episode could halt Tradeify-3 again if it is restored to the
allowlist; the independent broker-rejected-entry gate from #2020 remains in
force after this release.

After the reviewed release, observe the next natural strategy entries;
require native source and intended-follower executions, absence of fills on
the former wrong followers, and firm-side recent-trade confirmation before
closing #2028/#2029. Do not place a manual order into a funded copy route just
to create proof. No new live fill was present at the time of the attended
rearm, so the issues remain open.
