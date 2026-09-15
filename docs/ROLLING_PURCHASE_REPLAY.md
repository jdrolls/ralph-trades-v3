# Rolling purchase-policy replay

`engine/src/research/rolling_purchase_replay.py` implements issue #1897's pure,
offline chronology. `scripts/replay_account_purchase_policy.py` reads one sealed
JSON bundle and emits decision, account, event, and cash ledgers. It imports no
database, network, broker, scheduler, or production-control code.

## Input contract

The versioned manifest declares the experiment and ranking/lifecycle/cost
contracts (including the fill-model version), evidence class, UTC study boundaries, data/code hashes, seed, cash,
and account-slot budget. The bundle also carries:

- an availability matrix with explicit complete/partial/missing/unknown coverage;
- ordered decisions containing the whole frozen canonical candidate set, as-of
  timestamps, snapshot identity, eligibility/exclusion reasons, rank, fee quote,
  and reserved obligations;
- events with separate `event_at` and `observed_at` times. Requests/refusals are
  non-cash; a settlement must match a pending requested amount, and only
  `payout_settled` can fund a later purchase;
- stable account, attempt, seat, and program-lineage identities.

Continuing accounts keep their strategy. An activation explicitly declared as a
new funded account may select a funded strategy only when its availability
precedes the activation observation. Failures/expiry/closure release a slot;
unresolved accounts are right-censored. Opening cash + external contributions +
settled receipts - itemized prop fees must reconcile exactly to closing cash.

The top-level `input_hash` is SHA-256 over canonical JSON excluding that field.
Missing or changed inputs fail before replay. A producer can use `seal()` when
constructing a bundle; checked-in inputs should retain the literal hash.

## Reproduction

```bash
PYTHONPATH=engine python3 scripts/replay_account_purchase_policy.py \
  fixtures/rolling-purchase-input-v1.json
PYTHONPATH=engine python3 -m pytest -q engine/tests/test_rolling_purchase_replay.py
```

The checked-in fixture is deliberately `synthetic_counterfactual`, not a
historical profitability claim. Its availability matrix says that historical
candidate/certificate coverage is missing. Under its hand-calculated path, the
first $50 attempt settles $75 and later fails. The observed-related-failure
policy declines a second same-family attempt: closing cash is $125. A frozen
no-feedback comparator would pay another $50 and close at $75 with the second
account censored; holding cash closes at $100. This exercises accounting and
causality only—one synthetic path is not economic evidence.

## Research result and limitation

The harness and acceptance fixtures are reproducible, but repository history
does not by itself supply a complete contemporaneous candidate/certificate/fee
universe for the September historical purchases. Therefore the current honest
research conclusion is **historically unidentifiable**, not a positive purchase
or rollout recommendation. Prospective frozen snapshots and explicit source
exports can be evaluated later without changing this interface. No account
purchase, assignment, strategy rotation, cron, DB write, or trading control is
authorized or implemented here.
