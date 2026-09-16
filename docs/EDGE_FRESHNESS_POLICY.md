# Edge verdict freshness policy (#1936)

`engine/src/core/edge_freshness_policy.py` is the pure reference policy for
consumers of `winners.edge_status`. It classifies a row for one stage and has
no database or promotion side effects. Policy version: `edge-freshness/1`.

This release defines and tests the policy; existing inventory, recommendation,
and live execution consumers do not enforce these TTLs. Enabling consumer
adoption requires its own reviewed rollout and cohort impact measurement.
`CURRENT_EDGE_PREREQUISITE` is never recommendation or execution authorization.
The clock measures verdict age, not raw market-data freshness: rescoring old
bars cannot satisfy the independent data/economic-evidence requirements.

## Separate consumer stages

Research admission may use a current edge pass for up to 30 days. A pass older
than that, or a pass whose gate, fill, scoring fingerprint, or
effective configuration identity is missing,
inferred, or different from the registered policy, requires a new score before
admission. A rejection remains a rejection while its receipt is current; an
old or unknown rejection is a candidate for an explicitly scheduled rescore.
The policy never turns a rejection into a pass.

Recommendation endorsement has a seven day edge receipt window and the same
version requirements. This is a stricter consumer SLA than research admission;
it does not change the edge gate's statistical thresholds or the publication
contract's independent recent and forward evidence requirements.

Execution approval has a one day edge receipt window. The result is only a
current edge prerequisite: independent execution verification, risk gates,
recommendation evidence, and the database promotion invariant remain required.
This reference module does not inspect or approve a seat and does not write
`live_strategies`.

The age windows are provisional administrative consumer freshness SLAs, not
scientifically established economic validity and not tuning knobs for pass rate.
Changing one requires a versioned validation receipt and the pre-registered
review below.

## Version and legacy rules

The registered identity has three parts: the edge gate version, fill model
version, and `scoring_fingerprint`; the required effective configuration
fingerprint makes CLI/configuration changes invalidating as well. A trailing `?` is explicitly inferred
and is treated as unknown. Historical rows without these values remain
unknown provenance; a missing value is never reconstructed from a date or status.
The existing `edge_scored_at` timestamp is authoritative for both passes and
rejections. `edge_validated_at` is only a compatibility fallback for old pass
rows and cannot make a legacy row current when provenance is unknown. The
stricter appeal gate version is accepted only as the registered
`appeal_gate_version` identity; no arbitrary suffix is stripped.

`from_receipt` accepts only a complete governing verdict receipt and maps its
`verdict_status`, `attempted_at`, `gate_version`, `fill_model`,
`scoring_fingerprint`, and `gate_config` fields; it derives the effective
configuration fingerprint from canonical JSON. PostgreSQL datetime timestamps
and serialized ISO timestamps are both accepted. A
non-consuming deferred appeal receipt is rejected; it cannot refresh or
replace the winner's governing verdict.

`edge_rejected_final` is terminal and is retained regardless of age or version.
Its appeal is already spent; only a separately reviewed and authorized
policy migration could change it. `edge_rejected` can be queued for a rescore when stale,
but queueing is an operational action outside this pure policy and does not
reset or bypass the existing one-shot appeal schedule or stricter bar.

## Pre-registered criteria before a bulk rescore

Before any bulk rescore, publish a dated receipt containing the selected
revision, expected gate/fill/semantic versions, source snapshot identity, row
selection query, and this policy version. The validation set must be selected
before outcomes are inspected and include, by mode, status, and provenance
state: current passes, stale passes, current rejects, stale rejects, inferred
legacy rows, and deferrals. Preserve terminal rejects as a control group.

The rescore is acceptable only if: (1) every selected row has an auditable
input and output receipt; (2) no unknown input is converted into a pass; (3)
pass/reject/defer status, first decisive reason, and independently failed
conditions reconcile without double counting; (4) repeated scoring at the same
versions is deterministic; and (5) disagreements are reported by mode,
strategy, instrument, age cohort, and prior status. No threshold relaxation,
pass quota, recommendation promotion, or live assignment change is a valid
rescore success criterion.
