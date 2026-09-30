# Issue #1663: follower early exit evidence and containment

> **Current policy (issue #2023):** This document records the original
> investigation and rollout proposal. Copy-episode and legacy halt state is now
> observation-only historical evidence; it is never an entry lock and does not
> require rearm. Divergence alerts and broker position management remain active.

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

At the time of the original investigation, PR #1669 left the route-halt policy
observe-only. Issue #2023 later retired autonomous copy-route and legacy entry
halts entirely. Historical halt tables may still contain incident records, but
they do not represent current permission state. The executor may hydrate these
rows as read-only historical evidence and to recover open episode continuity;
hydration never controls entry permission.

The exact route currently passes the copier coverage check:

```text
GATE: copier-coverage mirrorable master=SimCT-Bulenox-1 instrument=MYM checked=1 critical=0
```

At the time of this investigation both accounts were flat and had no MYM
working orders. No live state was modified for this investigation.

## Historical fix and rollout proposal

The original implementation extends the durable episode state machine to retain
follower exit timing and classify a follower exit before the source exit as a
terminal execution-fidelity failure. The terminal record retains supplied order
identities, observation timestamps, canonical instrument key, and evidence
window. Broker IDs are not invented when the settled position observer has no
native order evidence.

The proposal below was superseded by issue #2023 and is retained only as
historical context; do not use it as current deployment or operator guidance.

At the time, the route was not claimed to be armed or rearmed. The rearm
procedure described in the original proposal is historical; current entry
permission never depends on rearming a copy-route halt.


At the time of the proposal, the existing runtime canonical route key was
`MYM.v.0`; the native executions used `MYM SEP26`. The old design relied on
that runtime key to reach its entry gate and used a source allowlist to select
seats. This policy is retired; those rows now serve only as historical evidence.

The original proposal extended the unattended episode and route-halt database
writers to early-exit incidents. It did not write `live_strategies` or
`prop_farm_accounts`, and introduced no deployment trigger. These statements
describe the historical proposal, not current containment behavior.
