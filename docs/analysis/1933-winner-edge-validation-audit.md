# Issue #1933 — winner edge-validation inventory audit

Audit date: 2026-09-15/16 UTC. Production access was read-only. No winner verdict,
appeal, threshold, recommendation, account, seat, order, or live guard was changed.

## Conclusion

The issue is current and the 46,922 → 423 funnel was real, but the evidence does not
support relaxing or removing the edge gate. The reduction is mostly explained by measured
strategy failure, followed by statistical uncertainty and insufficient evidence:

- In the separately timestamped census, 36,866 non-archived, mode-matched winners were
  rejected. Of these, 21,665 (58.77%) had nonpositive OOS expectancy, 14,542 (39.45%)
  had positive expectancy whose confidence interval included zero, and 659 (1.79%) had a
  positive lower confidence bound but an unrecoverable historical baseline/retention
  branch. Only 425 rows were currently validated.
- Another 3,384 rows were `discovered`: 3,377 had fewer than 20 OOS trades, four had
  terminal-looking metrics but a persisted reason that cannot be recovered from the row,
  and three had never acquired a score timestamp.
- The latest validator log confirms that the apparent backlog is actively processed. Its
  3,381 deferrals were dominated by 2,636 sub-20 samples and 651 uncomputable OOS metric
  samples. It also exposed two bounded defects: 88 permanently undeployable MBT rows are
  repeatedly sent to a scorer with no MBT config, and two legacy winners have a NULL
  discovery boundary.
- Historical provenance is incomplete. Of 40,675 non-archived, mode-matched rows, 15,459
  have no gate/fill/timestamp provenance and only 15 joined runs populate dataset hash,
  manifest, code revision, fill version, rule version, and run provenance. The database
  does not persist the scorer's decisive reason string. Those rows are explicitly unknown,
  not inferred passes or failures.
- A prespecified 16-row raw-bar replay reproduced 9/12 rows whose status was comparable
  under current semantics: both insufficient-evidence deferrals, all six current
  rejections except one that now has only six OOS trades, and both terminal appeals.
  Neither of the two sampled current validations survived current replay (one deferred
  with zero computable OOS trades and one rejected), and both legacy validations rejected.
  This small sample demonstrates stale-pass risk; it does not estimate a population rate.

The safe way to widen the usable pool is therefore to collect enough OOS evidence, repair
the bounded processing/provenance defects, and establish a version-aware refresh policy.
Turning uncertainty or unknown lineage into a pass, or tuning the threshold to a quota,
is not supported.

## Relevance and immutable baseline

Issue #1933 was opened immediately after the September 15 FindStrategy work, so it is not
obsolete. Its `time-gated` label was scheduling-only and was cleared by the explicit work
request. All referenced dependency issues were already closed; none blocked this audit.

The immutable baseline remains distinct from the live census:

| Field | September 15 baseline |
| --- | ---: |
| Capture time | `2026-09-15T21:18:52.645793+00:00` |
| Source revision | `e1072b0f601df67f414b2eb16f6273c75c5b78dd` |
| Inventory | 46,922 |
| Initial inventory passes | 423 |
| Corrected replay candidates | 167 |
| Exclusions after replay | 46,755 |
| Declared/recomputed artifact hash | `488cdfb43c4f2e88cdfea7a82eb8425da57e00d8e06a3cd3d782c42e375d3a86` |
| File SHA-256 | `51cc04f3d9818297237b0a8690622a48ac2bd1f3fadbad82553e31afc95ccb0c` |

The declared artifact hash recomputes exactly after removing its self-hash field. The 167
candidates and 46,755 exclusions partition all 46,922 unique winner IDs with no overlap.
The canonical inventory implementation did not change between the baseline revision and
the audited revision.

The baseline's mutually exclusive inventory outcomes were 40,246 missing current edge
validation; 3,198 archived plus missing validation; 3,040 archived plus invalid mode plus
missing validation; 11 archived plus invalid mode; four invalid mode plus missing
validation; and 423 passes. The subsequent 253 missing-session and three no-trade replay
exclusions are downstream of inventory admission and do not explain 46,922 → 423.

## Separately timestamped census

The new census was captured at `2026-09-16T00:51:51.541191+00:00` from revision
`f630009c5d0c3032bf3fbe640be95d9171b73f2e`. It contains one machine-readable
classification for every row.

| Mutually exclusive inventory outcome | Rows |
| --- | ---: |
| Missing current edge validation only | 40,250 |
| Archived + missing current edge validation | 3,198 |
| Archived + missing/invalid mode + missing current edge validation | 3,040 |
| Passed inventory checks | 425 |
| Archived + missing/invalid mode | 11 |
| Missing/invalid mode + missing current edge validation | 4 |
| **Total** | **46,928** |

Overlapping flags were 46,492 missing current edge validation, 6,249 archived, and 3,055
missing/invalid mode. The six-row growth and two extra passes are live drift after the
immutable capture, not a correction to it.

Among the 40,675 non-archived eval/PA rows with a mode-matched source run:

| Persisted evidence class | Rows | Interpretation |
| --- | ---: | --- |
| Rejected, nonpositive OOS expectancy | 21,665 | Genuine negative/break-even measured OOS performance |
| Rejected, positive expectancy but CI includes zero | 14,542 | Positive point estimate with inadequate statistical certainty |
| Rejected, positive CI; baseline/retention reason unavailable | 659 | Reached the later gate branch; exact historical reason was not persisted |
| Deferred, fewer than 20 OOS trades | 3,377 | Insufficient evidence, not rejection |
| Validated | 425 | Passed current inventory admission |
| Deferred, reason unavailable from row | 4 | Metrics alone cannot recover the regime/hold reason |
| Deferred, never scored | 3 | Missing score provenance |

There are 46,711 unique mode/strategy/instrument/timeframe/parameter families. Only 433
rows belong to the 216 duplicated families (215 pairs and one triple), so raw record count
does overstate independent hypotheses slightly but duplication alone does not explain the
funnel.

The main finding persists across both modes and all timeframes. Eval has 14,859
nonpositive rejects, 9,306 positive-but-uncertain rejects, 158 later-branch rejects, 2,580
sub-20 deferrals, and 301 validations. PA has 6,806, 5,236, 501, 797, and 124 respectively.
The machine-readable census contains full strategy, instrument, timeframe, discovery-month,
scoring-month, and gate-version breakdowns rather than treating correlated parameter rows
as independent strategies.

## Effective validator and processing state

Both production checkouts were at `f630009c`. The effective units are user-level systemd
units on `ralph-discovery`, not system units:

- `ralph-edge-validate.timer` is enabled and active at Mon–Fri 23:45 UTC. Its service uses
  the wrapper defaults: 7,200-second inner timeout and one worker.
- `ralph-nightly-batch.timer` is enabled and active at 14:05 America/Denver. Its
  `edge-validate` job overrides the wrapper to eight workers and a 3,600-second inner
  timeout.
- The current CLI defaults are minimum 20 OOS trades, 95% confidence, 2,000 deterministic
  bootstrap iterations (seed 486), 50% expectancy retention, pessimistic slippage, and
  conservative TP fill. Appeals use 97.5% confidence and require both 90 days since
  discovery and twice the first-test OOS count.

The latest standalone run processed 3,725 rows and exited successfully at
`2026-09-16T00:26:29Z`: two validated, 342 rejected, 3,381 deferred, zero runtime errors,
and 200 not-yet-ripe appeals preserved without consumption. Its per-row reasons reconcile:

| Latest-run reason | Rows |
| --- | ---: |
| Fewer than 20 OOS trades | 2,636 |
| OOS metrics uncomputable | 651 |
| Inactive MBT has no simulator config | 88 |
| OOS regime anomaly hold | 4 |
| NULL discovery boundary | 2 |
| CI includes zero | 140 |
| Nonpositive discovery expectancy | 2 |
| Appeal not ripe; preserved | 200 |

The 88 MBT and two NULL-boundary rows are the 90 systemic error/uncomputable defers in the
summary. The 651 metric-uncomputable rows are currently classified by the producer as a
benign defer; their umbrella log text cannot distinguish empty OOS from every other
uncomputable mark. The append-only log has useful current diagnostics but short winner IDs
and no structured historical reason receipt, so it cannot reconstruct the original reason
for every stored verdict.

## Verdict age, versions, and provenance

There is no approved verdict-age SLA, so this audit reports age rather than inventing a
fresh/stale cutoff. Of the 425 admitted validations, two were scored within one day, 27
within 1–7 days, 118 within 8–30 days, and 278 within 31–90 days. Semantically, 46 passes
still carry inferred `edge_validate/pre-2.0?` provenance; 373 carry gate 2.1 under the
older concise fill tag, and six carry gate 2.1 under the newer explicit fill contract.

For rejections, 15,456 have no gate, fill, or score timestamp. The remaining rejection
population is principally 21,397 gate-2.1 rows plus 13 terminal gate-2.1 appeals. The three
unscored current deferrals have no gate provenance; 3,381 newly scored deferrals have the
current explicit fill contract.

Only 15/40,675 joined source runs populate the run-level dataset hash, manifest,
provenance, code revision, fill-model version, and rule version. Current columns exist,
but historical population is missing. Therefore original backtester/fill/data semantics
cannot be reconstructed for most rows. Missing lineage is reported as unknown and is not
evidence for either passing or rejecting a strategy.

## Prespecified raw-data reproduction

Before inspecting outcomes, the audit selected two IDs from each of eight strata by
`md5(winner_id)`: current validated, current rejected/nonpositive, current
rejected/positive-uncertain, current rejected/later-branch, current insufficient-evidence,
legacy validated, legacy unversioned rejected, and terminal appeal. The declaration was
sealed at `2026-09-16T00:44:51.718426Z` with hash
`a54436778500e2d2f00ef787392eb41a060851406e03b4dd19cbaeb7bf12e7be`.

The harness loaded raw bars, regenerated signals/trades, split on the stored discovery
boundary, recomputed the clustered/IID conservative CI, and applied the correct first-test
or appeal bar. It binds each parameter map and each of ten loaded bar frames by SHA-256.
It does not feed persisted OOS metrics back into the decision function.

| Stratum | Current replay |
| --- | --- |
| Insufficient evidence | 2/2 remained deferred |
| Rejected, later branch at persistence | 2/2 remained rejected; both now fail earlier at CI |
| Rejected, nonpositive at persistence | 2/2 remained rejected |
| Rejected, positive but uncertain | 1/2 remained rejected; 1 now deferred with six trades |
| Current validated | 0/2 remained validated; one deferred/uncomputable, one rejected |
| Legacy unversioned rejected | 2/2 reject under current semantics; historical comparison unavailable |
| Legacy validated | 2/2 reject under current semantics; historical comparison unavailable |
| Terminal appeal | 2/2 remain terminal rejects at the correct 97.5% appeal bar |

For comparable current/appeal rows, 9/12 statuses reproduce. The three discrepancies are
material evidence of evolving data/software semantics, not proof that the original decision
was wrong: one former rejection now has too few usable OOS trades, while both sampled
current passes no longer pass. The legacy rows are deliberately not counted as matches
because the original versioned inputs are unreconstructible. Prior #1496 work remains
relevant: its separately selected 40/40 rejection sample reproduced in August, while 11/14
fixed-window historical strategies materially repriced under newer backtester code.

## What should change

1. [#1934](https://github.com/jdrolls/ralph-trades-v3/issues/1934): exclude globally inactive instruments from the edge-validation drain, using the
   DB-backed `instruments.active` rule already used by session-grid scoring. This removes
   88 permanent MBT error-defers without converting them into passes.
2. [#1935](https://github.com/jdrolls/ralph-trades-v3/issues/1935): resolve the two NULL-boundary legacy winners by recovering a trustworthy discovery
   boundary or archiving them with an explicit reason. Never synthesize a date.
3. [#1936](https://github.com/jdrolls/ralph-trades-v3/issues/1936): persist a structured decisive reason/independent-condition receipt and establish a
   version-aware refresh policy for passes and rejections. The 46 pre-2.0 passes, 15,456
   unversioned rejections, and sampled pass drift make silent indefinite verdicts unsafe.
4. Do not relax the 20-trade, confidence, or retention thresholds from this evidence. A
   larger usable pool requires new evidence or a separately preregistered later-period
   comparison, not a target pass quota.

The edge gate is appropriate as conservative research admission. It is insufficient by
itself for recommendation endorsement or execution approval; those stages require their
own corrected economic replay, freshness, and live-risk controls. This audit found no basis
to merge those stages or treat a stored discovery winner as execution-approved.

## Receipts

Local immutable audit artifacts (outside git because the row census is 46 MB):

| Artifact | SHA-256 |
| --- | --- |
| `/home/jdrolls/ralph-artifacts/1933/winner-edge-census.json` | `dee61f0cdaf610167401e9a9e9a01fe1d35218277c75a910bef9d66dd75f1659` |
| `/home/jdrolls/ralph-artifacts/1933/sample-declaration.json` | `dfe1d72cef0eb101a94860353617ed1d26defe0b6b325127dccd6da94b09a76a` |
| `/home/jdrolls/ralph-artifacts/1933/sample-results.json` | `a7b77ab55f40890c2ae650c69c4d4099cf5d2f79562d32d58f8ff6d44c7b9ba6` |
| `/home/jdrolls/ralph-artifacts/1933/edge-validate-latest.log` | `034e0da4b0477e3a44ebc8896d924e0bbecf33c3b1442ed5cb619c15597cbdc8` |

Source receipts at audited revision: `scripts/edge_validate.py`
`36064a87bd4220c5ac6dbf8ab72ebcad8713cdb706f61ba2edd681a8dc73f4b7`,
`scripts/edge-validate-wrapper.sh`
`ed5d0be9ba516304a4394fd686a49dd44a6f10147e514f6a57e630b343ba9e6a`, and
`scripts/nightly-batch.sh`
`b67279bb9eeb40752a5ba8698a3de29e1db734c52887f2561b74a6a5f9c4da28`.

Reproduce the census with `scripts/audit_winner_edge_inventory.py`. Reproduce the sealed
sample in two phases with `scripts/audit_winner_edge_reproduction.py --declare-only` and a
second invocation using `--declaration`; the latter deliberately neutralizes appeal
semantics for first tests and retains the strict appeal bar only for terminal appeals.
