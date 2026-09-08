# Issue #1663: follower early exit evidence and containment

## Finding

Issue #1663 remains relevant to the current build. The September 2 MYM
round shows a real source/follower execution mismatch that is not explained by
the later #1659 source-only missed-entry fix.

On the source `SimCT-Bulenox-1`, strategy 803 opened position 17604 long at
53183 at `2026-09-02 14:18:33.832Z` (native execution row 39822). The follower
`BX-M103090070163` opened at 53185 at `14:18:32.997Z` (row 39821). Both TP
orders were submitted at the same 53283 limit:

* The follower order `2622472249` filled at `14:44:26.998Z`.
* The source order `c2a62b72f6d947cd825e6a1b012edc3e` remained Working and was
  cancelled at `15:21:23.300Z` when the source reversed.

The source position therefore stayed open for about 38 minutes after the
follower had exited. The source later filled a short reversal at 53130 and
position 17604 closed at `15:22:33.676Z` with realized P&L `-$26.50`.
Independent TP fills can happen even when the source and follower use the same
limit, so copy-route evidence cannot promise P&L parity by itself. It must
record the early follower exit as an execution-fidelity event.

## Current-build gaps

PR #1669 merged the #1659 `CopyEpisodeTracker` on September 3. Its tracker
records a follower entry, but an observation of follower-flat while the source
remains open does not retain a follower-exit timestamp. When the source later
goes flat, the tracker can classify the episode as `copy_pass`. There is no
regression fixture for a follower exit before the source exit.

The five-second source-exit debounce also needs a completion path. On
September 8, production recorded source-only MYM episodes for this route with
`source_exit_at` set but state still `open`; the source had gone flat and no
second settled observation arrived before inspection. An episode must eventually
classify after its bounded window without treating a later flat read as proof of
a copied round trip.

PR #1669 deliberately left `RALPH_COPY_EPISODE_ROUTE_HALT_ENABLED=false` in
production. The default remains false in `engine/src/config.py`, and the
production systemd unit does not set an override. This is an intentional
observe-only gate, not a failed migration. The #1659 episode and route-halt
tables are installed with the expected schema and grants.

The exact route currently passes the copier coverage check:

```text
GATE: copier-coverage mirrorable master=SimCT-Bulenox-1 instrument=MYM checked=1 critical=0
```

At the time of this investigation both accounts were flat and had no MYM
working orders. No live state was modified for this investigation.

## Fix and rollout design

The implementation extends the durable episode state machine to retain
follower exit timing and classify a follower exit before the source exit as a
terminal execution-fidelity failure. A bounded timing allowance covers
ordinary copier entry/exit lag; the September 2 multi-thousand-second lead is
outside that allowance. The terminal record retains the supplied order identities, observation timestamps,
canonical instrument key, and evidence window. Broker IDs are not invented when
the settled position observer has no native order evidence.

Containment arms only the exact source/follower/contract route and block
new entries for that route. Existing exits, protective orders, flattening, and
reconciliation must remain available. The detector must not blindly flatten a
follower or submit a catch-up order. Existing orphan and in-flight trade guards
remain necessary while the episode settles.

Release verification:

1. Add hermetic early-exit and delayed-settlement regression tests, including
   the 53283 source/follower TP case and a normal bounded-lag pass.
2. Apply and verify the forward migration
   `scripts/migrate_2026-09-08_1663_follower_exit.sql` before enabling the policy.
3. Re-run the exact-route copier coverage gate immediately before deployment.
4. Deploy with a reviewed scoped source allowlist for
   `SimCT-Bulenox-1`/`BX-M103090070163`/`MYM`, using `RALPH_COPY_EPISODE_ROUTE_HALT_SOURCE_ALLOWLIST=SimCT-Bulenox-1`,
   while retaining the global default off for unrelated routes.
5. Verify route-halt persistence and that an armed halt blocks only new route
   entries while source/follower exits and protective behavior still run.

The route is not claimed to be armed or rearmed by this document. A durable
halt may be rearmed only after documented operator verification of copier
configuration, account flatness, and native order evidence using the existing
`rearm_copy_route_halt` helper. No automatic flat-state acknowledgement is a
valid rearm.


The existing runtime canonical route key is `MYM.v.0`; the native executions
use `MYM SEP26`. Historical containment must use the runtime key to reach the
entry gate. The source allowlist selects which seats enforce policy; each
durable halt still selects one source, follower, and canonical instrument.

This change extends the existing unattended episode and route-halt database
writers to early-exit incidents. It does not write `live_strategies` or
`prop_farm_accounts`, and introduces no deployment trigger. Arming policy and
recording the verified historical incident are attended deployment operations.
