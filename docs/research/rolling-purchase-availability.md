# Rolling purchase replay evidence availability

The checked-in example is deliberately `synthetic_counterfactual`; it is not a
historical claim. At the 2026-09-14 review, current winner rows and score history
did not provide complete as-of candidate sets, discovery timestamps, certificate
events, fee quotes, and observed payout receipts for every past purchase boundary.
Therefore historical policy conclusions are **insufficiently identifiable**.

| Evidence | Available in current repository | Replay treatment |
|---|---|---|
| Candidate/run identity and frozen parameters | Partial | Include only when timestamped; otherwise unknown |
| Complete candidate universe, including rejected/retired | No | Cannot claim reconstructible history |
| As-of ranking and eligibility contract | Contract in #1902 | Required manifest ID; no alternate ranker |
| Funded lifecycle and cash costs | Contract/fixtures from #1898/#1900 | Required lifecycle and cost IDs |
| Certificate/provenance availability by decision time | Partial | Missing evidence blocks historical claim |
| Fees, payout requests/refusals/settlements | Partial | Only settled receipts finance later purchases |
| Revised data and observed-at timestamps | Partial | Future or equal-time evidence is rejected |

Run the sealed example with `PYTHONPATH=engine python3
scripts/replay_account_purchase_policy.py fixtures/rolling-purchase-input-v1.json`.
