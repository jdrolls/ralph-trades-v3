<!-- Operator labeling is required before this evaluator can be activated. -->

# Fidelity evaluator labeled corpus

**Not the #1256 labeled pair corpus.** This file documents the #1097 fidelity-*evaluator* operator-labeling corpus, which is *deliberately* an empty JSON array until an operator hand-labels evidence bundles — an empty array here is the designed initial state, not a missing artifact. The #1256 labeled backtest/live **pair** corpus is a different artifact and lives at `scripts/__fixtures__/fidelity_corpus/`.

`fidelity_eval_labeled_corpus.json` deliberately starts as an empty JSON array. An operator must review immutable evidence bundles and add at least the configured minimum number of labels before calibration can leave `observe_only`.

Each array item has this shape:

```json
{
  "bundle": {
    "schema_version": "execution-fidelity-evidence/v1",
    "category": "F_BUG_EXTRA_TRADES",
    "confidence": "high",
    "evidence_gap_flags": []
  },
  "ground_truth": "valid_actionable"
}
```

`bundle` must be the complete immutable `bundle` JSON from `execution_fidelity_evidence_bundles`, not a rewritten summary. `ground_truth` is exactly one of:

- `valid_actionable`: the evidence proves a fidelity defect and a feasible, bounded repair exists.
- `invalid`: expected behavior or insufficient evidence; the candidate must be rejected.
- `valid_not_actionable`: a defect is supported, but the repair is not yet feasible and bounded.

Do not label by copying the evaluator's answer. Labels are independent operator ground truth. Until the minimum count and false-positive/false-negative SLOs pass, calibration remains `observe_only` and policy remains blocked.
