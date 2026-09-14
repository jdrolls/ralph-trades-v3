# Funded-account cash lifecycle

`engine/src/core/pa_lifecycle.py` is the pure, versioned reference model for
funded-account cash. It is intentionally separate from production persistence
and account operations.

## Metric contract

- `gross_withdrawals` is the amount removed from trading equity under the
  product contract.
- `trader_cash_received` is credited only on a settlement event, after the
  cumulative split schedule and transfer cost.
- `incremental_prop_costs` contains evaluation, activation, renewal, reset,
  payout, or other declared account costs. Brokerage transaction costs are
  already present in the backtest trade path and are never subtracted here.
- `net_cash = trader_cash_received - incremental_prop_costs` may be negative.
- Failure, consistency, payout count, and survival are diagnostics. They do not
  multiply or clip the net-cash objective.
- Cash settled before a later account failure remains received cash.

The baseline withdrawal policy is `earliest-valid-maximum-v1`: request at the
first eligible session close, up to the contract's formula and ordinal cap.
Request, equity debit, denial, and receipt are separate events. A payout after
the observation horizon is not cash received within that horizon. Transfer
costs remain a separate ledger field even though `trader_cash_received` is net
of them; every supported result runs equity/cash conservation checks.

The readable implementation owns the state machine. The batch adapter uses a
Numba-compiled chronological equity-point loop for the hot path, and randomized
fixtures require its complete event ledger to equal the readable path exactly.

Three perspectives stay distinct:

- direct PA/funded lifecycle from activation;
- fresh evaluation purchase through a dated pass/fail handoff, activation delay,
  one conditional activation charge, then funded settlement;
- continuation from a serialized existing-account state, with prior costs and
  receipts reported as sunk rather than charged again.

## Required identity

A supported rule bundle identifies firm, product, plan, phase, account size,
session-calendar identity, drawdown mode, effective date, rule version, and evidence. It separately models
the liquidation floor, drawdown lock trigger/floor, payout reserve, qualifying
days, consistency equality and retain-until-payout reset policy, minimum, caps, cumulative trader split, cadence,
settlement, and terminal payout count. Missing identity or malformed rules fail
loudly; an unsupported firm/size is not treated as a zero-cash outcome.

Each result records whether it is PA-conditional or an existing-account
continuation and includes both its complete starting state and ending state.
Continuation floors must be at least the floor implied by the contract and
historical peak; a weakened caller-supplied floor is rejected.

The rule resolver can construct only the following bundles, and only when the
caller explicitly supplies the exact product, plan, and rule-effective date:

- Tradeify Select Flex accounts purchased from 2026-09-01, based on Tradeify's
  published Select Flex policy;
- the operator-confirmed Bulenox legacy Master EOD agreement represented by the
  repository's existing 50K/100K configurations.

Firm name and account size alone always return an explicit unsupported cash
lifecycle. Other alternate-firm configurations remain unsupported until their
exact product and effective agreement are captured. Immediate/full-payment
timing is labeled as an assumption where used.

## Rollout boundary

The old `pa_avg_extracted` and composite `pa_score` keep their historical units
and historical non-conserving proxy behavior for exact replay. They are clearly
quarantined from new economic evidence. New outputs are exposed separately as
`pa_cash_lifecycle` and `pa_economic_score`; only those outputs debit gross
withdrawals and score unconditional net received cash. `CURRENT_SCORE_VERSION`
and the persisted top-level firm simulation contract remain unchanged. The
nested lifecycle/rule/result versions identify the new shadow evidence without
mislabeling legacy persisted scores.

Issue #1899 owns the database schema, population, inventory re-evaluation,
producer objective cutover, and score-version bump. Until that cutover, the new
metrics are shadow results only: no account assignment, purchase, payout request,
production database write path, or automated rescore is introduced here.
