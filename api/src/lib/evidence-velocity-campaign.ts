/** Pure read-only projection for the #1100 evidence-velocity campaign API. */
import { isProvenNonSessionDate, nyWallClock, resolveCompletedRthSession, rthSessionDateSet } from './rth-session';

export type CampaignHealth = 'healthy' | 'degraded' | 'blocked';
export interface CampaignInput {
  snapshot?: Record<string, any>;
  targets?: Array<Record<string, any>>;
  fingerprint_history?: Array<Record<string, any>>;
  plans?: Array<Record<string, any>>;
  /** #1100: NY dates with RTH live_bars — the completed-session existence witness. */
  rth_session_dates?: ReadonlyArray<unknown>;
  /** #1100: every persisted plan that can share a completed RTH session with `plans`
   *  (time-bounded, not row-limited); used for the exact-session duplicate lookup. */
  session_peer_plans?: Array<Record<string, any>>;
  action_counts?: Array<Record<string, any>>;
  daily_mutations?: Array<Record<string, any>>;
  producer_freshness?: Array<Record<string, any>>;
  persisted_blockers?: Array<Record<string, any>>;
  audit?: Record<string, any>;
  capacity?: Record<string, any>;
  reverse_check?: Record<string, any>;
  canary_config?: Record<string, any>;
  canary_latest_events?: Array<Record<string, any>>;
  /** #1240: the ten #1100 activation stages and their append-only transition receipts. */
  activation_modes?: Array<Record<string, any>>;
  activation_transitions?: Array<Record<string, any>>;
  activation_drill?: Record<string, any>;
  now?: Date;
}

/** #1240 activation stages, in the order each must be armed. Mirrors
 *  scripts/campaign_activation_controls.ts::CAMPAIGN_ACTIVATION_MODES — a change
 *  to one is a change to both. */
export const CAMPAIGN_ACTIVATION_STAGES = [
  'catalog_report_only', 'controller_observe_only', 'controller_bounded_write', 'controller_full_campaign',
  'remediation_judge_observe_only', 'auto_file', 'auto_patch_draft_pr', 'auto_merge_classifier_infra',
  'auto_merge_sim_canary_executor', 'full_automatic_rollout',
] as const;

/** Projects the persisted registry without ever inventing an armed default: an
 *  absent, partial, or unknown-keyed registry is `complete:false`, not "all off". */
function activationProjection(input: CampaignInput) {
  const rows = input.activation_modes ?? null;
  const byMode = new Map((rows ?? []).map((row) => [String(row.mode), row]));
  const modes = CAMPAIGN_ACTIVATION_STAGES.map((mode, index) => {
    const row = byMode.get(mode);
    return { mode, stage: index + 1, present: !!row, enabled: row ? row.enabled === true : null,
      updated_at: row?.updated_at ?? null, updated_by: row?.updated_by ?? null,
      rollback_procedure: row?.rollback_procedure ?? null };
  });
  const unknown = [...byMode.keys()].filter((mode) => !CAMPAIGN_ACTIVATION_STAGES.includes(mode as any)).sort();
  const complete = rows !== null && modes.every((mode) => mode.present) && unknown.length === 0;
  // The armed stage is the highest CONTIGUOUS enabled prefix, so an out-of-order
  // row can never advertise a higher stage than the chain actually supports.
  let armed_stage = 0;
  if (complete) for (const mode of modes) { if (mode.enabled === true && mode.stage === armed_stage + 1) armed_stage = mode.stage; else break; }
  const out_of_order = complete ? modes.filter((mode) => mode.enabled === true && mode.stage > armed_stage).map((mode) => mode.mode) : [];
  return { complete, unknown_modes: unknown, modes, armed_stage,
    armed_mode: armed_stage ? CAMPAIGN_ACTIVATION_STAGES[armed_stage - 1] : null, out_of_order,
    recent_transitions: input.activation_transitions ?? [] };
}

const THRESHOLDS = { matched_trades: 20, regimes: 2, distinct_seats: 3, verified_seats: 3 } as const;
const MAX_FRESHNESS_HOURS = 26;
const MAX_CLOCK_SKEW_MS = 5 * 60_000;
export const DRILL_MAX_AGE_DAYS = 90;
export const REQUIRED_DRILL_STEP_IDS = [
  'observe_only_baseline', 'bounded_write_armed', 'bounded_write_authority_granted',
  'canary_blast_radius_verified', 'rolled_back_to_baseline', 'bounded_write_authority_revoked',
] as const;
const UNRESOLVED_CANARY_ACTIONS = ['slo_fail', 'rollback'];
// Mirrors the canary_rollout_events_action_check closed set.
const KNOWN_CANARY_ACTIONS = ['slo_pass', 'slo_fail', 'promote_stable', 'rollback', 'closure_blocked', 'closure_ready'];
const MAX_CONTROLLER_MUTATIONS_PER_DAY = 10;
const LOW_FREQUENCY_SHARE_LIMIT = 0.25;
const LOW_FREQUENCY_SHARE_TOLERANCE = 0.05;
// Keep in sync with scripts/archetype_catalog.py::_state(): #1148 makes firm
// availability a soft research attribute, not a lifecycle terminator.
export const CATALOG_SOFT_BLOCKERS: ReadonlySet<string> = new Set(['no_supply', 'no_edge_validated', 'firm_unavailable']);
/** #1100 AC-9: the ONLY blocker literals that excuse a candidate-backed key from
 *  certification — a constraint the campaign cannot resolve by doing more work.
 *  Closed allowlist: an unrecognised literal NEVER excuses a key (fail-closed). */
export const EXTERNAL_COMPLETION_BLOCKERS: ReadonlySet<string> = new Set(['firm_unavailable']);
/** A target's projected blockers union TWO independently-authored vocabularies —
 *  the catalog producer's (scripts/archetype_catalog.py) and the allocator plan's
 *  (evidence_velocity_target_blockers) — plus the derived `identity_unavailable`.
 *  Both are enumerated here from the live catalog and the latest persisted plan; a
 *  literal outside this set means one of those producers drifted past the gate, so
 *  the gate no longer knows whether it names an external constraint or open work. */
export const KNOWN_CATALOG_BLOCKERS: ReadonlySet<string> = new Set([
  ...EXTERNAL_COMPLETION_BLOCKERS,
  // archetype_catalog.py lifecycle blockers
  'no_supply', 'no_edge_validated', 'roll', 'enrollment_guard',
  // evidence_velocity_target_blockers (allocator plan) blockers
  'candidate_supply', 'capacity', 'research_cap', 'lane_over_capacity', 'firm_legality', 'instrument_legality',
  'session_legality', 'roll_legality', 'stop_legality', 'enrollment_legality', 'edge_legality',
  'zero_valid_candidate', 'inherited_same_fingerprint', 'certified_exact', 'blocked_data', 'lane_ledger_divergence',
  // derived by targetProjection from archetype_catalog_targets.identity_unavailable
  'identity_unavailable',
]);
const number = (value: unknown, fallback = 0) => Number.isFinite(Number(value)) ? Number(value) : fallback;
const asDate = (value: unknown) => {
  const parsed = value ? new Date(String(value)) : null;
  return parsed && !Number.isNaN(parsed.getTime()) ? parsed : null;
};
const array = (value: unknown): string[] => Array.isArray(value) ? value.map(String) : [];
const nullableString = (value: unknown) => value === null || value === undefined ? null : String(value);
const SUPERSESSION_EVENT_TYPES = ['superseded'] as const;
function fingerprintHistoryProjection(rows: Array<Record<string, any>>) {
  return rows.map((row) => {
    const schema_version_current = row.schema_version_current === true;
    const fingerprint_in_current_catalog = row.fingerprint_in_current_catalog === true;
    return {
      key: nullableString(row.key ?? row.archetype_key), event_type: nullableString(row.event_type),
      resulting_lifecycle: nullableString(row.resulting_lifecycle), execution_fingerprint: nullableString(row.execution_fingerprint),
      supersedes_fingerprint: nullableString(row.supersedes_fingerprint), key_schema_version: nullableString(row.key_schema_version),
      fingerprint_schema_version: nullableString(row.fingerprint_schema_version), created_at: nullableString(row.created_at),
      schema_version_current, fingerprint_in_current_catalog,
      // A migrated event is historical, keeping it visible without presenting it as current state.
      historical_schema: !schema_version_current,
      is_supersession: SUPERSESSION_EVENT_TYPES.includes(nullableString(row.event_type) as typeof SUPERSESSION_EVENT_TYPES[number])
        || nullableString(row.resulting_lifecycle) === 'superseded',
    };
  });
}
const nullableNumber = (value: unknown) => value === null || value === undefined || !Number.isFinite(Number(value)) ? null : Number(value);

export function activationDrillProjection(input: CampaignInput, now: Date, armedStage: number) {
  const receipt = input.activation_drill;
  if (!receipt) return { present: false, outcome: null, finished_at: null, age_days: null, fresh: false, proven_stage: 0, ok: false, reason: 'drill_never_run' };
  const outcome = nullableString(receipt.outcome);
  const finished_at = nullableString(receipt.finished_at);
  if (outcome === 'failed_unreverted') return { present: true, outcome, finished_at, age_days: null, fresh: false, proven_stage: 0, ok: false, reason: 'drill_unreverted' };
  if (outcome !== 'passed') return { present: true, outcome, finished_at, age_days: null, fresh: false, proven_stage: 0, ok: false, reason: 'drill_last_run_failed' };
  const finished = asDate(finished_at);
  const drilledMode = nullableString(receipt.drilled_mode);
  const expectedStage = drilledMode === null ? 0 : CAMPAIGN_ACTIVATION_STAGES.indexOf(drilledMode as any) + 1;
  const proven_stage = Number.isInteger(Number(receipt.drilled_stage)) && Number(receipt.drilled_stage) >= 1 && Number(receipt.drilled_stage) <= 10
    ? Number(receipt.drilled_stage) : 0;
  if (!finished || proven_stage === 0) return { present: true, outcome, finished_at, age_days: null, fresh: false, proven_stage, ok: false, reason: 'drill_receipt_unparseable' };
  const age_days = (now.getTime() - finished.getTime()) / 86_400_000;
  if (finished.getTime() - now.getTime() > MAX_CLOCK_SKEW_MS) {
    return { present: true, outcome, finished_at, age_days, fresh: false, proven_stage, ok: false, reason: 'drill_finished_at_in_future' };
  }
  if (age_days > DRILL_MAX_AGE_DAYS) return { present: true, outcome, finished_at, age_days, fresh: false, proven_stage, ok: false, reason: 'drill_receipt_stale' };
  if (expectedStage === 0 || proven_stage !== expectedStage) {
    return { present: true, outcome, finished_at, age_days, fresh: true, proven_stage, ok: false,
      reason: 'drill_mode_stage_mismatch', drilled_mode: drilledMode, expected_stage: expectedStage };
  }
  if (proven_stage < armedStage) return { present: true, outcome, finished_at, age_days, fresh: true, proven_stage, ok: false, reason: 'drill_proof_below_armed_stage' };
  const steps = receipt.steps;
  // A boolean authored by the producer is not proof. Every required step must be
  // unique, successful, and carry a non-empty evidence object.
  const unproven_steps: string[] = !Array.isArray(steps) ? [...REQUIRED_DRILL_STEP_IDS] : REQUIRED_DRILL_STEP_IDS.filter((id) => {
    const matching = steps.filter((entry: unknown) => record(entry)?.id === id);
    const evidence = record(record(matching[0])?.evidence);
    return matching.length !== 1 || record(matching[0])?.ok !== true || !evidence || Object.keys(evidence).length === 0;
  }).sort();
  if (Array.isArray(steps) && steps.length !== REQUIRED_DRILL_STEP_IDS.length && unproven_steps.length === 0) {
    unproven_steps.push('unexpected_step_count');
  }
  if (unproven_steps.length) return { present: true, outcome, finished_at, age_days, fresh: true, proven_stage, ok: false, reason: 'drill_proof_missing_capability_steps', unproven_steps };

  const enable_transition_id = receipt.enable_transition_id;
  const rollback_transition_id = receipt.rollback_transition_id;
  const enableId = positiveSafeInteger(enable_transition_id);
  const rollbackId = positiveSafeInteger(rollback_transition_id);
  const startedAt = asDate(receipt.started_at);
  const enableAt = asDate(receipt.enable_transitioned_at);
  const rollbackAt = asDate(receipt.rollback_transitioned_at);
  const transitionLinked = enableId !== null && rollbackId !== null && enableId !== rollbackId
    && startedAt !== null && enableAt !== null && rollbackAt !== null
    && enableAt.getTime() >= startedAt.getTime() && rollbackAt.getTime() >= enableAt.getTime()
    && rollbackAt.getTime() <= finished.getTime()
    && nullableString(receipt.enable_transition_mode) === drilledMode
    && receipt.enable_previous_enabled === false && receipt.enable_new_enabled === true
    && nullableString(receipt.enable_transition_actor) === nullableString(receipt.actor)
    && nullableString(receipt.rollback_transition_mode) === drilledMode
    && receipt.rollback_previous_enabled === true && receipt.rollback_new_enabled === false
    && nullableString(receipt.rollback_transition_actor) === nullableString(receipt.actor)
    && positiveSafeInteger(receipt.rollback_rolled_back_from) === enableId;
  if (!transitionLinked) {
    return { present: true, outcome, finished_at, age_days, fresh: true, proven_stage, ok: false,
      reason: 'drill_receipt_missing_transition_link', enable_transition_id, rollback_transition_id };
  }

  const canary = record(receipt.canary_evidence);
  const canaryRunAt = asDate(canary?.run_at);
  // This is historical proof of the drill, not today's producer liveness.
  // The receipt's 90-day window controls expiry; the embedded canary must have
  // run while authority was enabled, matching the database acceptance contract.
  const canaryWithinDrill = canaryRunAt !== null
    && canaryRunAt.getTime() >= enableAt!.getTime()
    && canaryRunAt.getTime() <= rollbackAt!.getTime();
  const canaryChecks = Array.isArray(canary?.checks)
    ? canary.checks.map(record).filter((entry) => entry?.id === 'canary_expected_commit_and_canary_first_verified') : [];
  const canaryCheck = canaryChecks[0] ?? null;
  const canaryProof = record(canaryCheck?.evidence);
  const canarySubchecks = Array.isArray(canaryProof?.checks) ? canaryProof.checks.map(record) : [];
  const canaryReasons = Array.isArray(canaryProof?.reasons) ? canaryProof.reasons : null;
  const canaryProven = canary?.status === 'healthy' && canaryWithinDrill
    && canaryChecks.length === 1 && canaryCheck?.ok === true && canaryCheck?.blocking === true
    && canaryProof?.result === 'pass' && !!nullableString(canaryProof?.feature_name)?.trim()
    && /^[0-9a-f]{7,64}$/.test(nullableString(canaryProof?.expected_commit) ?? '')
    && !!nullableString(canaryProof?.affected_path)?.trim() && canarySubchecks.length > 0
    && canarySubchecks.every((entry) => entry?.ok === true) && canaryReasons?.length === 0;
  if (!canaryProven) {
    return { present: true, outcome, finished_at, age_days, fresh: true, proven_stage, ok: false,
      reason: 'drill_canary_execution_unproven', canary_evidence_id: canary?.id ?? null };
  }
  return { present: true, outcome, finished_at, age_days, fresh: true, proven_stage, ok: true, reason: 'ok' };
}

function positiveSafeInteger(value: unknown): number | null {
  const parsed = typeof value === 'number' ? value : typeof value === 'string' && /^\d+$/.test(value) ? Number(value) : NaN;
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

const record = (value: unknown): Record<string, any> | null =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, any> : null;

function lifecycle(target: Record<string, any>) {
  const blockers = array(target.blockers);
  const hardBlocked = target.lifecycle_status === 'blocked'
    || blockers.some((blocker) => !CATALOG_SOFT_BLOCKERS.has(blocker));
  if (hardBlocked) return 'blocked';
  if (target.latest_event_lifecycle === 'superseded') return 'superseded';
  if (target.current_status === 'archetype_verified' && target.latest_event_lifecycle === 'certified'
    && target.certificate_evidence_current === true) return 'certified';
  if (target.latest_event_type === 'reopened' || target.latest_event_lifecycle === 'certifying'
    || target.current_status === 'archetype_unverified' || target.lifecycle_status === 'certified') return 'certifying';
  return target.lifecycle_status;
}

function ageIsFresh(value: unknown, now: Date) {
  const timestamp = asDate(value);
  if (!timestamp) return false;
  const age = now.getTime() - timestamp.getTime();
  // A future-dated timestamp is corrupt evidence, not fresh evidence — an unbounded future
  // bound would let a 2099 row pass forever. Allow only DB/API clock skew.
  return age >= -MAX_CLOCK_SKEW_MS && age <= MAX_FRESHNESS_HOURS * 3_600_000;
}

function targetProjection(target: Record<string, any>, persisted: string[], now: Date, supersessionEvents: ReturnType<typeof fingerprintHistoryProjection>) {
  const allBlockers = [...new Set([
    ...array(target.blockers), ...persisted, ...(target.identity_unavailable === true ? ['identity_unavailable'] : []),
  ])].sort();
  const pooled = {
    matched_trades: number(target.pooled_matched), regimes: number(target.pooled_regimes),
    distinct_seats: number(target.distinct_seats), verified_seats: number(target.verified_seats),
  };
  const remaining_gaps = {
    matched_trades: Math.max(0, THRESHOLDS.matched_trades - pooled.matched_trades),
    regimes: Math.max(0, THRESHOLDS.regimes - pooled.regimes),
    distinct_seats: Math.max(0, THRESHOLDS.distinct_seats - pooled.distinct_seats),
    verified_seats: Math.max(0, THRESHOLDS.verified_seats - pooled.verified_seats),
  };
  const velocityPerDay = Math.max(0, number(target.velocity_per_day));
  const unitsRemaining = Object.values(remaining_gaps).reduce((sum, value) => sum + value, 0);
  const projected_days = unitsRemaining === 0 ? 0 : velocityPerDay ? Math.ceil(unitsRemaining / velocityPerDay) : null;
  // Allocation skip reasons are not certification defects and never grant a certificate.
  // Only ignore these markers from the allocator; retain every catalog/provenance gate.
  const lifecycleBlockers = [...array(target.blockers),
    ...persisted.filter((blocker) => !['certified_exact', 'inherited_same_fingerprint'].includes(blocker)),
    ...(target.identity_unavailable === true ? ['identity_unavailable'] : [])];
  const baseLifecycle = lifecycle({ ...target, blockers: lifecycleBlockers });
  const grantedAt = asDate(target.certificate_granted_at);
  const latestSupersededAt = supersessionEvents.map((event) => asDate(event.created_at)).find((date) => date !== null) ?? null;
  // A superseded or undatable certificate is not current evidence, so it must leave every certified projection.
  const supersession_reason = baseLifecycle !== 'certified' ? null
    : !grantedAt ? 'certificate_grant_timestamp_missing'
      : latestSupersededAt && latestSupersededAt.getTime() > grantedAt.getTime() ? 'superseded_after_certificate'
        : null;
  const demoted_from = supersession_reason ? baseLifecycle : null;
  return {
    key: target.key, target_id: target.target_id, identity: target.target_identity,
    strategy_type_id: target.strategy_type_id ?? null, strategy_category: target.strategy_category ?? null,
    instrument_id: target.instrument_id ?? null, identity_unavailable: target.identity_unavailable === true,
    fingerprint: target.execution_fingerprint, fingerprint_schema_version: target.fingerprint_schema_version,
    certificate_granted_at: nullableString(target.certificate_granted_at),
    // Historical predecessor retirement is displayed alongside, but a later supersession invalidates current certification.
    lifecycle: supersession_reason ? 'certifying' : baseLifecycle, lane: number(target.lane), pooled, remaining_gaps,
    supersession: {
      events: supersessionEvents.length,
      predecessors: supersessionEvents.filter((event) => event.execution_fingerprint !== nullableString(target.execution_fingerprint)).length,
      latest: supersessionEvents[0] ?? null,
      latest_predecessor: supersessionEvents.find((event) => event.execution_fingerprint !== nullableString(target.execution_fingerprint)) ?? null,
      certificate_superseded: supersession_reason !== null,
      reason: supersession_reason,
      demoted_from,
      superseded_at: latestSupersededAt?.toISOString() ?? null,
    },
    velocity: { per_day: velocityPerDay, source: 'max_edge_candidate_usable_velocity' },
    forecast: { projected_days, projected_date: projected_days === null ? null : new Date(now.getTime() + projected_days * 86_400_000).toISOString() },
    current_lanes: number(target.current_lanes), candidate_supply: number(target.candidate_supply),
    edge_validated_supply: number(target.edge_validated_supply), candidate_backed: number(target.candidate_supply) > 0,
    blockers: allBlockers, persisted_blockers: persisted,
  };
}

/** #1100 AC-9. `candidate_backed_keys` is the FULL pre-exclusion population: an
 *  externally-blocked key stays counted and named, never subtracted, so the claim
 *  can never be satisfied by emptying its own input set. */
function completionProjection(exact: Array<{ key: string; candidate_backed: boolean; lifecycle: string; blockers: string[] }>, certifiedKeys: ReadonlySet<string>) {
  const candidateBackedTargets = exact.filter((target) => target.candidate_backed === true);
  const candidateBackedByKey = new Map<string, typeof candidateBackedTargets>();
  for (const target of candidateBackedTargets) candidateBackedByKey.set(target.key, [...(candidateBackedByKey.get(target.key) ?? []), target]);
  const candidateBackedKeys = [...candidateBackedByKey.keys()].sort();
  const certifiedCandidateBackedKeys = candidateBackedKeys.filter((key) => certifiedKeys.has(key));
  // EVERY candidate-backed target of the key must carry an external blocker — one
  // uncovered target leaves the key as open campaign work.
  const externallyBlockedKeys = candidateBackedKeys.filter((key) => !certifiedKeys.has(key)
    && (candidateBackedByKey.get(key) ?? []).every((target) => target.blockers.some((blocker) => EXTERNAL_COMPLETION_BLOCKERS.has(blocker))));
  const externallyBlockedSet = new Set(externallyBlockedKeys);
  const unresolvedKeys = candidateBackedKeys.filter((key) => !certifiedKeys.has(key) && !externallyBlockedSet.has(key));
  const unknownBlockers = [...new Set(exact.flatMap((target) => target.blockers)
    .filter((blocker) => !KNOWN_CATALOG_BLOCKERS.has(blocker)))].sort();
  const reason = candidateBackedKeys.length === 0 ? 'no_candidate_backed_keys'
    : unresolvedKeys.length === 0 ? 'ok' : 'unresolved_candidate_backed_keys';
  const claimable = candidateBackedKeys.length > 0 && unresolvedKeys.length === 0;
  return { claimable, reason, candidate_backed_keys: candidateBackedKeys.length,
    certified_candidate_backed_keys: certifiedCandidateBackedKeys.length,
    externally_blocked_keys: externallyBlockedKeys.length, unresolved_keys: unresolvedKeys.length,
    unresolved_sample: unresolvedKeys.slice(0, 20),
    ...(unresolvedKeys.length > 20 ? { unresolved_truncated: true } : {}),
    external_blocker_allowlist: [...EXTERNAL_COMPLETION_BLOCKERS].sort(), unknown_blockers: unknownBlockers };
}

/**
 * Liveness of the independent reverse-check producer itself
 * (`scripts/campaign_reverse_checks.py`), evaluated fail-closed.
 *
 * The producer is the campaign's answer to "did each daily job actually run?" — and it was
 * exempt from its own question. It last wrote a receipt 2026-07-23 and went silent for 12
 * days with its timer disabled; the surface named no stop condition and no alert for it, so
 * the only trace was `remediation.reasons: ['reverse_check_receipt_stale']`, surfaced as
 * `issue_1097_remediation_or_canary_unavailable` — a dead watchdog misattributed to missing
 * canary evidence. Absence of a receipt is never a pass.
 */
function reverseCheckLiveness(receipt: Record<string, any> | undefined, now: Date) {
  // The receipt's `checks` column can arrive as jsonb (array) or as text; an
  // empty or unreadable payload is not proof that the independent suite ran.
  let receiptChecks: unknown = receipt?.checks;
  if (typeof receiptChecks === 'string') {
    try { receiptChecks = JSON.parse(receiptChecks); } catch { receiptChecks = null; }
  }
  const runAt = asDate(receipt?.run_at);
  const age_hours = runAt ? Math.round(((now.getTime() - runAt.getTime()) / 3_600_000) * 10) / 10 : null;
  const check_count = Array.isArray(receiptChecks) ? receiptChecks.length : null;
  // A future-dated receipt beyond clock skew is corrupt evidence, not a late run. It reads
  // as its own reason because `receipt_stale` alongside a NEGATIVE age_hours is the same
  // misattribution this check exists to remove — `ageIsFresh` bounds both directions, so
  // without the explicit branch a 2036 row would be reported as "stale".
  const runAtInFuture = !!runAt && now.getTime() - runAt.getTime() < -MAX_CLOCK_SKEW_MS;
  const reason = !receipt ? 'receipt_missing'
    : !runAt ? 'receipt_run_at_unparseable'
      : !Array.isArray(receiptChecks) || receiptChecks.length === 0 ? 'receipt_checks_unreadable'
        : runAtInFuture ? 'receipt_run_at_in_future'
          : !ageIsFresh(receipt.run_at, now) ? 'receipt_stale' : 'ok';
  // Receipt status is intentionally not a liveness input: individual reverse checks
  // already report degradation; this check prevents the producer itself going silent.
  return { ok: reason === 'ok', evidence: { receipt_id: receipt?.id ?? null,
    run_at: nullableString(receipt?.run_at), producer_status: nullableString(receipt?.status), check_count,
    age_hours, max_age_hours: MAX_FRESHNESS_HOURS, reason } };
}

/**
 * #1097 remediation/canary evidence, evaluated fail-closed.
 *
 * This was a hardcoded `unavailable_by_dependency` placeholder while #1097 was an open
 * dependency. #1097 landed the canary actuator (append-only `canary_rollout_events` +
 * `canary_rollout_config`) and the reverse-check producer now emits a real
 * `canary_expected_commit_and_canary_first_verified` verdict, so the gate reads that
 * evidence instead. Absence of evidence is never a pass.
 */
function remediationProjection(input: CampaignInput, now: Date) {
  const actuatorMode = typeof input.canary_config?.mode === 'string' && input.canary_config.mode.trim()
    ? input.canary_config.mode : null;
  const actuator = {
    wired: actuatorMode !== null, mode: actuatorMode,
    max_actions_per_run: nullableNumber(input.canary_config?.max_actions_per_run),
    updated_at: nullableString(input.canary_config?.updated_at),
    updated_by: nullableString(input.canary_config?.updated_by),
  };
  // Per-FEATURE latest events. A globally-newest-row check would let a later unrelated
  // event mask an earlier, still-unresolved rollback on a different feature.
  const latest_events_by_feature = (input.canary_latest_events ?? []).map((event) => ({
    id: nullableString(event.id), feature_name: nullableString(event.feature_name), action: nullableString(event.action),
    from_phase: nullableString(event.from_phase), to_phase: nullableString(event.to_phase),
    target_commit: nullableString(event.target_commit), rollback_to_commit: nullableString(event.rollback_to_commit),
    created_at: nullableString(event.created_at),
  })).sort((a, b) => (a.feature_name ?? '').localeCompare(b.feature_name ?? ''));
  const unresolved_rollouts = latest_events_by_feature.filter((event) => UNRESOLVED_CANARY_ACTIONS.includes(event.action ?? ''));
  // An event we cannot classify is not a resolved event. The table's CHECK constraints make
  // this unreachable from the real producer, but an unclassifiable row must never read as safe.
  const indeterminate_events = latest_events_by_feature.filter((event) =>
    !event.feature_name || !event.action || !KNOWN_CANARY_ACTIONS.includes(event.action));
  const receipt = input.reverse_check;
  const receipt_fresh = !!receipt && ageIsFresh(receipt.run_at, now);
  // The receipt's `checks` column can arrive as jsonb (array) or as text; a payload we
  // cannot parse into an array is missing evidence, not passing evidence.
  let receiptChecks: unknown = receipt?.checks;
  if (typeof receiptChecks === 'string') {
    try { receiptChecks = JSON.parse(receiptChecks); } catch { receiptChecks = null; }
  }
  // ALL matching entries must agree — a duplicated id must not be satisfiable by finding the
  // first `ok:true` one. An empty match set is missing evidence, handled below.
  const canaryChecks = Array.isArray(receiptChecks)
    ? receiptChecks.map(record).filter((check) => check?.id === 'canary_expected_commit_and_canary_first_verified')
    : [];
  const canaryCheck = canaryChecks[0] ?? null;
  const canaryEvidence = record(canaryCheck?.evidence);
  // Mirror the producer's own verdict (scripts/campaign_reverse_checks.py): a bare `ok:true`
  // with no evidence payload is not a verified deploy. 'not_applicable' is accepted only for
  // the producer's exact no-promotion reason. Applied per ENTRY — validating only the first
  // duplicate would let a second, contradictory entry ride along.
  // A 'pass' must additionally carry the producer's proof fields (verify_deploy returns
  // feature_name/expected_commit/checks) — a shape-only `{result:'pass'}` proves nothing and
  // is not tied to a verified commit. The no-promotion verdict legitimately carries neither.
  const entryVerified = (check: Record<string, any> | null) => {
    const evidence = record(check?.evidence);
    const result = nullableString(evidence?.result);
    if (check?.ok !== true || check?.blocking !== true) return false;
    if (result === 'not_applicable') return array(evidence?.reasons).join(',') === 'no_promoted_canary_rollout';
    return result === 'pass'
      && !!nullableString(evidence?.feature_name)
      && /^[0-9a-f]{7,64}$/.test(nullableString(evidence?.expected_commit) ?? '')
      && Array.isArray(evidence?.checks) && evidence.checks.length > 0;
  };
  const evidenceResult = nullableString(canaryEvidence?.result);
  const deployVerified = canaryChecks.length > 0 && canaryChecks.every(entryVerified);
  const deploy_verification = {
    present: canaryCheck !== null, matching_checks: canaryChecks.length, ok: deployVerified,
    evidence_result: evidenceResult, receipt_run_at: nullableString(receipt?.run_at), receipt_fresh,
    evidence: canaryEvidence,
  };
  const reasons: string[] = [];
  if (!actuator.wired) reasons.push('actuator_not_wired');
  if (!receipt) reasons.push('reverse_check_receipt_missing');
  else if (!receipt_fresh) reasons.push('reverse_check_receipt_stale');
  if (!canaryCheck) reasons.push('canary_deploy_verification_missing');
  else if (!deployVerified) reasons.push('canary_deploy_verification_failed');
  // Zero events is an idle-but-wired actuator; any feature whose latest event is a
  // failure/rollback is an unresolved rollout.
  if (unresolved_rollouts.length) reasons.push('canary_rollout_in_failed_state');
  if (indeterminate_events.length) reasons.push('canary_rollout_event_indeterminate');
  return { issue: 1097, available: reasons.length === 0, reasons, actuator,
    latest_events_by_feature, unresolved_rollouts, indeterminate_events, deploy_verification };
}

export function buildEvidenceVelocityCampaign(input: CampaignInput, pagination = { limit: 50, offset: 0 }) {
  if (!input.snapshot) throw new Error('exactly one current catalog snapshot is required');
  const now = input.now ?? new Date();
  const persistedByTarget = new Map<string, string[]>();
  for (const row of input.persisted_blockers ?? []) persistedByTarget.set(String(row.target_id), array(row.blockers));
  const projectedHistory = fingerprintHistoryProjection(input.fingerprint_history ?? []);
  const supersessionEvents = projectedHistory.filter((event) => event.is_supersession);
  const supersessionByKey = new Map<string, ReturnType<typeof fingerprintHistoryProjection>>();
  for (const event of supersessionEvents) {
    const key = event.key ?? '';
    supersessionByKey.set(key, [...(supersessionByKey.get(key) ?? []), event]);
  }
  for (const events of supersessionByKey.values()) events.sort((a, b) => {
    const aDate = asDate(a.created_at); const bDate = asDate(b.created_at);
    return aDate && bDate && aDate.getTime() !== bDate.getTime() ? bDate.getTime() - aDate.getTime() : 0;
  });
  const exact = (input.targets ?? []).map((target) => targetProjection(target, persistedByTarget.get(String(target.target_id)) ?? [], now,
    supersessionByKey.get(String(target.key)) ?? []))
    .sort((a, b) => a.key.localeCompare(b.key) || a.target_id.localeCompare(b.target_id));
  const uniqueKeys = [...new Set(exact.map((target) => target.key))];
  if (uniqueKeys.length !== number(input.snapshot.current_denominator)) {
    throw new Error(`snapshot denominator ${input.snapshot.current_denominator} != projected keys ${uniqueKeys.length}`);
  }
  const certifiedKeys = [...new Set(exact.filter((target) => target.lifecycle === 'certified').map((target) => target.key))];
  const completion = completionProjection(exact, new Set(certifiedKeys));
  const catalogCertifiedKeys = [...new Set((input.targets ?? [])
    .filter((target) => String(target.lifecycle_status) === 'certified')
    .map((target) => String(target.key)))].sort();
  const projectedCertifiedKeys = [...certifiedKeys].sort();
  const catalogCertifiedSet = new Set(catalogCertifiedKeys);
  const projectedCertifiedSet = new Set(projectedCertifiedKeys);
  const onlyInProjection = projectedCertifiedKeys.filter((key) => !catalogCertifiedSet.has(key));
  const onlyInCatalog = catalogCertifiedKeys.filter((key) => !projectedCertifiedSet.has(key));
  const certifiedNumeratorReason = onlyInProjection.length === 0 && onlyInCatalog.length === 0 ? 'ok'
    : onlyInProjection.length > 0 && onlyInCatalog.length === 0 ? 'projection_ahead_of_catalog'
      : onlyInProjection.length === 0 ? 'catalog_ahead_of_projection' : 'divergent';
  const plans = input.plans ?? [];
  const latestPlan = plans[0];
  const actionCounts = (input.action_counts ?? []).filter((row) => Number(row.plan_id) === Number(latestPlan?.id));
  const mutationActionCounts = actionCounts.filter((row) => ['release_certified', 'replace_candidate'].includes(String(row.disposition)));
  const planned_count = mutationActionCounts.reduce((sum, row) => sum + number(row.count), 0);
  const applied_count = mutationActionCounts.reduce((sum, row) => sum + number(row.applied_count), 0);
  const freshness = input.producer_freshness ?? [];
  const producerFresh = !!latestPlan && freshness.length === 3 && freshness.every((row) => row.is_fresh === true && ageIsFresh(row.observed_at, now));
  // #1100: one controller cycle per completed NY RTH session, keyed exactly like the
  // #1099 shadow evaluator — never by the Mountain calendar date of input_as_of,
  // which splits one session across midnight and merges distinct sessions.
  const rthSessions = rthSessionDateSet(input.rth_session_dates ?? []);
  const isAdvisoryObservation = (plan: Record<string, any>) =>
    plan.mode === 'observe' && plan.applied_at === null && plan.recorded_write_count === 0;
  // A plan input on a proven non-session day (weekend/holiday) is a rerun of the prior
  // session; only DB-proven, unapplied observe plans may be advisory there. Keep
  // rollback history in the write count: a reverted write is still a write.
  const classifyCycle = (plan: Record<string, any>): { session: string | null; advisory: boolean } => {
    const local = nyWallClock(plan.input_as_of);
    const session = resolveCompletedRthSession(plan.input_as_of, rthSessions);
    const nonSessionDay = local !== null && isProvenNonSessionDate(local.date, rthSessions, now);
    return { session, advisory: session !== null && nonSessionDay && isAdvisoryObservation(plan) };
  };
  const windowSessions = new Map<number, string>();
  const weekendObservePlanIds: number[] = [];
  const invalidCyclePlanIds: number[] = [];
  for (const plan of plans) {
    const local = nyWallClock(plan.input_as_of);
    const { session, advisory } = classifyCycle(plan);
    if (!local || !session) { invalidCyclePlanIds.push(Number(plan.id)); continue; }
    if (advisory) { weekendObservePlanIds.push(Number(plan.id)); continue; }
    if (isProvenNonSessionDate(local.date, rthSessions, now)) { invalidCyclePlanIds.push(Number(plan.id)); continue; }
    windowSessions.set(Number(plan.id), session);
  }
  // Duplicate lookup by exact session key over every persisted plan that can share a
  // session with an evaluated one (the route bounds peers by time, not row count), so
  // an older cycle beyond the display window is still found.
  const sessionPeers = new Map<number, Record<string, any>>();
  for (const plan of [...plans, ...(input.session_peer_plans ?? [])]) sessionPeers.set(Number(plan.id), plan);
  const cycleKeys = new Set(windowSessions.values());
  const cycleCounts = new Map<string, number>([...cycleKeys].sort().map((key) => [key, 0]));
  const plansBySession = new Map<string, number[]>();
  for (const [id, plan] of sessionPeers) {
    const { session, advisory } = classifyCycle(plan);
    if (!session || advisory || !cycleKeys.has(session)) continue;
    cycleCounts.set(session, (cycleCounts.get(session) ?? 0) + 1);
    plansBySession.set(session, [...(plansBySession.get(session) ?? []), id]);
  }
  const duplicateCycle = [...cycleCounts.values()].some((count) => count > 1);
  const duplicateSessionPlanIds = Object.fromEntries([...plansBySession]
    .filter(([, ids]) => ids.length > 1).map(([key, ids]) => [key, ids.sort((a, b) => b - a)]));
  const exactControllerCycles = plans.length > 0 && cycleCounts.size > 0
    && invalidCyclePlanIds.length === 0 && [...cycleCounts.values()].every((count) => count === 1)
    && windowSessions.size + weekendObservePlanIds.length === plans.length;
  const audit = input.audit;
  const auditTotal = audit ? Object.values(audit).reduce((sum, value) => sum + Math.max(0, number(value)), 0) : Number.POSITIVE_INFINITY;
  const observedCapacity = input.capacity ?? {};
  // A once-proven ceiling must not stay green after its measuring producer dies.
  const safeCapacityCeiling = number(observedCapacity.safe_capacity_ceiling);
  const capacityEvidenceFresh = ageIsFresh(observedCapacity.measured_at, now);
  // Cold spares are inventory, not dispatch load. Compare the same enabled-seat
  // population measured by measure_campaign_capacity.py; missing demand is unsafe.
  const occupiedCapacity = observedCapacity.occupied_active_bench_seats;
  const capacityDemandValid = typeof occupiedCapacity === 'number' && Number.isSafeInteger(occupiedCapacity) && occupiedCapacity >= 0;
  const capacityReason = safeCapacityCeiling <= 0 ? 'ceiling_unmeasured'
    : !capacityEvidenceFresh ? 'ceiling_evidence_stale'
      : !capacityDemandValid ? 'enabled_capacity_unavailable'
        : occupiedCapacity > safeCapacityCeiling ? 'ceiling_exceeded' : 'ok';
  const capacityMeasured = safeCapacityCeiling > 0 && capacityEvidenceFresh;
  const observeOnly = latestPlan?.mode === 'observe';
  const activation = activationProjection(input);
  const drill = activationDrillProjection(input, now, activation.armed_stage);
  const remediation = remediationProjection(input, now);
  const reverseCheckProducerLiveness = reverseCheckLiveness(input.reverse_check, now);
  const mutationRows = input.daily_mutations ?? [];
  const mutationDays = mutationRows.map((row) => ({
    trading_date: String(row.trading_date ?? ''), mutations: number(row.mutations),
  })).filter((row) => row.trading_date);
  const controllerMutationsWithinCap = mutationDays.every((row) => row.mutations <= MAX_CONTROLLER_MUTATIONS_PER_DAY);
  const planModeKnown = ['observe', 'bounded_write', 'campaign'].includes(latestPlan?.mode);
  const validMutationCounts = mutationActionCounts.every((row) =>
    [row.count, row.applied_count].every((value) => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0));
  const expected_applied_count = !planModeKnown ? null : observeOnly ? 0 : planned_count;
  const plannedAppliedAgreement = planModeKnown && validMutationCounts && applied_count === expected_applied_count;
  const rawCertified = (input.targets ?? []).filter((target) => target.lifecycle_status === 'certified');
  const certificationCurrentFingerprintValid = rawCertified.every((target) =>
    target.current_status === 'archetype_verified' && target.latest_event_lifecycle === 'certified'
      && target.identity_unavailable !== true,
  );
  // Certification evidence is valid only for this exact current fingerprint.
  // A current verdict or an older certificate alone must never keep a target green.
  const unbackedCertifiedTargetIds = rawCertified
    .filter((target) => target.certificate_evidence_current !== true)
    .map((target) => String(target.target_id)).sort();
  const certificationEvidenceProvenanceValid = unbackedCertifiedTargetIds.length === 0;
  // Build from projected demotions, not the remaining certified set: filtering that set would fail open after demotion.
  const certifiedSupersessionViolations = exact.filter((target) => target.supersession.demoted_from === 'certified')
    .map((target) => ({ key: target.key, target_id: target.target_id, reason: target.supersession.reason,
      certificate_granted_at: target.certificate_granted_at, superseded_at: target.supersession.superseded_at }));
  const identityAvailable = exact.every((target) => !target.identity_unavailable);
  const lanes: Record<string, number> = {}; const states: Record<string, number> = {}; const blockers: Record<string, number> = {};
  for (const target of exact) {
    lanes[String(target.lane)] = (lanes[String(target.lane)] ?? 0) + 1;
    states[target.lifecycle] = (states[target.lifecycle] ?? 0) + 1;
    for (const blocker of target.blockers) blockers[blocker] = (blockers[blocker] ?? 0) + 1;
  }
  const typed = exact.filter((target) => !target.identity_unavailable);
  const lowFrequency = typed.filter((target) => target.velocity.per_day > 0 && target.velocity.per_day < 1);
  const limit = Math.min(100, Math.max(1, Math.floor(number(pagination.limit, 50))));
  const offset = Math.max(0, Math.floor(number(pagination.offset)));
  const lowFrequencyShare = typed.length ? lowFrequency.length / typed.length : null;
  const lowFrequencyShareDelta = lowFrequencyShare === null ? null : lowFrequencyShare - LOW_FREQUENCY_SHARE_LIMIT;
  const checks = [
    { id: 'producer_freshness_max_age_26h', blocking: true, ok: producerFresh, evidence: { producers: freshness, max_age_hours: MAX_FRESHNESS_HOURS } },
    { id: 'campaign_reverse_check_producer_fresh', blocking: true, ok: reverseCheckProducerLiveness.ok,
      evidence: reverseCheckProducerLiveness.evidence },
    { id: 'controller_exactly_one_plan_per_mountain_cycle', blocking: true, ok: exactControllerCycles, evidence: { cycle_runs: Object.fromEntries(cycleCounts), duplicate_cycle: duplicateCycle,
      weekend_observe_plan_ids: weekendObservePlanIds, invalid_cycle_plan_ids: invalidCyclePlanIds,
      cycle_key: 'completed_ny_rth_session', plan_sessions: Object.fromEntries(windowSessions),
      duplicate_session_plan_ids: duplicateSessionPlanIds } },
    { id: 'ledger_counters_zero', blocking: true, ok: auditTotal === 0, evidence: { counters: audit ?? null, total: auditTotal } },
    { id: 'controller_mutations_per_day_at_most_10', blocking: true, ok: controllerMutationsWithinCap, evidence: { daily_mutations: mutationDays, max: MAX_CONTROLLER_MUTATIONS_PER_DAY } },
    { id: 'planned_applied_agreement', blocking: true, ok: plannedAppliedAgreement, evidence: { plan_id: latestPlan?.id ?? null, mode: latestPlan?.mode ?? null, planned_count, expected_applied_count, applied_count, valid_counts: validMutationCounts } },
    { id: 'certification_current_fingerprint_validity', blocking: true, ok: certificationCurrentFingerprintValid, evidence: { certified_targets: rawCertified.length, current_certified_keys: certifiedKeys.length } },
    { id: 'certification_current_fingerprint_evidence_provenance', blocking: true, ok: certificationEvidenceProvenanceValid,
      evidence: { certified_targets: rawCertified.length, unbacked_target_ids: unbackedCertifiedTargetIds } },
    { id: 'certified_key_not_superseded_after_certificate', blocking: true, ok: certifiedSupersessionViolations.length === 0,
      evidence: { certified_keys: exact.filter((target) => target.lifecycle === 'certified').length + certifiedSupersessionViolations.length,
        demoted_keys: certifiedSupersessionViolations.length, violations: certifiedSupersessionViolations.slice(0, 20),
        ...(certifiedSupersessionViolations.length > 20 ? { violations_truncated: true } : {}) } },
    { id: 'certified_numerator_reconciles_with_catalog', blocking: true, ok: certifiedNumeratorReason === 'ok',
      evidence: { projected_certified_keys: projectedCertifiedKeys.length, catalog_certified_keys: catalogCertifiedKeys.length,
        only_in_projection: onlyInProjection.slice(0, 20), only_in_catalog: onlyInCatalog.slice(0, 20),
        ...(onlyInProjection.length > 20 ? { only_in_projection_truncated: true } : {}),
        ...(onlyInCatalog.length > 20 ? { only_in_catalog_truncated: true } : {}), reason: certifiedNumeratorReason } },
    { id: 'low_frequency_target_share_25_percent', blocking: false,
      ok: lowFrequencyShareDelta !== null && Math.abs(lowFrequencyShareDelta) <= LOW_FREQUENCY_SHARE_TOLERANCE,
      evidence: { exact_targets: typed.length, low_frequency_exact_targets: lowFrequency.length, share: lowFrequencyShare,
        target: LOW_FREQUENCY_SHARE_LIMIT, delta: lowFrequencyShareDelta, tolerance: LOW_FREQUENCY_SHARE_TOLERANCE } },
    { id: 'simultaneous_safe_capacity_required', blocking: true, ok: capacityMeasured,
      evidence: { safe_capacity_ceiling: number(observedCapacity.safe_capacity_ceiling), measured_at: observedCapacity.measured_at ?? null,
        reason: capacityReason, evidence_fresh: capacityEvidenceFresh, max_age_hours: MAX_FRESHNESS_HOURS } },
    { id: 'safe_capacity_ceiling_exceeded', blocking: true, ok: capacityReason === 'ok',
      evidence: { active_bench_accounts: number(observedCapacity.active_bench_accounts),
        occupied_active_bench_seats: capacityDemandValid ? occupiedCapacity : null, demand_basis: 'enabled_bench_seats',
        safe_capacity_ceiling: observedCapacity.safe_capacity_ceiling ?? null, measured_at: observedCapacity.measured_at ?? null,
        reason: capacityReason, evidence_fresh: capacityEvidenceFresh, max_age_hours: MAX_FRESHNESS_HOURS } },
    { id: 'issue_1097_remediation_or_canary_required', blocking: true, ok: remediation.available,
      evidence: { issue: 1097, reasons: remediation.reasons, actuator: remediation.actuator,
        latest_events_by_feature: remediation.latest_events_by_feature,
        unresolved_rollouts: remediation.unresolved_rollouts,
        indeterminate_events: remediation.indeterminate_events, deploy_verification: remediation.deploy_verification } },
    { id: 'observe_only_current_mode', blocking: true, ok: observeOnly, evidence: { plan_id: latestPlan?.id ?? null, mode: latestPlan?.mode ?? null } },
    // #1240: a stage armed above the contiguous enabled prefix means some lower
    // stage was disarmed underneath it — the campaign is running a control it has
    // not earned. That is a stop condition regardless of overall plan health.
    { id: 'activation_stage_chain_contiguous', blocking: true, ok: activation.out_of_order.length === 0,
      evidence: { armed_stage: activation.armed_stage, armed_mode: activation.armed_mode,
        out_of_order: activation.out_of_order, registry_complete: activation.complete } },
    /** Stage ordering proves a prerequisite is armed, never that the chain can be walked back. */
    { id: 'activation_reversibility_drill_proven', blocking: true, ok: drill.ok,
      evidence: { reason: drill.reason, present: drill.present, outcome: drill.outcome, finished_at: drill.finished_at,
        age_days: drill.age_days, proven_stage: drill.proven_stage, armed_stage: activation.armed_stage, max_age_days: DRILL_MAX_AGE_DAYS,
        ...(drill.reason === 'drill_proof_missing_capability_steps' ? { unproven_steps: drill.unproven_steps } : {}),
        ...(drill.reason === 'drill_receipt_missing_transition_link'
          ? { enable_transition_id: drill.enable_transition_id, rollback_transition_id: drill.rollback_transition_id } : {}) } },
    { id: 'identity_available', blocking: true, ok: identityAvailable, evidence: { unavailable_target_ids: exact.filter((target) => target.identity_unavailable).map((target) => target.target_id) } },
    // Zero candidate-backed keys makes the completion claim vacuously satisfiable, and an
    // unclassified blocker literal silently redefines what "externally blocked" means. Both
    // are evidence-integrity stop conditions; both read ok against the live catalog today.
    // `completion.claimable` itself is deliberately NOT a check — an incomplete campaign is
    // the expected daily state, and a permanently-false check would pin `overall: blocked`
    // and drown the real stop conditions in `alerts`.
    { id: 'completion_claim_evidence_non_vacuous', blocking: true, ok: completion.candidate_backed_keys > 0,
      evidence: { candidate_backed_keys: completion.candidate_backed_keys, exact_targets: exact.length, unique_keys: uniqueKeys.length } },
    { id: 'completion_blocker_vocabulary_known', blocking: true, ok: completion.unknown_blockers.length === 0,
      evidence: { unknown_blockers: completion.unknown_blockers, known_blockers: [...KNOWN_CATALOG_BLOCKERS].sort(),
        external_blocker_allowlist: [...EXTERNAL_COMPLETION_BLOCKERS].sort() } },
  ];
  const alertId: Record<string, string> = {
    producer_freshness_max_age_26h: 'stale_or_missing_producer_evidence',
    // Before this, a dead producer surfaced only as issue_1097_remediation_or_canary_unavailable,
    // misattributing a silent watchdog to missing canary evidence.
    campaign_reverse_check_producer_fresh: 'campaign_reverse_check_producer_silent',
    controller_exactly_one_plan_per_mountain_cycle: 'duplicate_controller_cycle',
    ledger_counters_zero: 'ledger_audit_divergence',
    certification_current_fingerprint_evidence_provenance: 'certificate_without_current_fingerprint_evidence',
    certified_key_not_superseded_after_certificate: 'certified_key_superseded_after_certificate',
    certified_numerator_reconciles_with_catalog: 'certified_numerator_catalog_divergence',
    simultaneous_safe_capacity_required: 'safe_capacity_ceiling_unmeasured',
    safe_capacity_ceiling_exceeded: 'safe_capacity_ceiling_exceeded',
    issue_1097_remediation_or_canary_required: 'issue_1097_remediation_or_canary_unavailable',
    observe_only_current_mode: 'activation_not_observe_only',
    activation_stage_chain_contiguous: 'activation_stage_armed_above_prerequisite',
    completion_claim_evidence_non_vacuous: 'completion_claim_evidence_vacuous',
    completion_blocker_vocabulary_known: 'completion_blocker_vocabulary_drift',
    activation_reversibility_drill_proven: 'activation_reversibility_unproven',
  };
  const alerts = checks.filter((check) => !check.ok).map((check) => alertId[check.id] ?? check.id);
  const stop_conditions = checks.filter((check) => check.blocking && !check.ok).map((check) => check.id);
  const overall: CampaignHealth = stop_conditions.length ? 'blocked' : 'healthy';
  return {
    schema_version: 'evidence-velocity-campaign/v1', generated_at: now.toISOString(), overall,
    catalog: { snapshot_hash: input.snapshot.snapshot_hash, baseline: number(input.snapshot.baseline_denominator),
      current: number(input.snapshot.current_denominator), delta: number(input.snapshot.denominator_delta),
      unique_keys: uniqueKeys.length, exact_targets: exact.length, certified_unique_keys: certifiedKeys.length,
      catalog_certified_count: catalogCertifiedKeys.length,
      completion_percentage: uniqueKeys.length ? (certifiedKeys.length / uniqueKeys.length) * 100 : 0,
      candidate_backed_keys: completion.candidate_backed_keys,
      candidate_backed_certified_keys: completion.certified_candidate_backed_keys,
      candidate_backed_completion_percentage: completion.candidate_backed_keys
        ? (completion.certified_candidate_backed_keys / completion.candidate_backed_keys) * 100 : 0 },
    completion, lanes, states, blockers, targets: { total: exact.length, limit, offset, items: exact.slice(offset, offset + limit) },
    fingerprint_history: projectedHistory,
    supersession: {
      events_total: supersessionEvents.length,
      certificates_demoted: certifiedSupersessionViolations.length,
      historical_schema_events: supersessionEvents.filter((event) => event.historical_schema === true).length,
      keys_with_supersession: new Set(supersessionEvents.map((event) => event.key).filter((key): key is string => key !== null)).size,
      catalog_keys_with_superseded_predecessor: new Set(exact.filter((target) =>
        (supersessionByKey.get(target.key) ?? []).some((event) => event.execution_fingerprint !== target.fingerprint)).map((target) => target.key)).size,
      schema_versions: [...new Set(supersessionEvents.map((event) => event.fingerprint_schema_version)
        .filter((version): version is string => version !== null))].sort(),
    },
    controller: { latest: latestPlan ? { id: latestPlan.id, plan_hash: latestPlan.plan_hash, mode: latestPlan.mode,
      generated_at: latestPlan.generated_at, input_as_of: latestPlan.input_as_of, applied_at: latestPlan.applied_at,
      body_summary: latestPlan.body?.summary ?? latestPlan.body ?? null } : null,
      producer_freshness: freshness, action_dispositions: actionCounts, planned_count, expected_applied_count, applied_count, duplicate_cycle: duplicateCycle,
      cycle_runs: Object.fromEntries(cycleCounts) },
    reverse_audit: { counters: audit ?? null, fresh_at_response_time: true },
    reverse_check: input.reverse_check ?? null,
    reverse_check_liveness: { ...reverseCheckProducerLiveness.evidence, ok: reverseCheckProducerLiveness.ok },
    capacity: { configured_numbered_accounts: number(observedCapacity.configured_numbered_accounts),
      active_bench_accounts: number(observedCapacity.active_bench_accounts), occupied_active_bench_seats: number(observedCapacity.occupied_active_bench_seats),
      cold_spares: number(observedCapacity.cold_spares), safe_capacity_ceiling: observedCapacity.safe_capacity_ceiling ?? null,
      measured_at: observedCapacity.measured_at ?? null },
    remediation,
    breadth: { exact_targets: exact.length, unique_strategy_types: new Set(typed.map((target) => target.strategy_type_id).filter(Boolean)).size,
      unique_categories: new Set(typed.map((target) => target.strategy_category).filter(Boolean)).size,
      unique_instruments: new Set(typed.map((target) => target.instrument_id).filter(Boolean)).size,
      low_frequency_exact_targets: lowFrequency.length, low_frequency_exact_target_share: lowFrequencyShare,
      low_frequency_target_share: LOW_FREQUENCY_SHARE_LIMIT, low_frequency_share_delta: lowFrequencyShareDelta },
    next_five_forecasts: exact.filter((target) => target.forecast.projected_days !== null)
      .sort((a, b) => a.forecast.projected_days! - b.forecast.projected_days! || a.key.localeCompare(b.key)).slice(0, 5),
    slo: { thresholds: { ...THRESHOLDS, producer_max_age_hours: MAX_FRESHNESS_HOURS,
      exact_runs_per_mountain_cycle: 1, ledger_counters: 0, controller_mutations_per_day: MAX_CONTROLLER_MUTATIONS_PER_DAY,
      planned_applied_agreement: true, certification_current_fingerprint_validity: true,
      certification_current_fingerprint_evidence_provenance: true,
      certified_key_not_superseded_after_certificate: true,
      certified_numerator_reconciles_with_catalog: true,
      low_frequency_target_share: LOW_FREQUENCY_SHARE_LIMIT, low_frequency_share_tolerance: LOW_FREQUENCY_SHARE_TOLERANCE,
      simultaneous_safe_capacity_required: true,
      safe_capacity_ceiling_exceeded: true,
      issue_1097_remediation_or_canary_required: true, observe_only_current_mode: true, identity_available: true,
      activation_stage_chain_contiguous: true, completion_claim_evidence_non_vacuous: true,
      completion_blocker_vocabulary_known: true, activation_reversibility_drill_proven: true,
      activation_drill_max_age_days: DRILL_MAX_AGE_DAYS, required_drill_steps: REQUIRED_DRILL_STEP_IDS },
      checks, alerts, stop_conditions },
    activation_readiness: { observe_only: observeOnly, ready: overall === 'healthy' && observeOnly && drill.ok, blockers: stop_conditions,
      reversibility_proven: drill.ok, drill,
      registry_complete: activation.complete, unknown_modes: activation.unknown_modes,
      armed_stage: activation.armed_stage, armed_mode: activation.armed_mode, out_of_order: activation.out_of_order,
      modes: activation.modes, recent_transitions: activation.recent_transitions },
  };
}
