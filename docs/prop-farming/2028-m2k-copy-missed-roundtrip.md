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
