# Issue #1978 — MCL price-frame sanity signal (2026-09-18)

## Disposition

The signal was a contract-roll coverage limitation, not a source-price defect.
The post-market detector correctly measured a whole-root basis move, but its
recommendation rendered that basis signal as the cohort's `$750` per-leg
outlier sensitivity. Those are separate detector legs.

## Source cohort

The production `nt_executions` cohort contained eight classified source fills
on three seats, all on `MCL OCT26`:

| Strategy | Role | Source seat | Fills | UTC span |
|---|---|---|---:|---|
| 1024 (`mr`) | live | `SimRalph-64` | 4 | 13:30:24–20:01:06 |
| 1218 (`rsi_bounce`) | bench | `SimRalph-41` | 2 | 13:30:25–20:02:00 |
| 1139 (`rsi_bounce`) | bench (disabled after session) | `SimRalph-39` | 2 | 13:35:12–20:01:45 |

No prop-account mirror was attached to any of these source seats.
The persisted rows came from the NinjaTrader execution export
`NinjaTrader Grid 2026-09-18 04-05 PM.csv`; the CSV and database values match.
For MCL, one tick is `0.01` points / `$1` and one point is `$100` per contract.

## Independent reconciliation

The root-level audit parquet was on the incoming contract and printed prices
about 5.3 points below the outgoing contract at the open and about 4.1 points
below it near the close. Production's dated CrossTrade resolver still selected
`MCL 10-26` on September 18 and selected `MCL 11-26` on September 19. Thus the
reported `$537.12` move was the changing calendar spread at the scheduled roll,
not a per-leg `$750` anomaly.

A read-only IBKR historical request for the exact October contract (`MCLV6`,
expiry 2026-09-21) independently placed seven source fills inside their matching
one-minute high/low. The eighth was five ticks (`$5`) above the IBKR minute high,
far below the detector floor and consistent with normal cross-feed/timestamp
spread. Representative checks:

| UTC minute | Source fills | IBKR MCLV6 low–high |
|---|---:|---:|
| 13:30 | 103.03 | 103.03–103.24 |
| 13:32 | 103.32 | 103.19–103.35 |
| 13:35 | 103.28 | 103.26–103.33 |
| 13:45 | 103.29 | 103.14–103.30 |
| 20:01 | 99.73, 99.78 | 99.70–99.73 |
| 20:02 | 99.75 | 99.69–99.77 |

No fill showed evidence of a bad price frame.
The production exact-contract quote heartbeats also tracked the outgoing
October frame throughout the fills; the frozen-tick assessment was clean for
seven of eight legs and reported one uncovered leg, not a stale contract clock.

## Coverage decision

The `$750` absolute per-leg floor remains the declared, empirically calibrated
resolution from issue #1417; lowering it without exact-contract reference data
would recreate calendar-basis false positives. Roll-session whole-root basis
moves now add `G_SINGLE_FRAME_ROLL_TRANSITION_UNASSESSED`, including the outgoing
and incoming contracts and the requirement for an exact-contract reference.
That explanatory G does **not** suppress `H_SINGLE_FRAME_BASIS_SHIFT`: a future
roll-day cohort stays alerting until independent exact-contract evidence clears
it. Per-leg outlier detection also stays active, so neither a uniform nor a
seat-specific frame error can be hidden by calendar metadata alone. The manual
IBKR reconciliation above supplies that independent evidence for this incident.
