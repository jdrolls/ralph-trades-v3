# Fix #1100 — Campaign Operability Slice

## Context

Issue #1100 is the final operability layer for the archetype-certification campaign: one truthful read model, a dashboard that cannot turn missing data into an empty healthy state, a post-controller digest, machine-readable SLOs/reverse checks, completion forecasts, and staged activation visibility.

Live probes changed the premise:

- The `136` figure is only the historical planning baseline. The authoritative current catalog is **990 archetype keys / 1,485 exact targets** (`archetype-catalog/v3`).
- Current exact certifications are **0**; key lanes are `862 / 23 / 105 / 0 / 0`.
- The latest controller plan is observe-only and fresh as a plan, but all 45 seat actions are `blocked_data` because archetype-verifier and seat evidence are stale.
- The seven current ledger reverse-check counters are all zero; immutable install snapshots correctly retain the earlier nine-row divergence.
- There are 158 numbered configured accounts and 46 active bench seats, but no measured simultaneous-safe capacity ceiling. The UI must show that as an activation blocker, not equate configured capacity with safe capacity.
- Issue #1097 is being implemented concurrently and owns remediation judgment, patch/merge policy, sim-canary deployment, rollback, and two-green closure. This slice must not edit its allocator/migration/PostMarketCheck surfaces.

The goal for this PR is therefore the maximum independently shippable subset: truthful campaign API/dashboard, actionable post-controller digest, and fail-closed SLO/reverse-check/activation-readiness reporting. The PR will **advance** #1100 without closing it; the final remediation activation/drill criteria remain blocked on #1097.

## Ideal State Criteria

1. The campaign API denominator/numerator reconcile to the authoritative catalog tables and expose the historical 136 baseline only as context.
2. Every exact target is accessible through paginated API/dashboard rows with identity, fingerprint, lifecycle/lane, pooled matches/regimes/anchors, remaining evidence gap, measured velocity, projected date, and explicit blocker.
3. Superseded/reopened fingerprints are visible; stale certificates never count as current.
4. Missing/stale catalog, verifier, controller, capacity, or reverse-check evidence yields `degraded`/`blocked`, never empty healthy data.
5. The API exposes versioned machine-readable thresholds, check evidence, alert reasons, and campaign stop conditions for freshness, exact-once runs, ledger agreement, mutation caps, certification validity, capacity, and #1097-owned remediation/canary evidence.
6. The dashboard immediately answers certified/target progress, lanes, next likely certifications, seat/controller dispositions, breadth/low-frequency share, capacity, SLO state, and blocker time/status.
7. The existing single daily digest runs after the controller, consumes the campaign API as the source of truth, includes campaign events/warnings only when actionable, and remains retry-safe/deduplicated.
8. Observe-only activation readiness is separately visible; no allocator apply mode, seat mutation, remediation auto-merge, canary, or deploy control is enabled by this PR.
9. Existing forward-test/API/dashboard/digest behavior remains intact outside the new campaign surface.
10. Intended committed files exactly equal the planned manifest; no #1097-owned file is touched.

## Implementation

### 1. Add one authoritative campaign read model

Create `api/src/lib/evidence-velocity-campaign.ts` for typed response assembly and pure SLO/reverse-check evaluation. It will:

- define a versioned response contract and threshold set;
- derive `healthy | degraded | blocked` from explicit evidence, never defaults;
- calculate remaining pooled-match/regime/anchor gaps and forecasts only when velocity inputs are valid;
- enforce current fingerprint provenance when counting certificates;
- represent unavailable #1097/capacity evidence as blocking, not zero/success;
- derive activation readiness without performing transitions.

Create `api/src/routes/evidence-velocity-campaign.ts` and mount it in `api/src/index.ts` as authenticated `GET /api/forward-test/campaign` with pagination. Reuse the existing bearer middleware and authoritative tables already used by:

- `api/src/routes/forward-test.ts` for catalog identity/current certification;
- `scripts/evidence_velocity_allocator.ts` for target evidence, velocity, plan/action data, and current lanes;
- `scripts/audit_sim_account_capacity.ts` for configured-account semantics.

The endpoint will query current catalog/targets, exact fingerprint verdicts/events, latest immutable plan/actions/allocations/freshness/blockers, current ledger inverse counts, capacity/occupancy, breadth/category/instrument distribution, and recent controller cycles. It stores no duplicate certification counts.

Add `api/src/routes/__tests__/evidence-velocity-campaign.test.ts` covering auth, exact catalog reconciliation, pagination, supersession, stale producers, zero-current-catalog fail-loud behavior, reverse-check failures, absent safe ceiling, forecasts, and #1097 dependency blockers.

### 2. Add the campaign dashboard

Create `dashboard/src/app/forward-test/campaign/page.tsx` and add `Forward Test` navigation in `dashboard/src/components/Navigation.tsx`.

The server-rendered page will authenticate to the internal API using `RALPH_API_INTERNAL_SECRET`, throw/render an explicit degraded error on non-OK responses, and provide:

- certified/current target progress and historical baseline delta;
- lane distribution and lifecycle/blocker summaries;
- controller freshness, plan hash/mode, disposition counts, planned/applied changes;
- configured/active/cold-spare capacity and the missing measured-safe-ceiling blocker;
- strategy/category/instrument breadth and low-frequency share vs. 25%;
- next five forecastable certifications;
- SLO/stop-condition and activation-readiness panels;
- paginated exact-target rows so all 1,485 targets remain inspectable;
- superseded/reopened fingerprint history.

No empty-array fallback will be labeled healthy.

### 3. Extend the one existing digest after the controller

Jonathan explicitly approved a targeted Python change for this existing Python-only path.

Update `scripts/daily_digest.py` to call the local authenticated campaign endpoint after collecting its existing read-only evidence, render concise campaign certifications/reopens, certified/target progress, next five forecasts, seat changes, and blocker/SLO warnings, and fail loud if campaign evidence is unreadable. Use the API response rather than duplicating campaign SQL.

Add a durable local delivery fingerprint/date ledger written atomically only after a successful Telegram send so retries cannot duplicate the same digest. Fixture and `--dry-run` modes remain network/state-write free.

Update `scripts/systemd/ralph-daily-digest.timer` from the current 14:30 MT slot to a weekday post-controller slot after the 00:00 UTC controller cycle, preserving DST-aware `America/Denver` scheduling and `Persistent=true`.

Extend `scripts/__tests__/test_daily_digest.py` for actionable campaign rendering, degraded/no-run warnings, deduplication, failed-send non-acknowledgement, and the new post-controller timer contract.

### 4. Document scope and handoff

Add `docs/forward-testing/EVIDENCE_VELOCITY_CAMPAIGN_OPERABILITY.md` documenting:

- response/SLO schema and source-of-truth lineage;
- baseline 136 vs. current dynamic denominator;
- digest timing/dedup behavior;
- reverse-check meanings and stop conditions;
- current observe-only activation posture;
- explicit #1097 handoff for remediation controls, canary/rollback telemetry, issue-label/two-green proof, and the staged production drill.

Post the same dependency boundary on #1100 and use `Advances #1100` in the PR rather than `Closes #1100`.

## Files

Intended manifest:

- `api/src/index.ts`
- `api/src/lib/evidence-velocity-campaign.ts` (new)
- `api/src/routes/evidence-velocity-campaign.ts` (new)
- `api/src/routes/__tests__/evidence-velocity-campaign.test.ts` (new)
- `dashboard/src/app/forward-test/campaign/page.tsx` (new)
- `dashboard/src/components/Navigation.tsx`
- `scripts/daily_digest.py`
- `scripts/__tests__/test_daily_digest.py`
- `scripts/systemd/ralph-daily-digest.timer`
- `docs/forward-testing/EVIDENCE_VELOCITY_CAMPAIGN_OPERABILITY.md` (new)

Explicitly excluded to avoid #1097 overlap:

- `scripts/evidence_velocity_allocator.ts`
- allocator migrations/tests and `record_evidence_velocity_repair_cycle`
- `scripts/forward-test-bench-refresh-wrapper.sh`
- PostMarketCheck/audit remediation, deploy/canary, and autonomous merge files

## Build Routing

- Create `fix/1100-campaign-operability` in an external worktree from freshly fetched `origin/main`, after rechecking #1097 branches/PR files.
- Produce code through direct Codex/OpenAI tooling only: GPT-5.6-Sol/xhigh for this E5 multi-file diff. Do not use the Agent tool or any Claude-family subagent.
- Run sequential producer slices (API/read model first; dashboard/digest second) so only one GPT xhigh session is active at a time.
- Use GLM 5.2 through OpenRouter for the independent cross-vendor audit. No Claude subagents.

## Verification

### Targeted tests

- `cd api && bun test src/routes/__tests__/forward-test-archetype-catalog.test.ts src/routes/__tests__/evidence-velocity-campaign.test.ts`
- `python3 -B scripts/__tests__/test_daily_digest.py`
- `cd dashboard && bun run build`

### Real artifact probes

- Run the campaign route against fixture/mocked DB states proving healthy, stale/no-run, duplicate-plan, ledger-divergence, superseded-fingerprint, unavailable-capacity, and #1097-unavailable outcomes.
- Deploy only after merge through the normal git plane; then query authenticated `/api/forward-test/campaign` on `ralph-live` and require exact reconciliation to the deployed catalog endpoint: 990 keys, 1,485 targets, 0 current certified unless live state legitimately changes.
- Verify the live reverse-check counters and controller plan/freshness fields match direct read-only SQL.
- Build/deploy the dashboard and verify `/forward-test/campaign` in real Chrome with the Interceptor skill, including console/network errors and pagination.
- Run the digest in `--fixture --dry-run` mode; verify the live timer schedule and a live dry-run without Telegram delivery.

### Review gates

- Run the dedicated security review first because the route handles authenticated operational data and the digest consumes a local secret.
- Run the high code review next.
- Run an independent GLM 5.2 JSON-contract audit focused on fail-open states, SQL/schema population, fingerprint provenance, time-zone/exact-once semantics, digest deduplication, and unintended #1097 overlap.
- Re-fetch `origin/main`, rebase if the #1097 session advanced overlapping infrastructure, rerun affected tests, and enforce staged-file equality against the manifest before commit.

## Delivery

Open and merge a reviewed PR that says `Advances #1100`; leave #1100 open with an evidence comment listing the delivered criteria and the remaining factual blockers owned by #1097 plus the missing measured simultaneous-safe capacity ceiling. Deploy API/dashboard/digest timer through git-only deployment and verify the running commit and live surfaces. Do not claim the staged observe → bounded-write → canary → rollback drill until #1097 provides the isolated remediation/canary machinery.