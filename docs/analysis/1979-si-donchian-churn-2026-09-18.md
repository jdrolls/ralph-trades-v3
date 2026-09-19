# SI Donchian seat 1269 churn review — 2026-09-18

Issue: #1979

Gate context: #1617

## Decision

The 49-second average hold is not evidence for a parameter change. The 10-tick
stop intentionally makes this SI strategy short-lived, but the current winner is
also decisively unfit for continued live assignment. Disable live strategy 1269;
do not tune or replace its parameters from this incident.

The #1617 dependency does not block this conclusion. The follower was not dark:
persisted NinjaTrader order events prove that the copier submitted the entry
orders and NinjaTrader rejected them. The post-market audit incorrectly treated
the absence of follower fills as absent telemetry because it only considered
`nt_executions`, not terminal copied-order events in `nt_order_events`.

## Evidence

Production evidence was read on 2026-09-19 for the 2026-09-18 Mountain session.

- Seat 1269 was enabled on `SimCT-Apex-2`, winner
  `e123b042-8342-41f2-ac06-3b736dc1e664`, instrument `SI.v.0`, with follower
  `APEX2573690000062`.
- The source opened six positions. Their durations were 32.5, 36.7, 33.5,
  49.6, 53.9, and 87.2 seconds (48.9 seconds average), for -$625 total.
- Source telemetry contained 12 execution rows. The follower contained no fill
  rows for the session.
- `nt_order_events` contains copied `Market` entry orders for the exact follower,
  SI contract, action, and source-entry windows. Each reached `Rejected`.
  NinjaTrader's local log gives the native reason as `Access is denied`.
- The current copier workspace contains the exact
  `SimCT-Apex-2` / `SI DEC26` / `APEX2573690000062` route armed. The production
  coverage reconciler reports 10 desired seats, 10 tabs, zero critical findings,
  and zero warnings. CrossTrade reports the account enabled and flat.
- The same follower produced 28 historical mirror fills, including 20 from
  2026-09-15 through 2026-09-17. Therefore the stream is not intrinsically
  unobservable; the 2026-09-18 event was an explicit broker/account rejection.

## Strategy comparison

Winner parameters were `period=13`, `sl_ticks=10`, `tp_ticks=44`, and one
contract on 5-minute bars.

The same-day backtest generated six trades. Five stopped within 0–7 minutes and
the sixth reached take-profit after 72 minutes. That establishes that rapid
stop-outs are expected with this stop width, although live entry timing and
three overlap-flatten exits shortened the observed lifecycle further.

Fresh edge evidence rejects the winner independently of the one-day churn:

| Metric | Current value |
|---|---:|
| Edge status | `edge_rejected` |
| Fresh score | 0 |
| Fresh trades | 1,205 |
| Fresh net profit | -$85,981.15 |
| Fresh profit factor | 0.7905 |
| Fresh max drawdown | $87,990 |
| OOS trades | 572 |
| OOS expectancy | -$55.93 |
| OOS expectancy CI low | -$105.93 |
| RTH realizable net | -$7,355 |

This evidence is strong enough to reject parameter fitting. Changing the stop
after observing one live day would confound a confirmed execution failure with
a strategy that already fails its broad OOS evidence.

## Remediation

1. Make the copy-parity audit correlate copied entry rejections from
   `nt_order_events` by follower, instrument root, side, quantity, and entry
   window. A confirmed rejection must remain an actionable execution finding,
   not downgrade to `mirror_telemetry_absent`.
2. Preserve terminal-account precedence and never treat rejected protective
   legs as rejected entries.
3. Disable only live strategy 1269 after confirming it has no open position.
   Leave the follower account state unchanged: `Access is denied` is broker-side
   evidence, not authority to invent a terminal account status.
4. Keep #1617 open for its broader desired-state repair and simulation-canary
   acceptance. This incident no longer depends on that work because exact
   follower rejection evidence resolves the telemetry ambiguity.
