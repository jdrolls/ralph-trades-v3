# Evidence-Velocity Campaign Operability (#1100)

The campaign dashboard and daily digest consume `GET /api/forward-test/campaign` as the sole campaign projection. The API is bearer-authenticated with `RALPH_API_INTERNAL_SECRET`, returns `evidence-velocity-campaign/v1`, and is assembled from the current archetype catalog snapshot, certificate-event fingerprint history, controller plans/actions/freshness, reverse-audit counters, and observed seat capacity. Consumers fail visibly on a non-OK or malformed projection; they do not invent a healthy empty state.

## Progress denominator and lineage

`catalog.baseline` is the historical catalog denominator of 136. It remains visible for comparison only. Certification progress is always `certified_unique_keys / catalog.current`: the current snapshot's dynamic denominator. The exact-target table is paginated through the API `limit` and `offset` fields so that every current target remains inspectable with its pooled evidence, remaining gaps, velocity, forecast, fingerprint, lane/state, and blockers.

## Operational posture

The controller is observe-only. This surface neither activates strategies nor changes seats. It presents plan generation/input freshness, action dispositions, planned-versus-applied changes, configured/active/cold-spare capacity, breadth, low-frequency share against the 25% target, forecasts, and SLO evidence.

Reverse checks are stop conditions, not soft health decoration: stale producer evidence, duplicate controller cycles, reverse-ledger divergence, mutation-cap violations, planned/applied disagreement, invalid certification fingerprints, missing simultaneous safe-capacity ceiling, non-observe controller mode, unavailable identity, and unavailable #1097 remediation/canary evidence block activation. The #1097 remediation evaluation is fail-closed: a non-empty canary actuator mode, a reverse-check receipt whose `run_at` is within 26 hours and not future-dated beyond a five-minute clock-skew allowance, at least one `canary_expected_commit_and_canary_first_verified` receipt check with every matching entry `ok` and `blocking` and carrying a verified evidence verdict (`result` of `pass`, or `not_applicable` for the producer's exact `no_promoted_canary_rollout` reason), and no feature whose latest rollout event is `slo_fail` or `rollback` are all required. Unresolved rollouts are derived per feature (`DISTINCT ON (feature_name)`), so a newer event on one feature can never mask an unresolved rollback on another. Its ordered `reasons` vocabulary is `actuator_not_wired`, `reverse_check_receipt_missing`, `reverse_check_receipt_stale`, `canary_deploy_verification_missing`, `canary_deploy_verification_failed`, `canary_rollout_in_failed_state`, and `canary_rollout_event_indeterminate`; zero rollout events are acceptable only when the other evidence is present. Evaluating this gate is not activating it: no final activation or staged production drill is claimed here.

## Digest timing and delivery deduplication

`ralph-daily-digest.timer` runs at 18:10 America/Denver, Monday through Friday, after the 00:00 UTC controller cycle, with `Persistent=true` for missed-timer catch-up. A catch-up that starts on Saturday or Sunday resolves its digest date to the most recent weekday instead of publishing a weekend campaign day. In production the digest collects its existing evidence, then fetches the authenticated local campaign endpoint with `history_date=<digest Mountain date>`; that optional validated parameter returns all current-key certificate events for that Mountain day (the dashboard default remains the latest 200). It renders only fingerprint recertification/reopen events whose valid `created_at` falls on the digest's Mountain date, plus dynamic certified/target progress, next-five forecasts, planned/applied seat changes, and campaign blocker/SLO warnings.

After a successful Telegram response only, the digest atomically records a SHA-256 fingerprint keyed by Mountain date in `engine/state/daily_digest_delivery.json` (or `RALPH_DAILY_DIGEST_STATE_PATH`). A retry with the identical date/fingerprint skips sending. Failed sends never acknowledge delivery. Fixtures and `--dry-run` are offline and never write this ledger.

## Weekend observe history (#1099)

The once-per-trading-day check retains Mountain cycle dates, matching the evening
chain. Saturday/Sunday observe plans are advisory only when `applied_at` is NULL
and the database reports zero writes across both action ledgers, including rolled
back actions. Their IDs remain visible in the check's
`weekend_observe_plan_ids`; historical rows are never deleted. Missing write
evidence, write-capable modes, applied weekend plans, and inconsistent dates fail
closed. Weekday duplicate cycles still block, and weekend history alone cannot
prove a trading cycle ran. Holiday handling is unchanged. This does not alter
the separate completed-RTH three-session shadow gate or any capacity threshold.

## Capacity demand and cold spares (#1100)

The safe execution ceiling constrains `occupied_active_bench_seats`: distinct active
bench accounts with an enabled bench strategy. This is the enabled-seat population
used by the capacity sampler. `active_bench_accounts` remains the available bench
inventory, including cold spares; the dashboard labels that inventory separately.
Adding idle inventory neither demonstrates execution capacity nor consumes an
execution slot. Missing/malformed enabled-seat demand fails closed. A missing,
unproven, or stale measurement still blocks, and enabled demand above a fresh proven
ceiling still blocks. The fill coverage threshold and concurrency bucket are unchanged.

Deployment requires the independent reverse-check reader to read only
`live_strategies(sim_account_id, role, is_enabled)` in addition to its existing source
permissions. It receives no write permission. Grant those columns before running
the new producer, then verify its receipt reports the same enabled demand as the API.
