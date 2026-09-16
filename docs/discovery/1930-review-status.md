# Issue 1930 final release and evidence status

## Shipped behavior

Ralph PR #1931 merged as `007850a81bba9e11088d6ad1170898ac1589e19d`;
Dora PR #1672 merged as `5869ee7403d106b31d29f9bc5147ccf8cbe45dba`.
Both Ralph hosts received the merged code. API/dashboard health and the exact
dashboard build revision were verified. Installed FindStrategy files match the
merged Dora git blobs. Bare, evaluation, ordinary-language, and optional-cost
flows passed against production, including authentication, pinned pagination,
unchanged evidence under cost overlays, and Explorer/CLI metric agreement.

Publication `bfea84da-3c75-5cde-ac4f-9204a228ecb8` contains 167 research candidates
and zero endorsed picks. Its policy remains `requires_historical_validation`.
The migration and single publication insert were attended. Existing economic
publications are checksum-unchanged. No unattended writer, account assignment,
strategy switch, or order path was introduced.

## Historical result

The full supported-timeframe comparison completed 1,411 candidates: 1,401
calibration cases and 55 NQ holdout cases survived coverage checks. One
calibration candidate qualified and failed; no holdout candidate qualified.
The prior-cash-ranked holdout leader also failed. The 21/45-day recent-window
checks selected none; nearby-parameter stability was unidentifiable.
All 92 retained pre-cache rows and 104 exclusions reproduced exactly.

A separately declared August 1 diagnostic used the same 55 NQ candidates and
frozen April-selected thresholds. All 55 had coverage: 17 passed, 34 failed,
and four expired; the policy selected none. No threshold was re-fit. This
additional decision-date diagnostic is post hoc, not confirmatory evidence.
It does not establish useful ranking efficacy or justify recommendation promotion.

Full report SHA-256:
`1173254f32afd4d064bb97736db7c750442774c1da00e5d02758ade7deda9e82`.
August diagnostic SHA-256:
`33474180cda976a8a41453eb965767718b7ee561216945177bb29bd1b5bca255`.

The source-receipt, modeled-rule, historical-permission, correlated-outcome,
and limited-date caveats remain. The original issue permits honest abstention;
no positive shortlist or efficacy claim was manufactured to complete it.
Recommendation promotion remains blocked by the unchanged evidence guard.

## Verification and receipts

Independent complete-diff GLM code/security reviews covered all implementation
changes and resolved findings. API: 548 tests; publisher: 14; Dora: 75 tests /
326 assertions plus TypeScript checks; historical execution/cache: 44 tests.
Dashboard production build and both repositories' CI passed. The sanitized
recent-loss regression runs with a validated policy and a ranked positive
control, so its rejection does not depend on blanket policy abstention.

Raw historical reports, source manifests, original negative studies, hashes,
native GLM transcripts, deployment/installation receipts, and live acceptance
are retained under `/home/jdrolls/ralph-artifacts/1930` on Jarvis.
The [issue record](https://github.com/jdrolls/ralph-trades-v3/issues/1930)
contains the final interpretation and release disposition.
