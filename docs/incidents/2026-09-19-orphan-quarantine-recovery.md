# Orphan-quarantine recovery receipt — 2026-09-19

Issue: #1976

## Scope

The 2026-09-18 post-market audit identified seven forward-test seats whose
durable orphan quarantine remained set after the broker position had closed.
This receipt records the bounded production recovery. It does not authorize or
record a bulk clear of any other quarantine.

## Pre-clear evidence

At 2026-09-19 19:43–19:46 UTC, the production `clear_orphan` safety path made
strict reads from CrossTrade's NinjaTrader-connected `/positions` and `/orders`
endpoints. Every read returned HTTP 200. Each named account had zero open
positions, and each named instrument had zero working orders with remaining
quantity. Ralph also had `current_position = 0` and no open `live_positions`
ledger row for every seat.

None of the seven sim accounts had a linked `prop_farm_accounts` follower, so
there was no funded follower exposure to reconcile.

| Strategy | Sim/broker account | Instrument | Quarantined since (UTC) | Broker positions | Matching working orders | Open Ralph ledger rows |
|---:|---|---|---|---:|---:|---:|
| 253 | SimRalph-7 | GC.v.0 | 2026-08-31 12:15:44 | 0 | 0 | 0 |
| 321 | SimRalph-24 | RTY.v.0 | 2026-09-10 12:00:01 | 0 | 0 | 0 |
| 365 | SimRalph-10 | UB.v.0 | 2026-08-26 15:29:53 | 0 | 0 | 0 |
| 489 | SimRalph-98 | YM.v.0 | 2026-08-26 15:30:38 | 0 | 0 | 0 |
| 491 | SimRalph-100 | YM.v.0 | 2026-08-26 15:31:24 | 0 | 0 | 0 |
| 543 | SimRalph-152 | NQ.v.0 | 2026-08-31 12:15:34 | 0 | 0 | 0 |
| 1109 | SimRalph-125 | ZS | 2026-08-31 12:15:25 | 0 | 0 | 0 |

## Recovery

Each seat was cleared individually on `ralph-live` with:

```text
python -m src.live.clear_orphan --strategy-id <id> --confirm
```

The CLI repeated its strict broker-position check immediately before each
write and reported `Broker confirms FLAT`. Each command updated exactly one
`live_strategies` row and closed zero `live_positions` rows.

Post-clear verification showed all seven rows with
`orphan_quarantined_at IS NULL`, `current_position = 0`, and zero open ledger
rows. The live executor detected the field-fingerprint changes and hot-reloaded
the strategy set without a process restart: strategies 253, 321, and 365 were
detected at 19:46:09 UTC, and strategies 489, 491, 543, and 1109 were detected
at 19:48:04 UTC. Both reloads completed successfully.

## Out-of-scope quarantines

Five other strategies remained quarantined and were not modified: 1028, 1029,
1041, 1121, and 1124. Strategy 1121 still had `current_position = -1` with no
open local ledger row, so it specifically requires separate stale-state
investigation rather than a routine clear.
