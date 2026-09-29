# Issue #2028: crossed Tradeify copier followers

The September 28 M2K source round trip from `SimCT-Tradeify-3` had no fill on
its DB-configured follower `TDFYSL50948981871`. NinjaTrader native executions
show its two-contract entry and exit copied to `TDFYSL50820595056` instead.
The reciprocal MNQ source route from `SimCT-Tradeify-1` copied to
`TDFYSL50948981871` instead of its configured `TDFYSL50820595056` (#2029).
This is a crossed live copier binding, not an absent copy.

The saved `CopyTrading.xml` has empty follower lists and has produced
`follower_off` alarms since September 14 despite native mirror fills through
September 25. It does not attest the live NinjaTrader copier topology. The
`follower_missed_roundtrip` episode is valid for the configured follower, but
its durable entry halt does not repair the crossed bindings. PR #2031 added
`SimCT-Tradeify-3` to the source halt allowlist and inserted one exact route
halt on production; that entry veto conflicts with the owner-directed
activation policy in #2023. The follow-up release removes the Tradeify-3
allowlist addition. The historical halt row remains audit evidence and must
not be mistaken for proof of copier repair.

Keep #2028 and #2029 open until both exact bindings are corrected through the
attended, reviewed NinjaTrader capability path (#1617) and fresh native fills
prove each source maps to its configured follower. Verify no stale crossed
route remains and account positions/orders are reconciled before and after.

## Release gate for the Tradeify-3 allowlist rollback

Do not install the revised unit while either crossed route can create new
orders. The operator chose to keep strategies 561 and 407 enabled. First use
the attended NinjaTrader UI to remove both crossed follower assignments and
set the two exact configured bindings, then save and re-read the running tabs.
Independently read all four accounts' DB positions and strict CrossTrade
positions and working orders immediately before the change and again before
restarting the executor. A webhook acknowledgment is not a fill. Record these
results and the two exact UI tab views. The saved `CopyTrading.xml` alone is
not sufficient runtime proof.

The live unit is a system service. A git pull alone does not change its
effective environment. After the gate passes, install the reviewed unit at
`/etc/systemd/system/ralph-live.service`, run `systemctl daemon-reload`, and
inspect `systemctl cat ralph-live` including any drop-ins to confirm the
effective source allowlist no longer contains `SimCT-Tradeify-3`. Restart the
service and inspect its live process environment and an exact-route read-only
gate probe. The historical halt row remains unrearmed in the database; adding
Tradeify-3 back to the allowlist would reactivate it.

Only after the corrected UI topology and flat/order checks pass can the
Tradeify-3 veto be removed. Then observe the next natural strategy entries;
require native source and intended-follower executions, absence of fills on
the former wrong followers, and firm-side recent-trade confirmation before
closing #2028/#2029. Do not place a manual order into a funded copy route just
to create proof. A new live M2K mirror fill cannot precede this rollback while
the current exact-route entry veto remains active.
