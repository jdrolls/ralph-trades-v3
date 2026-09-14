# Backtest transaction-cost and fill contract

Issue #1900 separates economically correct transaction-cost units from optional
fill assumptions. The implementation lives in
`engine/src/backtest/execution_profile.py`.

## Cost contract

The backtest kernel accepts exactly one USD **full round-trip cost per one
contract** and subtracts it once from each completed trade. Human-facing rates
declare `per_side` or `round_trip` basis and `all_in` or `commission_only` kind.
Exchange/regulatory components are separately per-side and cannot be added to an
all-in rate. Negative, nonfinite, mixed-unit, and unsupported inputs fail loudly.

The historical `fee` key is a documented adapter: configured instrument-table
rates are per-side, while the no-key `$4` fallback is an unverified historical
round trip. Unknown instruments never use ES economics in shared callers.

Current instrument-table values are labeled unverified because their broker
statement components/effective dates have not been reconciled. Correct unit
arithmetic does not turn an old configured rate into a claim about today's
tariff.

`Profit` and every point in `EquityPath` are net of the complete round-trip cost;
`MAE` remains gross price excursion. Charging the complete amount throughout the
path is the conservative version-1 timing convention. Eval/PA simulators receive
`TransactionCost` only to validate that net paths can be interpreted; they do
not subtract it again.

## Fill profiles

- `historical`: stop gaps anchor at the stop, TP fills on touch, time-of-day
  multiplier off. Replay only.
- `baseline`: a stop-market gap anchors at the observed bar open, resting TP
  limits fill on touch, time-of-day multiplier off.
- `stress`: observed-open gap stops, TP requires trade-through (or an open beyond
  the resting limit), and time-of-day impact is on.

Entry, stop, and forced-close fills use the existing volatility-impact model;
spread is represented within that model. Intrabar ambiguity remains explicitly
`stop_first`. A resting limit is modeled at its exact limit price, including a
favorable gap: the stress profile delays a touch rather than manufacturing an
execution through the limit. This is deliberately conservative and never
violates the limit.
The position and its equity path remain live until a later modeled exit.

The legacy Python backend supports profiles without time-of-day impact and
rejects unsupported profiles instead of silently discarding a feature.

## Provenance and rollout

Trades carry cost/fill versions and hashes, the cost product and number of cost
contracts, a composite execution-assumptions hash, and mini-equivalent quantity
fields. Contract scaling conserves gross P&L and costs, records both source and
target cost identities, and preserves path-terminal equality. Legacy Apex phase
evaluation consumes this already-net result and does not subtract a second fee.

Discovery, firm scoring, refresh, validation, and audit callers all use the
shared resolver. They explicitly select the labeled historical replay until the
fenced inventory/producer migration in #1899. This prevents deployment of the
contract from silently mass-rescoring or mixing stored model epochs. Direct/new
backtester use corrects per-side costs independently of any fill choice.

Discovery run provenance and in-memory firm/refresh/re-evaluation results carry
the complete contract. Fresh-trade JSON carries per-trade versions and hashes.
Persisted typed firm-score/history columns and the corrected production score
epoch remain deliberately owned by #1899; this change does not claim those rows
have corrected economics or complete typed provenance.

The legacy phase simulator's removal of its second fee subtraction is labeled
`net-profit-no-second-charge/v2`. Metadata-free old trade artifacts now fail
closed during sizing; operators must explicitly adapt them as historical replay
inputs instead of allowing current costs to be guessed.

Nightly re-evaluation records the current Apex result but suppresses its delta
against the unversioned stored discovery score, including that epoch mismatch in
`degradation_reason`. #1899 will restore the comparison after both sides carry a
typed, comparable score epoch; until then the mismatched Apex component cannot
trigger degradation feedback or an account action.

Read-only decomposition on an installed data set:

```bash
cd engine
python scripts/compare_execution_profiles.py \
  --instrument ES --strategy orb --days 90
```

The JSON output holds the data window, parameters, model identities, fees-only
delta, each fill lever, combined result, exit counts, and eval/PA outcomes. It
does not write the database or mutate live assignments.
