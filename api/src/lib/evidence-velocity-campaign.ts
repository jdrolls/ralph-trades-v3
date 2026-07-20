/** Pure read-only projection for the #1100 evidence-velocity campaign API. */

export type CampaignHealth = 'healthy' | 'degraded' | 'blocked';
export interface CampaignInput {
  snapshot?: Record<string, any>;
  targets?: Array<Record<string, any>>;
  fingerprint_history?: Array<Record<string, any>>;
  plans?: Array<Record<string, any>>;
  action_counts?: Array<Record<string, any>>;
  daily_mutations?: Array<Record<string, any>>;
  producer_freshness?: Array<Record<string, any>>;
  persisted_blockers?: Array<Record<string, any>>;
  audit?: Record<string, any>;
  capacity?: Record<string, any>;
  reverse_check?: Record<string, any>;
  now?: Date;
}

const THRESHOLDS = { matched_trades: 20, regimes: 2, distinct_seats: 3, verified_seats: 3 } as const;
const MAX_FRESHNESS_HOURS = 26;
const MAX_CONTROLLER_MUTATIONS_PER_DAY = 10;
const LOW_FREQUENCY_SHARE_LIMIT = 0.25;
const LOW_FREQUENCY_SHARE_TOLERANCE = 0.05;
// Keep in sync with scripts/archetype_catalog.py::_state(): #1148 makes firm
// availability a soft research attribute, not a lifecycle terminator.
export const CATALOG_SOFT_BLOCKERS: ReadonlySet<string> = new Set(['no_supply', 'no_edge_validated', 'firm_unavailable']);
const number = (value: unknown, fallback = 0) => Number.isFinite(Number(value)) ? Number(value) : fallback;
const asDate = (value: unknown) => {
  const parsed = value ? new Date(String(value)) : null;
  return parsed && !Number.isNaN(parsed.getTime()) ? parsed : null;
};
const array = (value: unknown): string[] => Array.isArray(value) ? value.map(String) : [];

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

function mountainCycleDate(value: unknown) {
  const timestamp = asDate(value);
  if (!timestamp) return null;
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/Denver', year: 'numeric', month: '2-digit', day: '2-digit',
  }).formatToParts(timestamp);
  const field = (type: string) => parts.find((part) => part.type === type)?.value;
  const year = field('year'); const month = field('month'); const day = field('day');
  return year && month && day ? `${year}-${month}-${day}` : null;
}

function ageIsFresh(value: unknown, now: Date) {
  const timestamp = asDate(value);
  return !!timestamp && now.getTime() - timestamp.getTime() <= MAX_FRESHNESS_HOURS * 3_600_000;
}

function targetProjection(target: Record<string, any>, persisted: string[], now: Date) {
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
  return {
    key: target.key, target_id: target.target_id, identity: target.target_identity,
    strategy_type_id: target.strategy_type_id ?? null, strategy_category: target.strategy_category ?? null,
    instrument_id: target.instrument_id ?? null, identity_unavailable: target.identity_unavailable === true,
    fingerprint: target.execution_fingerprint, fingerprint_schema_version: target.fingerprint_schema_version,
    lifecycle: lifecycle({ ...target, blockers: allBlockers }), lane: number(target.lane), pooled, remaining_gaps,
    velocity: { per_day: velocityPerDay, source: 'max_edge_candidate_usable_velocity' },
    forecast: { projected_days, projected_date: projected_days === null ? null : new Date(now.getTime() + projected_days * 86_400_000).toISOString() },
    current_lanes: number(target.current_lanes), blockers: allBlockers,
    persisted_blockers: persisted,
  };
}

export function buildEvidenceVelocityCampaign(input: CampaignInput, pagination = { limit: 50, offset: 0 }) {
  if (!input.snapshot) throw new Error('exactly one current catalog snapshot is required');
  const now = input.now ?? new Date();
  const persistedByTarget = new Map<string, string[]>();
  for (const row of input.persisted_blockers ?? []) persistedByTarget.set(String(row.target_id), array(row.blockers));
  const exact = (input.targets ?? []).map((target) => targetProjection(target, persistedByTarget.get(String(target.target_id)) ?? [], now))
    .sort((a, b) => a.key.localeCompare(b.key) || a.target_id.localeCompare(b.target_id));
  const uniqueKeys = [...new Set(exact.map((target) => target.key))];
  if (uniqueKeys.length !== number(input.snapshot.current_denominator)) {
    throw new Error(`snapshot denominator ${input.snapshot.current_denominator} != projected keys ${uniqueKeys.length}`);
  }
  const certifiedKeys = [...new Set(exact.filter((target) => target.lifecycle === 'certified').map((target) => target.key))];
  const plans = input.plans ?? [];
  const latestPlan = plans[0];
  const actionCounts = (input.action_counts ?? []).filter((row) => Number(row.plan_id) === Number(latestPlan?.id));
  const mutationActionCounts = actionCounts.filter((row) => ['release_certified', 'replace_candidate'].includes(String(row.disposition)));
  const planned_count = mutationActionCounts.reduce((sum, row) => sum + number(row.count), 0);
  const applied_count = mutationActionCounts.reduce((sum, row) => sum + number(row.applied_count), 0);
  const freshness = input.producer_freshness ?? [];
  const producerFresh = !!latestPlan && freshness.length === 3 && freshness.every((row) => row.is_fresh === true && ageIsFresh(row.observed_at, now));
  const cycleCounts = new Map<string, number>();
  for (const plan of plans) {
    const cycleDate = String(plan.cycle_date ?? mountainCycleDate(plan.input_as_of) ?? '');
    if (cycleDate) cycleCounts.set(cycleDate, (cycleCounts.get(cycleDate) ?? 0) + 1);
  }
  const duplicateCycle = [...cycleCounts.values()].some((count) => count > 1);
  const exactControllerCycles = plans.length > 0 && cycleCounts.size > 0
    && [...cycleCounts.values()].every((count) => count === 1) && cycleCounts.size === plans.length;
  const audit = input.audit;
  const auditTotal = audit ? Object.values(audit).reduce((sum, value) => sum + Math.max(0, number(value)), 0) : Number.POSITIVE_INFINITY;
  const observedCapacity = input.capacity ?? {};
  const capacityMeasured = asDate(observedCapacity.measured_at) !== null && number(observedCapacity.safe_capacity_ceiling) > 0;
  const capacityExceeded = capacityMeasured
    && number(observedCapacity.active_bench_accounts) > number(observedCapacity.safe_capacity_ceiling);
  const observeOnly = latestPlan?.mode === 'observe';
  const mutationRows = input.daily_mutations ?? [];
  const mutationDays = mutationRows.map((row) => ({
    trading_date: String(row.trading_date ?? ''), mutations: number(row.mutations),
  })).filter((row) => row.trading_date);
  const controllerMutationsWithinCap = mutationDays.every((row) => row.mutations <= MAX_CONTROLLER_MUTATIONS_PER_DAY);
  const plannedAppliedAgreement = !!latestPlan && planned_count === applied_count;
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
    { id: 'controller_exactly_one_plan_per_mountain_cycle', blocking: true, ok: exactControllerCycles, evidence: { cycle_runs: Object.fromEntries(cycleCounts), duplicate_cycle: duplicateCycle } },
    { id: 'ledger_counters_zero', blocking: true, ok: auditTotal === 0, evidence: { counters: audit ?? null, total: auditTotal } },
    { id: 'controller_mutations_per_day_at_most_10', blocking: true, ok: controllerMutationsWithinCap, evidence: { daily_mutations: mutationDays, max: MAX_CONTROLLER_MUTATIONS_PER_DAY } },
    { id: 'planned_applied_agreement', blocking: true, ok: plannedAppliedAgreement, evidence: { plan_id: latestPlan?.id ?? null, planned_count, applied_count } },
    { id: 'certification_current_fingerprint_validity', blocking: true, ok: certificationCurrentFingerprintValid, evidence: { certified_targets: rawCertified.length, current_certified_keys: certifiedKeys.length } },
    { id: 'certification_current_fingerprint_evidence_provenance', blocking: true, ok: certificationEvidenceProvenanceValid,
      evidence: { certified_targets: rawCertified.length, unbacked_target_ids: unbackedCertifiedTargetIds } },
    { id: 'low_frequency_target_share_25_percent', blocking: false,
      ok: lowFrequencyShareDelta !== null && Math.abs(lowFrequencyShareDelta) <= LOW_FREQUENCY_SHARE_TOLERANCE,
      evidence: { exact_targets: typed.length, low_frequency_exact_targets: lowFrequency.length, share: lowFrequencyShare,
        target: LOW_FREQUENCY_SHARE_LIMIT, delta: lowFrequencyShareDelta, tolerance: LOW_FREQUENCY_SHARE_TOLERANCE } },
    { id: 'simultaneous_safe_capacity_required', blocking: true, ok: capacityMeasured, evidence: { safe_capacity_ceiling: number(observedCapacity.safe_capacity_ceiling), measured_at: observedCapacity.measured_at ?? null } },
    { id: 'safe_capacity_ceiling_exceeded', blocking: true, ok: !capacityExceeded,
      evidence: { active_bench_accounts: number(observedCapacity.active_bench_accounts),
        safe_capacity_ceiling: observedCapacity.safe_capacity_ceiling ?? null, measured_at: observedCapacity.measured_at ?? null } },
    { id: 'issue_1097_remediation_or_canary_required', blocking: true, ok: false, evidence: { issue: 1097, remediation: 'unavailable_by_dependency' } },
    { id: 'observe_only_current_mode', blocking: true, ok: observeOnly, evidence: { plan_id: latestPlan?.id ?? null, mode: latestPlan?.mode ?? null } },
    { id: 'identity_available', blocking: true, ok: identityAvailable, evidence: { unavailable_target_ids: exact.filter((target) => target.identity_unavailable).map((target) => target.target_id) } },
  ];
  const alertId: Record<string, string> = {
    producer_freshness_max_age_26h: 'stale_or_missing_producer_evidence',
    controller_exactly_one_plan_per_mountain_cycle: 'duplicate_controller_cycle',
    ledger_counters_zero: 'ledger_audit_divergence',
    certification_current_fingerprint_evidence_provenance: 'certificate_without_current_fingerprint_evidence',
    simultaneous_safe_capacity_required: 'safe_capacity_ceiling_unmeasured',
    safe_capacity_ceiling_exceeded: 'safe_capacity_ceiling_exceeded',
    issue_1097_remediation_or_canary_required: 'issue_1097_remediation_or_canary_unavailable',
    observe_only_current_mode: 'activation_not_observe_only',
  };
  const alerts = checks.filter((check) => !check.ok).map((check) => alertId[check.id] ?? check.id);
  const stop_conditions = checks.filter((check) => check.blocking && !check.ok).map((check) => check.id);
  const overall: CampaignHealth = stop_conditions.length ? 'blocked' : 'healthy';
  return {
    schema_version: 'evidence-velocity-campaign/v1', generated_at: now.toISOString(), overall,
    catalog: { snapshot_hash: input.snapshot.snapshot_hash, baseline: number(input.snapshot.baseline_denominator),
      current: number(input.snapshot.current_denominator), delta: number(input.snapshot.denominator_delta),
      unique_keys: uniqueKeys.length, exact_targets: exact.length, certified_unique_keys: certifiedKeys.length,
      completion_percentage: uniqueKeys.length ? (certifiedKeys.length / uniqueKeys.length) * 100 : 0 },
    lanes, states, blockers, targets: { total: exact.length, limit, offset, items: exact.slice(offset, offset + limit) },
    fingerprint_history: input.fingerprint_history ?? [],
    controller: { latest: latestPlan ? { id: latestPlan.id, plan_hash: latestPlan.plan_hash, mode: latestPlan.mode,
      generated_at: latestPlan.generated_at, input_as_of: latestPlan.input_as_of, applied_at: latestPlan.applied_at,
      body_summary: latestPlan.body?.summary ?? latestPlan.body ?? null } : null,
      producer_freshness: freshness, action_dispositions: actionCounts, planned_count, applied_count, duplicate_cycle: duplicateCycle,
      cycle_runs: Object.fromEntries(cycleCounts) },
    reverse_audit: { counters: audit ?? null, fresh_at_response_time: true },
    reverse_check: input.reverse_check ?? null,
    capacity: { configured_numbered_accounts: number(observedCapacity.configured_numbered_accounts),
      active_bench_accounts: number(observedCapacity.active_bench_accounts), occupied_active_bench_seats: number(observedCapacity.occupied_active_bench_seats),
      cold_spares: number(observedCapacity.cold_spares), safe_capacity_ceiling: observedCapacity.safe_capacity_ceiling ?? null,
      measured_at: observedCapacity.measured_at ?? null },
    remediation: { issue: 1097, available: false, evidence: 'unavailable_by_dependency' },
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
      low_frequency_target_share: LOW_FREQUENCY_SHARE_LIMIT, low_frequency_share_tolerance: LOW_FREQUENCY_SHARE_TOLERANCE,
      simultaneous_safe_capacity_required: true,
      safe_capacity_ceiling_exceeded: true,
      issue_1097_remediation_or_canary_required: true, observe_only_current_mode: true, identity_available: true },
      checks, alerts, stop_conditions },
    activation_readiness: { observe_only: observeOnly, ready: overall === 'healthy' && observeOnly, blockers: stop_conditions },
  };
}
