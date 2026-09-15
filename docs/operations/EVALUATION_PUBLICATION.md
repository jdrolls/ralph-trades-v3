# Purchased Apex evaluation evidence

The attended publisher supports the verified Apex 50K **Tradovate intraday**
evaluation and its intraday PA handoff. It does not assign strategies or trade.
Other platforms and products need their own verified contract.

## Purchase context

Supply a JSON file with `platform: "tradovate"`,
`economic_context: "purchased_untouched"`, `fee_plan: "standard"` or
`"no_activation_fee"`, numeric `evaluation_fee`, numeric `activation_fee`, and
`horizon_days: 90`, plus the receipt's ISO `purchase_date`. Obtain fees from the purchased plan; do not infer the
activation fee from a promotional purchase price.

The paid evaluation fee is sunk and disclosed separately. Cash ranking and
expected incremental outlay exclude it. Activation is charged only after a
simulated pass. Passing the evaluation is not a cash receipt. The same strategy
continues into PA at permitted sizing, with a next-day activation policy and
11 US banking days of settlement delay. There is no retry/purchase campaign.

## Replay and publish

After review and merge, deploy the committed source through the deploy skill.
Apply `scripts/migrate_2026-09-15_1926_evaluation_publications.sql` using the
repository's database migration procedure before restarting the new API.
Use a clean checkout and the engine's locked Python environment on discovery:

```bash
engine/.venv/bin/python scripts/evaluation_publisher.py \
  --context-json /path/to/purchase-context.json --output /path/to/replay.json
```

Review the artifact. It includes every captured winner once: either a fresh
replay or an explicit exclusion. Old run metrics/provenance are not substituted
for the independently verified current source and corrected backtest. The
sampling policy uses trade-session starts in the prior 365 calendar days with
complete subsequent 90-day observation; omitted recent starts are disclosed.
The remaining evaluation window is 30 calendar days minus account age on the
New York decision date; future-dated and expired accounts are rejected. A
yesterday purchase has 29 days remaining, even when untouched. Publication
resolution requires that same purchase date and remaining window.
An unexpected replay failure aborts publication. Transaction costs already
reduce trade paths; no additional aggregate transaction fee is invented.
Overlapping starts are empirical observations, not independent trials.
The replay uses the full GLOBEX session. A winner's research-only `best_session`
is retained as diagnostic metadata; the published execution identity and
consumer display use the session actually evaluated.

Publish the exact reviewed artifact from the same source commit:

```bash
engine/.venv/bin/python scripts/evaluation_publisher.py \
  --context-json /path/to/purchase-context.json --publish-report /path/to/replay.json
```

This creates an immutable evaluation epoch, economic rows, and a closed inventory
in one transaction. Identical retries return the existing publication. Closure
rejects partial/mismatching inventories; closed epochs reject additional rows.
The existing `ralph` economic-writer role receives EXECUTE on the two
SECURITY DEFINER epoch/closure functions, using the same database role as the
existing attended publication tools. These functions validate identities and
inventory under a transaction lock; callers cannot insert publication rows
directly. This grants a publication capability to that trusted role, including
any process holding its credentials, and does not create a scheduled caller.
PA's active epoch remains independent. There is no scheduled publication or new
deploy trigger.

## Read-only verification

Use FindStrategy's natural intent or account flags. Its resolver obtains the
immutable request from `/api/opportunities/resolve`, then its existing strict
client retrieves canonical results. No user-supplied hashes are needed.
Compare resolved product, fee context, source cutoff, inventory count, source
revision and canonical order. Missing scoped execution proof remains research
only and must not be represented as an actionable recommendation.

The publisher requires a clean tracked checkout and rejects untracked importable
Python/native modules under `engine/` or `scripts/`, so runtime source cannot
silently differ from the recorded Git revision. Ordinary data artifacts remain
allowed. Funded daily loss limits come from the verified product contract.
