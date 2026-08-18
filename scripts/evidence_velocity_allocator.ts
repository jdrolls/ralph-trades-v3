/** #1099 deterministic, observe-first evidence-velocity planner.
 *
 * The planner is deliberately pure. The CLI reads data and, when asked to
 * record, persists the immutable plan body plus its seat actions. The migration
 * installs narrow release, replacement, repair-ledger, audit, and rollback
 * functions. Observe mode makes no writes, bounded_write dispatches certified
 * releases only, and campaign dispatches releases, replacements, and verified
 * repair-ledger records. Rollback is the inverse path for applied actions.
 */
import { randomUUID } from 'node:crypto';
import postgres from 'postgres';
import { acquireCampaignControllerRun, assertPlannerModeActivated, loadActivationStates, type CampaignControllerRunLease } from './campaign_activation_controls.ts';

export const SEAT_CLASSIFICATIONS = [
  'no_counterfactual_signal', 'signal_not_emitted', 'expected_gate_block',
  'order_not_sent', 'broker_not_filled', 'fill_not_reconciled', 'fidelity_failed',
  'healthy_accruing', 'certified', 'blocked_data', 'unknown_degraded',
] as const;
export type SeatClassification = typeof SEAT_CLASSIFICATIONS[number];
export type Disposition = 'keep' | 'repair' | 'replace_candidate' | 'release_certified' | 'blocked';
export type PlannerMode = 'observe' | 'bounded_write' | 'campaign';
export type Blocker = 'candidate_supply' | 'capacity' | 'research_cap' | 'lane_over_capacity' | 'firm_legality' | 'instrument_legality' |
  'session_legality' | 'roll_legality' | 'stop_legality' | 'enrollment_legality' |
  'edge_legality' | 'zero_valid_candidate' | 'inherited_same_fingerprint' | 'certified_exact' | 'blocked_data' | 'lane_ledger_divergence';

export type FreshnessInput = {
  catalog_as_of: string | null;
  /** Hash stored on the sole persisted is_current catalog snapshot. */
  persisted_catalog_hash: string | null;
  /** Hash recomputed from current authorities by the canonical export/snapshot pipeline. */
  catalog_content_hash: string | null;
  archetype_verifier_as_of: string | null;
  seat_evidence_as_of: string | null;
  /** Upstream nightly bench refresh reported a safety-guard refusal, so this run's seat state is known-degraded (for example, selected retires rolled back and remain enabled). Not a timestamp age gate — a producer-integrity signal. */
  bench_refresh_degraded: boolean;
  max_age_hours: number;
};
export type Freshness = { fresh: boolean; blockers: string[] };
export type ExecutionEvidence = {
  execution_status: string | null;
  t0_count: number | null;
  expected_counterfactual_signal: boolean | null;
  signal_emitted: boolean | null;
  expected_gate_blocked: boolean | null;
  live_orders: number | null;
  broker_fills: number | null;
  nt_fills: number | null;
  reconciled_fills: number | null;
  matched: number | null;
  unmatched_bt: number | null;
  unmatched_live: number | null;
  reason: string | null;
  fresh: boolean;
};
export type Seat = {
  id: number;
  winner_id: string;
  sim_account_id: string;
  firm?: string;
  target_id: string | null;
  archetype_key: string | null;
  fingerprint: string | null;
  enabled: boolean;
  dedicated?: boolean;
  inherited_same_fingerprint?: boolean;
  has_open_position: boolean;
  certificate_current_exact: boolean;
  enrolled_at: string;
  matched_trades: number;
  evidence: ExecutionEvidence;
  legal?: boolean;
};
export type Candidate = {
  target_id: string;
  winner_id: string;
  empirical_matched_velocity: number;
  projected_certification_days: number | null;
  opportunity_rate: number;
  edge_health: number;
  execution_health: number;
  near_certified_depth: number;
  low_frequency: boolean;
  /** Every fact is authoritative and target-scoped; absent data is false. */
  legal: Partial<Record<'data' | 'edge' | 'firm' | 'instrument' | 'session' | 'roll' | 'stop' | 'enrollment', boolean>>;
};
export type CatalogTarget = {
  target_id: string;
  archetype_key: string;
  fingerprint: string;
  candidate_supply: number;
  edge_validated_supply: number;
  lifecycle_status: string;
  catalog_blockers: string[];
  pooled_matched: number;
  certification_threshold: number;
  opportunity_rate: number;
  edge_health: number;
  execution_health: number;
  near_certified_depth: number;
  /**
   * #1555 — THE definition of "a current lane for this exact target": an enabled
   * `role='bench'` `live_strategies` row, ON A `role='bench'` SIM ACCOUNT, whose
   * (winner_id, sim_account_id) pair carries an ACTIVE (`testing`|`graduated`)
   * `forward_test_bench` enrollment, on an active account with no pa_active/funded
   * link. The active enrollment supplies the evidence epoch (`ftb.enrolled_at`), so a
   * row without one bears no attributable evidence; and a seat `availableAccounts`
   * can never hand out is not this planner's lane at all.
   *
   * Where the two derivations are and are NOT symmetric — state it exactly, because the
   * whole point of #1555 is that an unstated asymmetry is what fired nightly:
   *   - The ENROLLMENT predicate is shared. Both sides require an active enrollment, so
   *     the mismatch #1555 fixed cannot recur.
   *   - The SIM-ACCOUNT scope is catalog-side only, deliberately. An enrolled seat that
   *     drifts onto a non-bench account must surface as `derivation_mismatch` and freeze
   *     the target, not vanish silently from the plan's action list.
   * That asymmetry cannot hide a divergence, because `non_bench_occupancy_lanes` counts
   * exactly the rows the scope excludes and clause 3 blocks on any non-zero value. Every
   * enabled bench row on this target is therefore counted by exactly one of the three
   * columns, and each column has a clause — which is the sense in which the comparison
   * is like-with-like: not "both queries are byte-identical", but "no row escapes".
   */
  current_lanes: number;
  /**
   * #1555 — the same population WITHOUT the enrollment filter: every enabled bench
   * `live_strategies` row mapped to this target, whether or not it is evidence-bearing.
   * This is the pre-#1555 meaning of `current_lanes`, retained as a distinct field so
   * the gap between the two ledgers stays visible instead of being erased by the join.
   * `occupancy_lanes > current_lanes` means at least one enabled bench row on this
   * target has no active enrollment — the recurring two-ledger defect that
   * `refresh_bench.ts reconcile` owns the repair for.
   */
  occupancy_lanes: number;
  /**
   * #1555/#1556 — enabled bench rows on this target whose sim account is unavailable
   * to the allocator: wrong/missing role, inactive, or linked to pa_active/funded money.
   * Excluded from both counts above because they are not planner lanes, and counted here
   * so that exclusion can never make a target look healthy. The legacy field name is
   * retained for persisted-plan compatibility; any non-zero value is a divergence.
   */
  non_bench_occupancy_lanes: number;
  low_frequency: boolean;
  /** This target's own archetype-verifier row is within the producer freshness window. */
  verifier_fresh: boolean;
  certificate_current_exact: boolean;
  inherited_same_fingerprint: boolean;
};
export type LaneAllocation = {
  lane: number;
  winner_id: string | null;
  sim_account_id: string | null;
  blocker: Blocker | null;
  reason: string;
};
export type TargetAllocation = {
  target_id: string;
  archetype_key: string;
  fingerprint: string;
  priority: number;
  lanes: LaneAllocation[];
  blockers: Blocker[];
};
export type ActionCore = {
  key: string;
  disposition: Disposition;
  classification: SeatClassification;
  live_strategy_id: number;
  winner_id: string;
  fingerprint: string | null;
  reason: string;
  projected_days: number | null;
};
export type ReplacementAction = ActionCore & {
  disposition: 'replace_candidate';
  candidate_winner_id: string;
  target_id: string;
  sim_account_id: number;
  firm: string;
};
export type Action = ActionCore | ReplacementAction;
export type PlannerInput = {
  input_as_of: string;
  freshness: FreshnessInput;
  targets: CatalogTarget[];
  candidates: Candidate[];
  seats: Seat[];
  /** Sorted free active bench accounts. Candidates never carry a proposed account. */
  available_account_ids: string[];
  max_changes?: number;
};
export type EvidenceVelocityPlan = {
  schema_version: 'evidence-velocity-plan/v2';
  input_as_of: string;
  freshness: Freshness;
  max_changes: number;
  target_allocations: TargetAllocation[];
  actions: Action[];
  summary: Record<Disposition, number>;
};

/**
 * Persist a plan with Postgres.js JSON parameters, never stringified JSON casts.
 *
 * `tx.json(value)` is important here: a JavaScript string cast to jsonb becomes
 * a JSONB string, whereas this binds the JavaScript object as a JSONB object.
 */
export async function persistEvidenceVelocityPlan(
  tx: postgres.TransactionSql, planHash: string, mode: PlannerMode, plan: EvidenceVelocityPlan,
): Promise<number> {
  const inserted = await tx<{ id: number }[]>`INSERT INTO evidence_velocity_plans(plan_hash,mode,input_as_of,body) VALUES (${planHash},${mode},${plan.input_as_of},${tx.json(plan)}) ON CONFLICT(plan_hash) DO NOTHING RETURNING id`;
  const existing = inserted.length ? inserted : await tx<{ id: number }[]>`SELECT id FROM evidence_velocity_plans WHERE plan_hash=${planHash}`;
  if (existing.length !== 1) throw new Error(`unable to resolve immutable plan ${planHash}`);
  const planId = existing[0].id;
  for (const action of plan.actions) await tx`INSERT INTO evidence_velocity_actions(plan_id,action_key,disposition,live_strategy_id,winner_id,fingerprint,payload) VALUES (${planId},${action.key},${action.disposition},${action.live_strategy_id},${action.winner_id}::uuid,${action.fingerprint},${tx.json(action)}) ON CONFLICT(plan_id,action_key) DO NOTHING`;
  return planId;
}

const HOUR_MS = 3_600_000;
/** Small tolerance for producer clock skew; larger future evidence is untrustworthy. */
const MAX_FUTURE_EVIDENCE_SKEW_MS = 5 * 60_000;
const legalBlockers: Array<[keyof Candidate['legal'], Blocker]> = [
  ['data', 'blocked_data'], ['edge', 'edge_legality'], ['firm', 'firm_legality'], ['instrument', 'instrument_legality'], ['session', 'session_legality'],
  ['roll', 'roll_legality'], ['stop', 'stop_legality'], ['enrollment', 'enrollment_legality'],
];

function ageHours(value: string | null, asOf: string): number | null {
  if (!value) return null;
  const valueMs = Date.parse(value);
  const asOfMs = Date.parse(asOf);
  if (Number.isNaN(valueMs) || Number.isNaN(asOfMs) || valueMs > asOfMs + MAX_FUTURE_EVIDENCE_SKEW_MS) return null;
  return Math.max(0, (asOfMs - valueMs) / HOUR_MS);
}

/**
 * A time-series producer's recency is its MOST RECENT write, not the oldest member
 * of the population it wrote about. A row the producer has nothing to say about yet
 * (an unverified catalog target, a seat not rewritten today) is a per-row coverage
 * fact and must never be reported as producer staleness — collapsing the population
 * minimum to `null` pinned `archetype_verifier_stale`/`seat_evidence_stale` on every
 * plan since 2026-07-16 and made the #1099 activation gate unsatisfiable (#1099).
 *
 * Fail-closed is preserved at both ends: no timestamps at all (producer never ran)
 * and any unparseable timestamp both yield `null`, which `assessFreshness` treats as
 * stale.
 */
export function producerAsOf(times: Array<string | null | undefined>): string | null {
  let newest: string | null = null; let newestMs = Number.NEGATIVE_INFINITY;
  for (const time of times) {
    if (time === null || time === undefined || time === '') continue;
    const timeMs = Date.parse(time);
    if (Number.isNaN(timeMs)) return null;
    if (timeMs > newestMs) { newest = time; newestMs = timeMs; }
  }
  return newest;
}

/**
 * A seat's own evidence age. Previously every seat was hardcoded `fresh: true` and
 * relied on the (broken) global gate, so once the global gate is measured correctly a
 * seat with genuinely stale evidence would be diagnosed as if its evidence were current.
 * This keeps that seat — and only that seat — fail-closed as `blocked_data` (#1099).
 */
export function seatEvidenceFresh(evidenceAsOf: string | null | undefined, inputAsOf: string, maxAgeHours: number): boolean {
  const age = ageHours(evidenceAsOf ?? null, inputAsOf);
  return age !== null && Number.isFinite(maxAgeHours) && maxAgeHours >= 0 && age <= maxAgeHours;
}

export function assessFreshness(input: FreshnessInput, inputAsOf: string): Freshness {
  const blockers: string[] = [];
  // A content-addressed catalog is fresh only when the persisted is_current snapshot
  // matches a hash recomputed from current authoritative facts through the canonical
  // export/snapshot pipeline. Its timestamp is intentionally not age-gated: a stable
  // catalog may be old, while a changed authority whose sync did not run must fail closed.
  if (!input.catalog_as_of || !input.persisted_catalog_hash || !input.catalog_content_hash ||
      input.persisted_catalog_hash !== input.catalog_content_hash) blockers.push('catalog_stale');
  // archetype_verifier and seat_evidence are time-series producers and retain their age gates.
  for (const [name, timestamp] of Object.entries({
    archetype_verifier: input.archetype_verifier_as_of,
    seat_evidence: input.seat_evidence_as_of,
  })) {
    const age = ageHours(timestamp, inputAsOf);
    // Fail closed: NaN or negative CLI windows previously made `age > max_age_hours` false.
    if (age === null || !Number.isFinite(input.max_age_hours) || input.max_age_hours < 0 || age > input.max_age_hours) blockers.push(`${name}_stale`);
  }
  // This is producer integrity, not a timestamp gate: a refused retire rolls
  // back selected seats and leaves their enabled bench state untrustworthy.
  if (input.bench_refresh_degraded) blockers.push('bench_refresh_degraded');
  return { fresh: blockers.length === 0, blockers };
}

/** #1142: the seat's backtest counterfactual, unknown when no verify evidence exists. */
export function expectedCounterfactualSignal(matched: number | null, unmatchedBt: number | null): boolean | null {
  return unmatchedBt === null || unmatchedBt === undefined ? null : (matched ?? 0) + unmatchedBt > 0;
}

/** The classification is a total, ordered partition: it never infers health. */
export function classifyEvidence(evidence: ExecutionEvidence, certified = false): SeatClassification {
  if (!evidence.fresh) return 'blocked_data';
  // Certification is an exact, fresh verifier fact.  It must not be obscured by
  // optional/incomplete pipeline evidence that is otherwise fail-closed.
  if (certified) return 'certified';
  const failedStatus = evidence.execution_status === 'exec_failed' || evidence.execution_status === 'quarantined';
  if ((evidence.t0_count ?? 0) > 0 || failedStatus || /fidelity|mismatch|t0/i.test(evidence.reason ?? '')) return 'fidelity_failed';
  if (evidence.expected_counterfactual_signal === false) return 'no_counterfactual_signal';
  if (evidence.expected_counterfactual_signal === true && evidence.signal_emitted === false) return 'signal_not_emitted';
  if (evidence.expected_gate_blocked === true) return 'expected_gate_block';
  if (evidence.signal_emitted === true && evidence.live_orders === 0) return 'order_not_sent';
  if (evidence.live_orders !== null && evidence.live_orders > 0 && evidence.broker_fills === 0) return 'broker_not_filled';
  if (evidence.nt_fills !== null && evidence.nt_fills > 0 && evidence.reconciled_fills === 0) return 'fill_not_reconciled';
  if (evidence.matched !== null && evidence.matched > 0 && evidence.t0_count === 0 && !failedStatus) return 'healthy_accruing';
  return 'unknown_degraded';
}

export function classifySeat(seat: Seat, inputAsOf: string, fresh = true): ActionCore {
  const evidence = { ...seat.evidence, fresh: seat.evidence.fresh && fresh };
  const classification = classifyEvidence(evidence, seat.certificate_current_exact);
  const elapsedDays = Math.max(1, (Date.parse(inputAsOf) - Date.parse(seat.enrolled_at)) / 86_400_000);
  const velocity = seat.matched_trades / elapsedDays;
  const projected = velocity > 0 ? Math.max(0, (20 - seat.matched_trades) / velocity) : null;
  let disposition: Disposition = 'keep';
  let reason: string = classification;
  if (seat.has_open_position) { disposition = 'blocked'; reason = 'open_position'; }
  else if (seat.legal === false) { disposition = 'replace_candidate'; reason = 'seat_legality'; }
  else if (classification === 'certified' && (seat.dedicated ?? true) && !seat.inherited_same_fingerprint) disposition = 'release_certified';
  else if (['order_not_sent', 'broker_not_filled', 'fill_not_reconciled', 'fidelity_failed'].includes(classification)) disposition = 'repair';
  else if (['blocked_data', 'unknown_degraded'].includes(classification)) disposition = 'blocked';
  return { key: `${disposition}:${seat.id}:${seat.winner_id}:${seat.fingerprint ?? 'none'}`, disposition,
    classification, live_strategy_id: seat.id, winner_id: seat.winner_id, fingerprint: seat.fingerprint,
    reason, projected_days: projected };
}

function targetPriority(target: CatalogTarget, candidates: Candidate[] = []): number {
  const remaining = Math.max(0, target.certification_threshold - target.pooled_matched);
  const best = candidates.filter((candidate) => candidateBlocker(candidate) === null).sort(compareCandidates)[0];
  const candidateVelocity = best?.empirical_matched_velocity ?? 0;
  const candidateDays = best?.projected_certification_days ?? Number.POSITIVE_INFINITY;
  // Higher is earlier.  Remaining evidence is inverted: the closer target is
  // more immediately certifiable, while the final breadth term protects zero lanes.
  return (10_000 / (1 + remaining)) + target.opportunity_rate * 100 + target.edge_health * 20 +
    target.execution_health * 20 + target.near_certified_depth * 10 + candidateVelocity * 50 +
    (Number.isFinite(candidateDays) ? 100 / (1 + candidateDays) : 0) +
    // #1555: a malformed count freezes its own target; it must not also poison the
    // priority ordering of every other target through a NaN comparison.
    (Number.isFinite(target.current_lanes) ? Math.max(0, 4 - target.current_lanes) * 5 : 0);
}
function candidateBlocker(candidate: Candidate): Blocker | null {
  for (const [key, blocker] of legalBlockers) if (candidate.legal[key] !== true) return blocker;
  return null;
}
function compareCandidates(a: Candidate, b: Candidate): number {
  const aDays = a.projected_certification_days ?? Number.POSITIVE_INFINITY;
  const bDays = b.projected_certification_days ?? Number.POSITIVE_INFINITY;
  return b.empirical_matched_velocity - a.empirical_matched_velocity || aDays - bDays ||
    b.opportunity_rate - a.opportunity_rate || b.edge_health - a.edge_health ||
    b.execution_health - a.execution_health || b.near_certified_depth - a.near_certified_depth ||
    a.winner_id.localeCompare(b.winner_id);
}
function compareTargets(a: CatalogTarget, b: CatalogTarget, candidates: Map<string, Candidate[]>): number {
  return targetPriority(b, candidates.get(b.target_id)) - targetPriority(a, candidates.get(a.target_id)) ||
    a.archetype_key.localeCompare(b.archetype_key) || a.target_id.localeCompare(b.target_id);
}

/**
 * #1555 — coerce a lane count WITHOUT laundering a malformed value into a healthy zero.
 * `Number(null)` and `Number('')` are both 0, so a plain `Number()` in the row mapper
 * would defeat the fail-closed checks in `laneLedgerDivergence` before they ever ran.
 * Anything that is not an exact non-negative integer becomes NaN, which every one of
 * those checks treats as a divergence.
 */
export function exactLaneCount(value: unknown): number {
  if (typeof value === 'number') return Number.isInteger(value) && value >= 0 ? value : Number.NaN;
  if (typeof value === 'string' && /^\d+$/.test(value.trim())) return Number.parseInt(value, 10);
  if (typeof value === 'bigint' && value >= 0n) return Number(value);
  return Number.NaN;
}

/**
 * #1555 — the single definition of "the two ledgers disagree about this target".
 *
 * `lane_ledger_divergence` names a disagreement between the BENCH ledger
 * (`forward_test_bench`) and the LIVE ledger (`live_strategies`). There are exactly
 * two shapes of it, and both must freeze the target:
 *
 *  1. `derivation_mismatch` — the catalog-side lane count and the seat list disagree.
 *     Both now apply the same predicate (an enabled bench row WITH an active
 *     enrollment), so this is a should-never-fire invariant guard rather than the
 *     nightly-firing condition it was before #1555. It stays because the two queries
 *     still attribute seats to targets by different routes (a correlated subquery vs.
 *     a `LIMIT 1` LATERAL), and a future catalog carrying two targets that share an
 *     archetype_key would surface exactly here.
 *
 *  2. `enrollment_orphan` — an enabled bench `live_strategies` row mapped to this
 *     target has NO active `forward_test_bench` enrollment. Before #1555 this was
 *     caught only INCIDENTALLY, as the mismatch the missing join produced; adding the
 *     join without this clause would have silently retired the protection. The row is
 *     real: it holds a bench sim account and the live executor still trades it, but it
 *     carries no evidence epoch, so no evidence can be attributed to it. Repair is
 *     owned by `bun scripts/refresh_bench.ts reconcile` (its `lsDisablePairs` plan is
 *     this exact set), NOT by this planner.
 *
 *  3. `non_bench_account` — an enabled bench row on this target sits on a sim account
 *     that is not a bench account. The lane counts exclude it (it is not a lane this
 *     planner could ever fill), and this clause is what stops that exclusion from
 *     becoming an unfreeze: production carries one such row on a `copy_master` that is
 *     the sole signal source for a live Tradeify eval. Repair needs a deliberate
 *     decision, NOT `reconcile` — disabling it would cut the copy stream (#1557).
 *
 * The differential that matters: every target the pre-#1555 check froze
 * (`seats !== old_catalog_count`) is still frozen. `occupancy_lanes +
 * non_bench_occupancy_lanes` reconstructs that old count exactly, and each of its two
 * parts has its own clause — so a mismatch cannot hide in the split. With neither
 * clause firing, `occupancy == current` and `non_bench == 0`, which collapses the old
 * inequality into clause 1. Nothing that BLOCKED before can now silently pass.
 */
export function laneLedgerDivergence(
  target: Pick<CatalogTarget, 'current_lanes' | 'occupancy_lanes' | 'non_bench_occupancy_lanes'>,
  seatCount: number,
): 'derivation_mismatch' | 'enrollment_orphan' | 'non_bench_account' | null {
  if (seatCount !== target.current_lanes) return 'derivation_mismatch';
  // Fail closed on a malformed/absent occupancy count rather than reading it as "no
  // orphans": a missing column must never be the reason a target looks healthy.
  // Exact inequality, not `>`: occupancy counts a superset of the enrolled population,
  // so occupancy < current is impossible and means one of the two counts is wrong.
  if (!Number.isInteger(target.occupancy_lanes) || target.occupancy_lanes !== target.current_lanes) return 'enrollment_orphan';
  if (!Number.isInteger(target.non_bench_occupancy_lanes) || target.non_bench_occupancy_lanes !== 0) return 'non_bench_account';
  return null;
}

/** Allocates at most four lanes with global winner/account uniqueness and explicit empties. */
export function allocateTargets(input: PlannerInput, freshness = assessFreshness(input.freshness, input.input_as_of)): TargetAllocation[] {
  const byTarget = new Map<string, Candidate[]>();
  for (const candidate of input.candidates) byTarget.set(candidate.target_id, [...(byTarget.get(candidate.target_id) ?? []), candidate]);
  const allocations = new Map<string, TargetAllocation>();
  for (const target of input.targets) allocations.set(target.target_id, {
    target_id: target.target_id, archetype_key: target.archetype_key, fingerprint: target.fingerprint,
    priority: targetPriority(target, byTarget.get(target.target_id)), lanes: [], blockers: [],
  });
  const activeSeats = input.seats.filter((seat) => seat.enabled);
  const usedWinners = new Set(activeSeats.map((seat) => seat.winner_id));
  const usedAccounts = new Set(activeSeats.map((seat) => seat.sim_account_id));
  const freeAccounts = [...new Set(input.available_account_ids)].sort((a, b) => a.localeCompare(b));
  let capacity = freeAccounts.length;
  const laneLedgerDivergent = new Set<string>();
  for (const target of input.targets) {
    const allocation = allocations.get(target.target_id)!;
    const current = activeSeats.filter((seat) => seat.target_id === target.target_id)
      .sort((a, b) => a.id - b.id);
    if (laneLedgerDivergence(target, current.length) !== null) {
      // #1099/#1555: the bench ledger (forward_test_bench) and the live ledger
      // (live_strategies) disagree about this target's seats, so its occupancy is
      // unknown. Freeze only this target — aborting the planner took the whole
      // nightly observe plan down for every target for 8 days.
      laneLedgerDivergent.add(target.target_id);
      allocation.blockers.push('lane_ledger_divergence');
      continue;
    }
    if (current.length > 4) allocation.blockers.push('lane_over_capacity');
    // #1214: the target is frozen above capacity. Persist only four current lanes
    // because the immutable plan-body DB invariant requires exactly four; seats 5+
    // remain real input evidence but are deliberately not represented as a fifth lane.
    for (const [index, seat] of current.slice(0, 4).entries()) {
      allocation.lanes.push({ lane: index + 1, winner_id: seat.winner_id, sim_account_id: seat.sim_account_id,
        blocker: null, reason: 'current_exact' });
    }
  }
  const ranked = [...input.targets].sort((a, b) => compareTargets(a, b, byTarget));
  const isResearch = (target: CatalogTarget) => target.catalog_blockers.includes('firm_unavailable');
  const research = ranked.filter(isResearch);
  const lowDeployable = ranked.filter((target) => target.low_frequency && !isResearch(target));
  const initialFreeCapacity = capacity;
  // A deterministic 25%-ish visibility reservation, then merit order.  This
  // only chooses which target receives a scarce first lane; it never bypasses legality.
  const quota = Math.min(lowDeployable.length, Math.ceil(Math.min(initialFreeCapacity, ranked.length) * 0.25));
  const lowReserved = lowDeployable.slice(0, quota);
  const lowReservedTargets = new Set(lowReserved);
  // #1148: this is the contested-seat research reserve.  At very small
  // capacities the 15-20% band has no integral value, so retain one research
  // seat when research exists; the idle sweep below may still use spare seats.
  // Deliberate precedence at initialFreeCapacity === 1: the max(1, ...) floor
  // wins over the 25% low-frequency deployable quota, so the single seat goes to
  // research.  That inversion is confined to C === 1 (measured: zero divergence
  // from the pre-#1148 allocation at C >= 2) and is the accepted cost of keeping
  // the research floor non-zero at small capacity.  The production bench is 160
  // seats, so this path is not expected to bind.
  const researchCap = research.length ? Math.max(1, Math.round(initialFreeCapacity * 0.175)) : 0;
  let researchGranted = 0;
  let deployableDisplacedResearch = false;
  const researchSweepTargets = new Set<string>();
  const firstPass = [
    ...research,
    ...lowReserved,
    ...ranked.filter((target) => !isResearch(target) && !lowReservedTargets.has(target)),
  ];
  for (let lane = 1; lane <= 4; lane++) {
    const order = lane === 1 ? firstPass : [
      ...ranked.filter((target) => !isResearch(target)),
      ...research,
    ];
    for (const target of order) {
      const allocation = allocations.get(target.target_id)!;
      if (laneLedgerDivergent.has(target.target_id)) continue;
      // Producer recency answers whether the verifier ran at all; each target must
      // independently prove that its own verdict was written in that fresh run.
      if (!target.verifier_fresh) {
        if (lane === 1) allocation.blockers.push('blocked_data');
        continue;
      }
      if (target.certificate_current_exact || target.inherited_same_fingerprint) {
        if (lane === 1) allocation.blockers.push(target.inherited_same_fingerprint ? 'inherited_same_fingerprint' : 'certified_exact');
        continue;
      }
      if (allocation.lanes.length >= lane) continue;
      const candidates = (byTarget.get(target.target_id) ?? []).filter((candidate) => !usedWinners.has(candidate.winner_id));
      const legal = candidates.filter((candidate) => candidateBlocker(candidate) === null).sort(compareCandidates);
      if (legal.length === 0) {
        if (lane === 1) {
          const blocker = candidates.length === 0
            ? (target.candidate_supply === 0 ? 'candidate_supply' : 'zero_valid_candidate')
            : candidateBlocker(candidates.sort(compareCandidates)[0]) ?? 'zero_valid_candidate';
          allocation.blockers.push(blocker);
        }
        continue;
      }
      if (!freshness.fresh) { if (lane === 1) allocation.blockers.push('blocked_data'); continue; }
      if (isResearch(target) && researchGranted >= researchCap) {
        if (!allocation.blockers.includes('research_cap')) allocation.blockers.push('research_cap');
        researchSweepTargets.add(target.target_id);
        continue;
      }
      if (capacity === 0) { if (lane === 1) allocation.blockers.push('capacity'); continue; }
      const chosen = legal[0];
      const account = freeAccounts.find((id) => !usedAccounts.has(id));
      if (!account) { if (lane === 1) allocation.blockers.push('capacity'); continue; }
      allocation.lanes.push({ lane, winner_id: chosen.winner_id, sim_account_id: account, blocker: null, reason: 'selected' });
      usedWinners.add(chosen.winner_id); usedAccounts.add(account); capacity--;
      if (isResearch(target)) researchGranted++;
      else if (researchGranted >= researchCap) deployableDisplacedResearch = true;
    }
  }
  // The reserve orders contested seats; it must never strand capacity.  Sweep
  // cap-blocked research targets in the same fully tie-broken research merit
  // order, preserving all normal legality and uniqueness gates.
  while (capacity > 0) {
    let granted = false;
    for (const target of research) {
      if (capacity === 0) break;
      const allocation = allocations.get(target.target_id)!;
      if (laneLedgerDivergent.has(target.target_id) || !researchSweepTargets.has(target.target_id) || allocation.lanes.length >= 4 ||
        !target.verifier_fresh || target.certificate_current_exact || target.inherited_same_fingerprint || !freshness.fresh) continue;
      const chosen = (byTarget.get(target.target_id) ?? [])
        .filter((candidate) => !usedWinners.has(candidate.winner_id) && candidateBlocker(candidate) === null)
        .sort(compareCandidates)[0];
      const account = freeAccounts.find((id) => !usedAccounts.has(id));
      if (!chosen || !account) continue;
      allocation.lanes.push({ lane: allocation.lanes.length + 1, winner_id: chosen.winner_id,
        sim_account_id: account, blocker: null, reason: 'selected' });
      allocation.blockers = allocation.blockers.filter((blocker) => blocker !== 'research_cap');
      usedWinners.add(chosen.winner_id); usedAccounts.add(account); capacity--; granted = true;
    }
    if (!granted) break;
  }
  // `research_cap` records actual deployable displacement only. If research
  // itself exhausted the bench, report genuine capacity exhaustion instead.
  if (capacity > 0 || !deployableDisplacedResearch) for (const allocation of allocations.values()) {
    if (laneLedgerDivergent.has(allocation.target_id) || !allocation.blockers.includes('research_cap')) continue;
    allocation.blockers = allocation.blockers.filter((blocker) => blocker !== 'research_cap');
    if (capacity === 0 && !allocation.blockers.includes('capacity')) allocation.blockers.push('capacity');
  }
  for (const target of input.targets) {
    if (laneLedgerDivergent.has(target.target_id)) continue;
    const allocation = allocations.get(target.target_id)!;
    for (const blocker of target.catalog_blockers) {
      const mapped = blocker === 'capacity' ? 'capacity' : blocker === 'candidate_supply' || blocker === 'no_supply' ? 'candidate_supply' : null;
      if (mapped && !allocation.blockers.includes(mapped)) allocation.blockers.push(mapped);
    }
  }
  for (const target of input.targets) {
    const allocation = allocations.get(target.target_id)!;
    while (allocation.lanes.length < 4) {
      const lane = allocation.lanes.length + 1;
      const blocker = allocation.blockers[0] ?? (allocation.lanes.length ? 'candidate_supply' : 'zero_valid_candidate');
      allocation.lanes.push({ lane, winner_id: null, sim_account_id: null, blocker, reason: blocker });
    }
    allocation.blockers = [...new Set(allocation.blockers)].sort();
  }
  return input.targets.map((target) => allocations.get(target.target_id)!);
}

export function buildPlan(input: PlannerInput): EvidenceVelocityPlan {
  const freshness = assessFreshness(input.freshness, input.input_as_of);
  const cap = Math.min(10, Math.max(0, input.max_changes ?? 10));
  // Actions must bind to this exact allocation artifact.  In particular, a
  // replacement needs the newly selected candidate/account tuple, never the
  // occupied account from the seat it is replacing.
  const targetAllocations = allocateTargets(input, freshness);
  let actions: Action[] = input.seats.filter((seat) => seat.enabled).sort((a, b) => a.id - b.id)
    .map((seat) => {
      const action = classifySeat(seat, input.input_as_of, freshness.fresh);
      if (action.disposition !== 'replace_candidate') return action;
      const allocation = seat.target_id
        ? targetAllocations.find((row) => row.target_id === seat.target_id)
        : undefined;
      const lane = allocation?.lanes.find((row) => row.reason === 'selected' && row.winner_id !== seat.winner_id &&
        row.winner_id !== null && row.sim_account_id !== null && row.blocker === null && input.candidates.some((candidate) =>
          candidate.target_id === seat.target_id && candidate.winner_id === row.winner_id && candidateBlocker(candidate) === null));
      const simAccountId = Number(lane?.sim_account_id);
      if (!seat.target_id || !lane?.winner_id || !Number.isInteger(simAccountId) || !seat.firm) {
        return { ...action, disposition: 'blocked', key: `blocked:${seat.id}:${seat.winner_id}:${seat.fingerprint ?? 'none'}`,
          reason: 'replacement_inputs_unavailable' };
      }
      return { ...action, candidate_winner_id: lane.winner_id, target_id: seat.target_id,
        sim_account_id: simAccountId, firm: seat.firm };
    });
  let changes = 0;
  actions = actions.map((action) => {
    if (!['release_certified', 'replace_candidate'].includes(action.disposition)) return action;
    changes++;
    return changes <= cap ? action : { key: `blocked:${action.live_strategy_id}:${action.winner_id}:${action.fingerprint ?? 'none'}`,
      disposition: 'blocked', classification: action.classification, live_strategy_id: action.live_strategy_id,
      winner_id: action.winner_id, fingerprint: action.fingerprint, reason: 'change_cap', projected_days: action.projected_days };
  });
  const summary = Object.fromEntries((['keep', 'repair', 'replace_candidate', 'release_certified', 'blocked'] as Disposition[])
    .map((disposition) => [disposition, actions.filter((action) => action.disposition === disposition).length])) as Record<Disposition, number>;
  return { schema_version: 'evidence-velocity-plan/v2', input_as_of: input.input_as_of, freshness, max_changes: cap,
    target_allocations: targetAllocations, actions, summary };
}

/** Stable JSON has no wall-clock fields; callers must supply input_as_of. */
export function planHash(plan: EvidenceVelocityPlan): string {
  const hasher = new Bun.CryptoHasher('sha256'); hasher.update(JSON.stringify(plan)); return hasher.digest('hex');
}

export type ApplyOutcome = { applied: boolean; detail: string; recorded?: boolean };
export type ReleaseDispatcher = (action: Action) => Promise<ApplyOutcome[]>;
export type ReleaseTransaction = (operation: (dispatch: ReleaseDispatcher) => Promise<ApplyOutcome[]>) => Promise<ApplyOutcome[]>;
export type RepairResolution = {
  outcome: 'verified_failed' | 'verified_fixed' | 'post_budget_rotation';
  issue_reference: string;
};
export type CampaignDispatchers = {
  release: (action: Action) => Promise<ApplyOutcome[]>;
  replace: (action: Action) => Promise<ApplyOutcome[]>;
  repair: (action: Action, resolution: RepairResolution) => Promise<ApplyOutcome[]>;
};
export type CampaignOutcome = ApplyOutcome & { key: string; disposition: Disposition; dispatched: boolean };
export type CampaignTransaction = (
  operation: (dispatchers: CampaignDispatchers) => Promise<CampaignOutcome[]>,
) => Promise<CampaignOutcome[]>;
export type RollbackOutcome = { rolled_back: boolean; detail: string };
export type RollbackDispatcher = (key: string) => Promise<RollbackOutcome[]>;
export type RollbackTransaction = (operation: () => Promise<RollbackOutcome[]>) => Promise<RollbackOutcome[]>;

function boundedMaxApply(value: number | undefined): number {
  if (value === undefined) return 10;
  if (!Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(10, Math.floor(value)));
}

function skippedCampaignOutcome(action: Action, detail: string): CampaignOutcome {
  return { applied: false, detail, key: action.key, disposition: action.disposition, dispatched: false };
}

function outcomeApplied(outcome: ApplyOutcome, disposition?: Disposition): boolean {
  return disposition === 'repair' ? outcome.recorded ?? outcome.applied : outcome.applied;
}

async function checkedCampaignDispatch(
  action: Action,
  dispatcher: () => Promise<ApplyOutcome[]>,
): Promise<CampaignOutcome[]> {
  const outcomes = await dispatcher();
  const label = action.disposition === 'release_certified' ? 'release' : action.disposition;
  if (!outcomes.length) throw new Error(`${label} ${action.key} returned no outcome`);
  const idempotentDetail = action.disposition === 'repair'
    ? 'idempotent: already recorded'
    : 'idempotent: already applied';
  for (const outcome of outcomes) {
    if (!outcomeApplied(outcome, action.disposition) && outcome.detail !== idempotentDetail) {
      throw new Error(`${label} ${action.key} not applied: ${outcome.detail}`);
    }
  }
  return outcomes.map((outcome) => ({ ...outcome, key: action.key, disposition: action.disposition, dispatched: true }));
}

/** Applies a plan in order, retaining an explicit outcome for every action. */
export async function applyCampaignActions(
  actions: readonly Action[], transaction: CampaignTransaction,
  options: { mode: PlannerMode; repairs?: ReadonlyMap<string, RepairResolution>; maxApply?: number; fresh?: boolean },
): Promise<CampaignOutcome[]> {
  const maxApply = boundedMaxApply(options.maxApply);
  return transaction(async (dispatchers) => {
    const outcomes: CampaignOutcome[] = [];
    let seatChanges = 0;
    for (const action of actions) {
      if (options.mode === 'observe') {
        outcomes.push(skippedCampaignOutcome(action, 'skipped: observe mode'));
        continue;
      }
      // A stale plan never reaches a dispatcher.  The database refuses stale
      // writes too, but this keeps the client-side freshness guard the release
      // path always had, and reports every action rather than aborting.
      if (options.fresh === false) {
        outcomes.push(skippedCampaignOutcome(action, 'skipped: plan is not write-fresh'));
        continue;
      }
      if (action.disposition === 'keep') {
        outcomes.push(skippedCampaignOutcome(action, 'skipped: no write for keep'));
        continue;
      }
      if (action.disposition === 'blocked') {
        outcomes.push(skippedCampaignOutcome(action, `skipped: no write for blocked: ${action.reason}`));
        continue;
      }
      if (options.mode === 'bounded_write' && action.disposition !== 'release_certified') {
        outcomes.push(skippedCampaignOutcome(action, 'deferred: requires --mode campaign'));
        continue;
      }
      if (action.disposition === 'repair') {
        if (!action.fingerprint) {
          outcomes.push(skippedCampaignOutcome(action, 'deferred: repair requires an execution fingerprint'));
          continue;
        }
        const resolution = options.repairs?.get(action.key);
        if (!resolution) {
          outcomes.push(skippedCampaignOutcome(action, 'deferred: repair requires a verified outcome and durable issue reference'));
          continue;
        }
        outcomes.push(...await checkedCampaignDispatch(action, () => dispatchers.repair(action, resolution)));
        continue;
      }
      if (seatChanges >= maxApply) {
        outcomes.push(skippedCampaignOutcome(action, 'refused: client seat-change cap'));
        continue;
      }
      const dispatcher = action.disposition === 'release_certified'
        ? () => dispatchers.release(action)
        : () => dispatchers.replace(action);
      const dispatched = await checkedCampaignDispatch(action, dispatcher);
      outcomes.push(...dispatched);
      if (dispatched.some((outcome) => outcomeApplied(outcome, action.disposition))) seatChanges += 1;
    }
    return outcomes;
  });
}

/**
 * Apply the complete selected release set as one all-or-nothing transaction.
 * A database function may report only an exact idempotent retry as non-applied;
 * stale, deferred, cap, and refusal outcomes abort the enclosing transaction.
 */
export async function applySelectedCertifiedReleases(
  actions: readonly Action[], transaction: ReleaseTransaction,
): Promise<ApplyOutcome[]> {
  const selected = actions.filter((action) => action.disposition === 'release_certified');
  return transaction(async (release) => {
    const outcomes = await applyCampaignActions(selected, async (operation) => operation({
      release,
      replace: async () => { throw new Error('replacement dispatcher unavailable'); },
      repair: async () => { throw new Error('repair dispatcher unavailable'); },
    }), { mode: 'bounded_write' });
    return outcomes.map(({ key: _key, disposition: _disposition, dispatched: _dispatched, ...outcome }) => outcome);
  });
}

/** Rolls back supplied action keys in order as one all-or-nothing transaction. */
export async function rollbackCampaignActions(
  keys: readonly string[], transaction: RollbackTransaction, dispatcher: RollbackDispatcher,
): Promise<RollbackOutcome[]> {
  return transaction(async () => {
    const outcomes: RollbackOutcome[] = [];
    for (const key of keys) {
      const results = await dispatcher(key);
      if (!results.length) throw new Error(`rollback ${key} returned no outcome`);
      for (const outcome of results) if (!outcome.rolled_back && outcome.detail !== 'idempotent: already rolled back') {
        throw new Error(`rollback ${key} not rolled back: ${outcome.detail}`);
      }
      outcomes.push(...results);
    }
    return outcomes;
  });
}

function option(name: string): string | undefined {
  const inline = process.argv.find((argument) => argument.startsWith(`${name}=`));
  if (inline) return inline.slice(name.length + 1);
  const index = process.argv.indexOf(name); return index >= 0 ? process.argv[index + 1] : undefined;
}
function options(name: string): string[] {
  const values: string[] = [];
  for (let index = 0; index < process.argv.length; index += 1) {
    const argument = process.argv[index];
    if (argument.startsWith(`${name}=`)) values.push(argument.slice(name.length + 1));
    else if (argument === name) {
      const value = process.argv[index + 1];
      if (!value || value.startsWith('--')) throw new Error(`${name} requires a value`);
      values.push(value);
      index += 1;
    }
  }
  return values;
}
function parseMode(): PlannerMode {
  const mode = option('--mode') ?? 'observe';
  if (!['observe', 'bounded_write', 'campaign'].includes(mode)) throw new Error('--mode must be observe|bounded_write|campaign');
  return mode as PlannerMode;
}
function parseMaxApply(): number | undefined {
  const values = options('--max-apply');
  if (!values.length) return undefined;
  if (values.length !== 1 || !values[0]) throw new Error('--max-apply must be an integer');
  const value = values[0];
  const parsed = Number(value);
  if (!Number.isInteger(parsed)) throw new Error('--max-apply must be an integer');
  return Math.max(0, Math.min(10, parsed));
}
function parseRepairResolutions(): ReadonlyMap<string, RepairResolution> {
  const resolutions = new Map<string, RepairResolution>();
  for (const value of options('--repair')) {
    const match = /^([^=]+)=(verified_failed|verified_fixed|post_budget_rotation):(.+)$/.exec(value);
    if (!match || !match[1].trim() || !match[3].trim()) {
      throw new Error('--repair must be <action_key>=<verified_failed|verified_fixed|post_budget_rotation>:<issue_reference>');
    }
    if (resolutions.has(match[1])) throw new Error(`duplicate --repair for ${match[1]}`);
    resolutions.set(match[1], { outcome: match[2] as RepairResolution['outcome'], issue_reference: match[3] });
  }
  return resolutions;
}

type ExactTargetRow = {
  target_id: string; target_identity: unknown; strategy_type_id: unknown; instrument_id: unknown;
  contract_scale: unknown; bracket_band: unknown; candidate_winner_ids: unknown;
  edge_candidate_winner_ids: unknown; candidate_supply: unknown; edge_validated_supply: unknown;
  identity_unavailable: unknown;
};
const TARGET_IDENTITY_FIELDS = ['strategy_type_id', 'instrument_id', 'contract_scale', 'bracket_band'] as const;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

function canonicalJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  if (value !== null && typeof value === 'object') {
    const record = value as Record<string, unknown>;
    return `{${Object.keys(record).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(record[key])}`).join(',')}}`;
  }
  return JSON.stringify(value);
}
function targetIdForIdentity(identity: Record<string, string>): string {
  const hasher = new Bun.CryptoHasher('sha256'); hasher.update(canonicalJson(identity)); return `sha256:${hasher.digest('hex')}`;
}
function exactUuidMap(value: unknown, name: string, targetId: string): string[] {
  if (!Array.isArray(value) || value.some((item) => typeof item !== 'string' || !UUID_RE.test(item)) ||
      JSON.stringify(value) !== JSON.stringify([...new Set(value)].sort())) {
    throw new Error(`invalid ${name} for ${targetId}`);
  }
  return value;
}
/** Rejects aggregate-only catalog rows before any candidate or capacity read. */
export function validateExactTargets<T extends ExactTargetRow>(rows: T[]): Array<T & {
  target_identity: Record<string, string>; candidate_winner_ids: string[]; edge_candidate_winner_ids: string[];
  candidate_supply: number; edge_validated_supply: number;
}> {
  return rows.map((row) => {
    if (row.identity_unavailable === true) throw new Error(`target identity unavailable for ${row.target_id}; republish required`);
    const identity = row.target_identity;
    if (!identity || typeof identity !== 'object' || Array.isArray(identity) ||
        Object.keys(identity).length !== TARGET_IDENTITY_FIELDS.length ||
        TARGET_IDENTITY_FIELDS.some((field) => typeof (identity as Record<string, unknown>)[field] !== 'string' ||
          (identity as Record<string, unknown>)[field] !== row[field])) {
      throw new Error(`invalid target identity for ${row.target_id}`);
    }
    const exactIdentity = identity as Record<string, string>;
    if (targetIdForIdentity(exactIdentity) !== row.target_id) throw new Error(`target id hash mismatch for ${row.target_id}`);
    const candidates = exactUuidMap(row.candidate_winner_ids, 'candidate_winner_ids', row.target_id);
    const edgeCandidates = exactUuidMap(row.edge_candidate_winner_ids, 'edge_candidate_winner_ids', row.target_id);
    const candidateSupply = Number(row.candidate_supply); const edgeSupply = Number(row.edge_validated_supply);
    if (!Number.isInteger(candidateSupply) || !Number.isInteger(edgeSupply) || candidateSupply < 0 || edgeSupply < 0 ||
        candidateSupply !== candidates.length || edgeSupply !== edgeCandidates.length ||
        (candidateSupply > 0 && candidates.length === 0) || (edgeSupply > 0 && edgeCandidates.length === 0) ||
        edgeCandidates.some((id) => !candidates.includes(id))) {
      throw new Error(`target candidate map/count mismatch for ${row.target_id}`);
    }
    return { ...row, target_identity: exactIdentity, candidate_winner_ids: candidates,
      edge_candidate_winner_ids: edgeCandidates, candidate_supply: candidateSupply, edge_validated_supply: edgeSupply };
  });
}

async function loadInput(sql: postgres.Sql, inputAsOf: string, maxAgeHours: number, catalogContentHash: string | null, benchRefreshDegraded: boolean): Promise<PlannerInput> {
  const snapshots = await sql<{ id: number; created_at: string; snapshot_hash: string }[]>`SELECT id,created_at::text,snapshot_hash FROM archetype_catalog_snapshots WHERE is_current=true ORDER BY id`;
  if (snapshots.length !== 1) throw new Error(`expected exactly one current catalog snapshot, found ${snapshots.length}`);
  type LoadedTargetRow = ExactTargetRow & Record<string, any>;
  const targetRows = validateExactTargets(await sql<LoadedTargetRow[]>`SELECT t.target_id,t.target_identity,t.strategy_type_id,t.instrument_id,t.contract_scale,t.bracket_band,
    t.candidate_winner_ids,t.edge_candidate_winner_ids,t.identity_unavailable,t.archetype_key,t.execution_fingerprint AS fingerprint,
    t.key_schema_version,t.fingerprint_schema_version,t.candidate_supply,t.edge_validated_supply,t.lifecycle_status,t.blockers,
    COALESCE(av.pooled_matched,0)::int AS pooled_matched,COALESCE(av.verified_seats,0)::int AS verified_seats,
    (av.status='archetype_verified' AND av.lifecycle_status='certified') AS certificate_current_exact,
    (t.lifecycle_status='inherited') AS inherited_same_fingerprint,av.source_run_at::text AS verifier_as_of,
    -- #1555: current_lanes counts EVIDENCE-BEARING lanes — the forward_test_bench
    -- join below is the same INNER join the seat query applies, so the two
    -- derivations of "a current lane for this exact target" are like-with-like.
    -- Without it this side counted an enabled bench row with no active enrollment
    -- while the seat side dropped it, and allocateTargets froze the target on the
    -- resulting mismatch every night.
    -- The sim-account scope mirrors every account-eligibility predicate used by
    -- availableAccounts below: role='bench', active, and no pa_active/funded link.
    -- A seat the bench planner could never own is not a bench lane. Production carried
    -- one enabled role='bench' row on a copy_master account feeding a live Tradeify eval;
    -- inactive and money-linked seats are equally unavailable to the allocator.
    -- Enrollment eligibility is an EXISTS, never a JOIN: a (winner, sim_account) pair
    -- can carry MORE THAN ONE active forward_test_bench row (collapsing exactly those
    -- duplicates is what the refresh_bench.ts reconcile command is for), and a join would
    -- multiply count(*) per duplicate. What EXISTS buys is the SUPERSET property the
    -- divergence differential rests on: occupancy_lanes >= current_lanes always, so
    -- occupancy != current means an un-enrolled row and never join cardinality.
    -- It does NOT make a duplicate enrollment invisible. The seat query still emits one
    -- row per (seat, enrollment), so a duplicated pair yields seats > current_lanes and
    -- the target freezes as derivation_mismatch — which is the accurate label, since
    -- the two derivations genuinely disagree. That target also froze pre-#1555 (unscoped
    -- count 1 vs 2 seat rows); this changes the label, not the outcome. Deduplicating
    -- the seat side is reconcile's job, not the planner's.
    COALESCE((SELECT count(*) FROM live_strategies cls JOIN winners cw ON cw.id=cls.winner_id
      JOIN sim_accounts csa ON csa.id=cls.sim_account_id AND csa.role='bench' AND csa.is_active=true
      JOIN archetype_verdicts cav ON cav.archetype_key=cls.archetype_key AND cav.key_schema_version=t.key_schema_version
        AND cav.execution_fingerprint=t.execution_fingerprint AND cav.fingerprint_schema_version=t.fingerprint_schema_version
      WHERE cls.role='bench' AND cls.is_enabled=true AND cls.archetype_key=t.archetype_key
        AND cw.strategy_type_id=t.strategy_type_id AND cw.instrument_id=t.instrument_id
        AND NOT EXISTS(SELECT 1 FROM prop_farm_accounts cpfa WHERE cpfa.sim_account_id=cls.sim_account_id
          AND cpfa.status IN ('pa_active','funded'))
        AND EXISTS(SELECT 1 FROM forward_test_bench cftb WHERE cftb.winner_id=cls.winner_id
          AND cftb.sim_account_id=cls.sim_account_id AND cftb.status IN ('testing','graduated'))),0)::int AS current_lanes,
    -- #1555: the identical population WITHOUT the enrollment filter. Keeping the
    -- pre-#1555 count as its own column is what stops the join above from silently
    -- erasing the orphaned-row detection the mismatch used to provide incidentally.
    COALESCE((SELECT count(*) FROM live_strategies ols JOIN winners ow ON ow.id=ols.winner_id
      JOIN sim_accounts osa ON osa.id=ols.sim_account_id AND osa.role='bench' AND osa.is_active=true
      JOIN archetype_verdicts oav ON oav.archetype_key=ols.archetype_key AND oav.key_schema_version=t.key_schema_version
        AND oav.execution_fingerprint=t.execution_fingerprint AND oav.fingerprint_schema_version=t.fingerprint_schema_version
      WHERE ols.role='bench' AND ols.is_enabled=true AND ols.archetype_key=t.archetype_key
        AND ow.strategy_type_id=t.strategy_type_id AND ow.instrument_id=t.instrument_id
        AND NOT EXISTS(SELECT 1 FROM prop_farm_accounts opfa WHERE opfa.sim_account_id=ols.sim_account_id
          AND opfa.status IN ('pa_active','funded'))),0)::int AS occupancy_lanes,
    -- #1555/#1556: the population the two counts above EXCLUDE — enabled bench rows on
    -- any sim account this planner can never own (wrong/missing role, inactive, or linked
    -- to pa_active/funded money). Excluding them from lane counts is correct, but they
    -- must remain visible so an unavailable account can never make a target look healthy.
    COALESCE((SELECT count(*) FROM live_strategies nls JOIN winners nw ON nw.id=nls.winner_id
      LEFT JOIN sim_accounts nsa ON nsa.id=nls.sim_account_id
      JOIN archetype_verdicts nav ON nav.archetype_key=nls.archetype_key AND nav.key_schema_version=t.key_schema_version
        AND nav.execution_fingerprint=t.execution_fingerprint AND nav.fingerprint_schema_version=t.fingerprint_schema_version
      WHERE nls.role='bench' AND nls.is_enabled=true AND nls.archetype_key=t.archetype_key
        AND nw.strategy_type_id=t.strategy_type_id AND nw.instrument_id=t.instrument_id
        AND (nsa.role IS DISTINCT FROM 'bench' OR nsa.is_active IS DISTINCT FROM true
          OR EXISTS(SELECT 1 FROM prop_farm_accounts npfa WHERE npfa.sim_account_id=nls.sim_account_id
            AND npfa.status IN ('pa_active','funded')))),0)::int AS non_bench_occupancy_lanes
    FROM archetype_catalog_targets t LEFT JOIN archetype_verdicts av ON av.archetype_key=t.archetype_key
      AND av.key_schema_version=t.key_schema_version AND av.execution_fingerprint=t.execution_fingerprint
      AND av.fingerprint_schema_version=t.fingerprint_schema_version
    WHERE t.snapshot_id=${snapshots[0].id} ORDER BY t.target_id`);
  const candidateIds = [...new Set(targetRows.flatMap((target) => target.candidate_winner_ids))].sort();
  const winnerRows = candidateIds.length === 0 ? [] : await sql<any[]>`SELECT w.id::text AS winner_id,w.edge_status,i.active AS instrument_active,r.backtest_end::text,
    w.best_session,w.session_verdict_kind,w.session_grid_version,current_session_grid_version() AS current_session_grid_version,
    w.trades_per_tradeable_day::float AS trades_per_tradeable_day,
    history.expected_weekly_trades::float AS expected_weekly_trades,history.matched_trades::float AS matched_trades,
    history.enrolled_at::text AS history_enrolled_at,history.evidence_as_of::text AS history_evidence_as_of,
    (w.net_profit>0 AND w.trials_at_discovery>0 AND w.apex_potential_score IS NOT NULL AND r.backtest_end IS NOT NULL) AS base_qualified,
    (r.backtest_end <= (${inputAsOf}::timestamptz - interval '14 days')) AS lookahead_clear,
    NOT EXISTS(SELECT 1 FROM instrument_roll_calendar rc WHERE rc.instrument_id=w.instrument_id
      AND rc.roll_date BETWEEN (${inputAsOf}::timestamptz)::date AND ((${inputAsOf}::timestamptz)::date + 14)) AS roll_clear,
    (jsonb_typeof(w.parameters->'sl_ticks')='number' AND sf.min_sl_ticks IS NOT NULL
      AND (w.parameters->>'sl_ticks')::numeric>=sf.min_sl_ticks) AS stop_clear,
    NOT EXISTS(SELECT 1 FROM forward_test_bench b WHERE b.winner_id=w.id AND b.status IN ('testing','graduated'))
      AND NOT EXISTS(SELECT 1 FROM live_strategies ls WHERE ls.winner_id=w.id AND ls.is_enabled=true) AS unseated,
    NOT EXISTS(SELECT 1 FROM prop_farm_accounts pfa WHERE pfa.status IN ('pa_active','funded') AND
      (pfa.winner_id=w.id OR EXISTS(SELECT 1 FROM live_strategies prior WHERE prior.winner_id=w.id AND prior.sim_account_id=pfa.sim_account_id))) AS no_real_prop_link,
    EXISTS(SELECT 1 FROM forward_test_config cfg WHERE cfg.enabled=true) AS firm_available
    FROM winners w JOIN runs r ON r.id=w.run_id JOIN instruments i ON i.id=w.instrument_id
    LEFT JOIN instrument_sl_floor sf ON sf.instrument_id=w.instrument_id
    LEFT JOIN LATERAL (SELECT b.expected_weekly_trades,COALESCE(ls.matched_trades,0) AS matched_trades,b.enrolled_at,
      COALESCE(ls.execution_verified_at,ls.updated_at,b.enrolled_at) AS evidence_as_of
      FROM forward_test_bench b LEFT JOIN live_strategies ls ON ls.winner_id=b.winner_id AND ls.sim_account_id=b.sim_account_id
      WHERE b.winner_id=w.id ORDER BY b.enrolled_at DESC,b.id DESC LIMIT 1) history ON true
    WHERE w.id = ANY(${sql.array(candidateIds)}::uuid[]) ORDER BY w.id`;
  const byWinner = new Map(winnerRows.map((row) => [row.winner_id, row]));
  const velocity = (row: any): number => {
    const tradeable = Number(row?.trades_per_tradeable_day); const expected = Number(row?.expected_weekly_trades) / 7;
    return Number.isFinite(tradeable) && tradeable > 0 ? tradeable : Number.isFinite(expected) && expected > 0 ? expected : 0;
  };
  const candidates: Candidate[] = targetRows.flatMap((target) => target.candidate_winner_ids.map((winner_id) => {
    const row = byWinner.get(winner_id); const candidateVelocity = velocity(row);
    const historyAgeDays = row?.history_enrolled_at && row?.history_evidence_as_of
      ? Math.max(1, (Date.parse(row.history_evidence_as_of) - Date.parse(row.history_enrolled_at)) / 86_400_000) : null;
    const empirical = historyAgeDays && Number.isFinite(Number(row?.matched_trades))
      ? Math.max(0, Number(row.matched_trades) / historyAgeDays) : 0;
    const data = Boolean(row && row.base_qualified === true && row.backtest_end && row.best_session &&
      row.session_verdict_kind && row.session_grid_version !== null && row.current_session_grid_version !== null);
    return { target_id: target.target_id, winner_id, empirical_matched_velocity: empirical,
      projected_certification_days: candidateVelocity > 0 ? 20 / candidateVelocity : null,
      opportunity_rate: candidateVelocity, edge_health: row?.edge_status === 'edge_validated' ? 1 : 0,
      execution_health: historyAgeDays && empirical > 0 ? 1 : 0, near_certified_depth: 0,
      low_frequency: candidateVelocity > 0 && candidateVelocity < 1,
      legal: { data, edge: target.edge_candidate_winner_ids.includes(winner_id) && row?.edge_status === 'edge_validated',
        firm: row?.firm_available === true, instrument: row?.instrument_active === true,
        session: row?.best_session && ['GLOBEX','RTH','ASIA','LONDON'].includes(row.best_session) &&
          row?.session_verdict_kind === 'discovered' && Number(row?.session_grid_version) === Number(row?.current_session_grid_version),
        roll: row?.lookahead_clear === true && row?.roll_clear === true, stop: row?.stop_clear === true,
        enrollment: row?.unseated === true && row?.no_real_prop_link === true } };
  }));
  const candidateByTarget = new Map<string, Candidate[]>();
  for (const candidate of candidates) candidateByTarget.set(candidate.target_id, [...(candidateByTarget.get(candidate.target_id) ?? []), candidate]);
  const targets: CatalogTarget[] = targetRows.map((row) => {
    const mapped = candidateByTarget.get(row.target_id) ?? [];
    const edgeMapped = mapped.filter((candidate) => candidate.legal.edge === true);
    const usableVelocity = Math.max(0, ...edgeMapped.map((candidate) => candidate.opportunity_rate));
    const knownLow = edgeMapped.some((candidate) => candidate.low_frequency);
    const verifierFresh = seatEvidenceFresh(row.verifier_as_of, inputAsOf, maxAgeHours);
    return { target_id: row.target_id, archetype_key: row.archetype_key, fingerprint: row.fingerprint,
      candidate_supply: row.candidate_supply, edge_validated_supply: row.edge_validated_supply, lifecycle_status: row.lifecycle_status,
      catalog_blockers: row.blockers ?? [], pooled_matched: Number(row.pooled_matched ?? 0), certification_threshold: 20,
      opportunity_rate: usableVelocity, edge_health: row.candidate_supply > 0 ? edgeMapped.length / row.candidate_supply : 0,
      execution_health: verifierFresh && edgeMapped.some((candidate) => candidate.execution_health > 0) ? 1 : 0,
      near_certified_depth: Math.max(0, Number(row.verified_seats ?? 0)),
      current_lanes: exactLaneCount(row.current_lanes), occupancy_lanes: exactLaneCount(row.occupancy_lanes),
      non_bench_occupancy_lanes: exactLaneCount(row.non_bench_occupancy_lanes), low_frequency: knownLow,
      verifier_fresh: verifierFresh,
      certificate_current_exact: row.certificate_current_exact === true && verifierFresh,
      inherited_same_fingerprint: row.inherited_same_fingerprint === true };
  });
  const seatRows = await sql<any[]>`SELECT ls.id,ls.winner_id::text,ls.sim_account_id::text,ftb.firm,ct.target_id,ls.archetype_key,ct.execution_fingerprint AS fingerprint,ls.is_enabled AS enabled,
    true AS dedicated,false AS inherited_same_fingerprint,EXISTS(SELECT 1 FROM live_positions lp WHERE lp.live_strategy_id=ls.id AND lp.closed_at IS NULL) AS has_open_position,
    (av.status='archetype_verified' AND av.lifecycle_status='certified') AS certificate_current_exact,av.source_run_at::text AS verifier_as_of,
    ftb.enrolled_at::text,COALESCE(ls.matched_trades,0)::int matched_trades,
    COALESCE(ls.execution_verified_at,ls.updated_at,ftb.enrolled_at)::text AS evidence_as_of,
    ls.execution_status,ls.t0_count::int,
    COALESCE(ls.last_signal_time >= ftb.enrolled_at,false) AS signal_emitted,
    -- #1142: current gate events now supply the gate fact. Scoped to the seat's
    -- evidence epoch AND the freshness window so a stale block cannot mask a live
    -- diagnosis. The counterfactual is derived in TS from the persisted unmatched
    -- counts (expectedCounterfactualSignal) so that rule has one definition.
    EXISTS(SELECT 1 FROM live_risk_block_events rbe
      WHERE rbe.live_strategy_id=ls.id
        AND rbe.last_blocked_at >= GREATEST(ftb.enrolled_at,COALESCE(ls.execution_evidence_reset_at,ftb.enrolled_at))
        AND rbe.last_blocked_at >= ((${inputAsOf}::timestamptz - (${maxAgeHours}::numeric * interval '1 hour')) AT TIME ZONE 'UTC')
    ) AS expected_gate_blocked,
    COALESCE((SELECT count(*) FROM live_orders lo WHERE lo.live_strategy_id=ls.id),0)::int AS live_orders,
    COALESCE((SELECT sum(lo.filled_quantity) FROM live_orders lo WHERE lo.live_strategy_id=ls.id),0)::int AS broker_fills,
    COALESCE((SELECT count(*) FROM live_orders lo JOIN nt_executions ne ON ne.matched_order_id=lo.id
      WHERE lo.live_strategy_id=ls.id),0)::int AS nt_fills,
    COALESCE((SELECT count(*) FROM live_orders lo JOIN nt_executions ne ON ne.matched_order_id=lo.id
      WHERE lo.live_strategy_id=ls.id AND ne.reconciled_at IS NOT NULL AND ne.matched_position_id IS NOT NULL),0)::int AS reconciled_fills,
    COALESCE(ls.matched_trades,0)::int AS matched,
    ls.unmatched_bt::int AS unmatched_bt,ls.unmatched_live::int AS unmatched_live,ls.fail_reason
    FROM live_strategies ls JOIN winners w ON w.id=ls.winner_id JOIN forward_test_bench ftb ON ftb.winner_id=ls.winner_id AND ftb.sim_account_id=ls.sim_account_id AND ftb.status IN ('testing','graduated')
    LEFT JOIN LATERAL (SELECT t.target_id,t.execution_fingerprint FROM archetype_catalog_targets t JOIN archetype_verdicts tav
      ON tav.archetype_key=t.archetype_key AND tav.key_schema_version=t.key_schema_version AND tav.execution_fingerprint=t.execution_fingerprint AND tav.fingerprint_schema_version=t.fingerprint_schema_version
      WHERE t.snapshot_id=${snapshots[0].id} AND t.archetype_key=ls.archetype_key AND t.strategy_type_id=w.strategy_type_id AND t.instrument_id=w.instrument_id
      ORDER BY t.target_id LIMIT 1) ct ON true
    LEFT JOIN archetype_verdicts av ON av.archetype_key=ls.archetype_key AND av.execution_fingerprint=ct.execution_fingerprint
    WHERE ls.role='bench' AND ls.is_enabled=true ORDER BY ls.id`;
  const availableAccounts = await sql<{ id: string }[]>`SELECT sa.id::text AS id FROM sim_accounts sa
    WHERE sa.role='bench' AND sa.is_active=true
      AND NOT EXISTS(SELECT 1 FROM live_strategies ls WHERE ls.sim_account_id=sa.id AND ls.role='bench' AND ls.is_enabled=true)
      AND NOT EXISTS(SELECT 1 FROM forward_test_bench b WHERE b.sim_account_id=sa.id AND b.status IN ('testing','graduated'))
      AND NOT EXISTS(SELECT 1 FROM prop_farm_accounts pfa WHERE pfa.sim_account_id=sa.id AND pfa.status IN ('pa_active','funded'))
    ORDER BY sa.id`;
  const verifierTimes = targetRows.map((target) => target.verifier_as_of);
  const seatTimes = seatRows.map((seat) => seat.evidence_as_of);
  const verifierAsOf = producerAsOf(verifierTimes);
  const seatAsOf = producerAsOf(seatTimes);
  const seats: Seat[] = seatRows.map((row) => {
    const verifierFresh = seatEvidenceFresh(row.verifier_as_of, inputAsOf, maxAgeHours);
    return { ...row, certificate_current_exact: row.certificate_current_exact === true && verifierFresh,
      evidence: { execution_status: row.execution_status, t0_count: row.t0_count,
        expected_counterfactual_signal: expectedCounterfactualSignal(row.matched, row.unmatched_bt),
        signal_emitted: row.signal_emitted, expected_gate_blocked: row.expected_gate_blocked,
        live_orders: row.live_orders, broker_fills: row.broker_fills, nt_fills: row.nt_fills,
        reconciled_fills: row.reconciled_fills, matched: row.matched, unmatched_bt: row.unmatched_bt,
        unmatched_live: row.unmatched_live, reason: row.fail_reason,
        fresh: verifierFresh && seatEvidenceFresh(row.evidence_as_of, inputAsOf, maxAgeHours) } };
  });
  return { input_as_of: inputAsOf, freshness: { catalog_as_of: snapshots[0].created_at,
    persisted_catalog_hash: snapshots[0].snapshot_hash, catalog_content_hash: catalogContentHash,
    archetype_verifier_as_of: verifierAsOf, seat_evidence_as_of: seatAsOf,
    bench_refresh_degraded: benchRefreshDegraded, max_age_hours: maxAgeHours },
  targets, candidates, seats, available_account_ids: availableAccounts.map((account) => account.id) };
}
async function main(): Promise<void> {
  const mode = parseMode(); const record = process.argv.includes('--record'); const apply = process.argv.includes('--apply');
  const confirm = process.argv.includes('--confirm'); const expectedHash = option('--plan-hash');
  const rollbackKeys = options('--rollback'); const repairs = parseRepairResolutions(); const maxApply = parseMaxApply();
  const inputAsOf = option('--input-as-of'); const maxAgeHours = Number(option('--max-age-hours') ?? '26');
  const benchRefreshDegraded = process.argv.includes('--bench-refresh-degraded');
  const suppliedCatalogContentHash = option('--catalog-content-hash');
  const catalogContentHash = suppliedCatalogContentHash && /^sha256:[a-f0-9]{64}$/.test(suppliedCatalogContentHash)
    ? suppliedCatalogContentHash : null;
  const planIdOption = option('--plan-id');
  if (!rollbackKeys.length && !inputAsOf) throw new Error('--input-as-of is required for a deterministic plan');
  // Missing or malformed verification deliberately builds a catalog_stale plan
  // instead of treating a present persisted snapshot as fresh.
  if (!Number.isFinite(maxAgeHours) || maxAgeHours < 0) throw new Error('--max-age-hours must be non-negative');
  if (apply && rollbackKeys.length) throw new Error('--rollback is mutually exclusive with --apply');
  if (rollbackKeys.length && record) throw new Error('--rollback requires record-less operation against an existing plan');
  const existingPlanId = planIdOption === undefined ? null : Number(planIdOption);
  if (rollbackKeys.length && (!Number.isInteger(existingPlanId) || existingPlanId === null || existingPlanId <= 0)) {
    throw new Error('--rollback requires --plan-id <id>');
  }
  if (apply && (!record || !confirm || !expectedHash)) throw new Error('--apply requires --record --confirm --plan-hash');
  if (apply && mode === 'observe') throw new Error('--apply requires --mode bounded_write|campaign');
  const url = process.env.DATABASE_URL; if (!url) throw new Error('DATABASE_URL is required');
  const sql = postgres(url, { max: 1 });
  let controllerLease: CampaignControllerRunLease | null = null;
  try {
    if (rollbackKeys.length) {
      let rollbackTx: postgres.TransactionSql | null = null;
      const outcomes = await rollbackCampaignActions(
        rollbackKeys,
        async (operation) => sql.begin(async (tx) => {
          rollbackTx = tx;
          return operation();
        }),
        async (key) => {
          if (!rollbackTx) throw new Error('rollback transaction unavailable');
          return rollbackTx<RollbackOutcome[]>`SELECT * FROM rollback_evidence_velocity_action(${existingPlanId!},${key})`;
        },
      );
      process.stdout.write(JSON.stringify({ plan_id: existingPlanId, outcomes }, null, 2) + '\n');
      return;
    }
    // #1240: a write run acquires its database lease BEFORE reading the registry.
    // Activation pauses then either precede this run or wait/refuse while it is live;
    // they cannot slip between the stage check and the first applied action.
    if (apply) controllerLease = await acquireCampaignControllerRun(
      sql, mode, `evidence_velocity_allocator:${inputAsOf}:${randomUUID()}`,
    );
    // The rollback path above is deliberately NOT gated — reducing authority and
    // reversing applied actions must remain possible after a stage is disarmed.
    assertPlannerModeActivated(await loadActivationStates(sql), mode);
    const plan = buildPlan(await loadInput(sql, inputAsOf!, maxAgeHours, catalogContentHash, benchRefreshDegraded)); const hash = planHash(plan);
    // #1099: degrading a divergent target keeps the read-only plan flowing, but a
    // ledger whose two occupancy derivations disagree must never be written against.
    if (apply) {
      const divergent = plan.target_allocations.filter((allocation) => allocation.blockers.includes('lane_ledger_divergence'));
      if (divergent.length) {
        throw new Error(`refusing to apply: lane ledger divergence on ${divergent.length} target(s), first ${divergent[0]!.target_id}`);
      }
    }
    if (apply && expectedHash !== hash) throw new Error('--plan-hash does not match generated plan');
    let planId: number | null = null;
    if (record) planId = await sql.begin((tx) => persistEvidenceVelocityPlan(tx, hash, mode, plan));
    if (apply && planId !== null) await controllerLease!.bindPlan(planId);
    const outcomes: CampaignOutcome[] = [];
    if (apply && planId !== null) outcomes.push(...await applyCampaignActions(
      plan.actions,
      async (operation) => sql.begin(async (tx) => operation({
        release: async (action) => tx<{ applied: boolean; detail: string }[]>`SELECT * FROM apply_evidence_velocity_release(${planId!},${action.key})`,
        replace: async (action) => {
          if (action.disposition !== 'replace_candidate' || !('candidate_winner_id' in action)) {
            throw new Error(`replace_candidate ${action.key} missing replacement inputs`);
          }
          const replacement = action as ReplacementAction;
          if (!replacement.candidate_winner_id || !replacement.target_id || !Number.isInteger(replacement.sim_account_id)) {
            throw new Error(`replace_candidate ${action.key} missing replacement inputs`);
          }
          return tx<{ applied: boolean; detail: string }[]>`SELECT * FROM apply_evidence_velocity_replacement(${planId!},${action.key},${replacement.candidate_winner_id}::uuid,${replacement.target_id},${replacement.sim_account_id})`;
        },
        repair: async (action, resolution) => {
          if (!action.fingerprint) throw new Error(`repair ${action.key} missing execution fingerprint`);
          const results = await tx<{ recorded: boolean; detail: string }[]>`SELECT * FROM record_evidence_velocity_repair_cycle(${planId!},${action.live_strategy_id},${action.fingerprint},${action.classification},${resolution.outcome},${resolution.issue_reference})`;
          return results.map((result) => ({ applied: result.recorded, recorded: result.recorded, detail: result.detail }));
        },
      })),
      { mode, repairs, maxApply, fresh: plan.freshness.fresh },
    ));
    process.stdout.write(JSON.stringify({ plan_id: planId, plan_hash: hash, plan, outcomes }, null, 2) + '\n');
  } finally {
    try { if (controllerLease) await controllerLease.release(); }
    finally { await sql.end({ timeout: 5 }); }
  }
}
if (import.meta.main) main().catch((error: Error) => { console.error(`evidence_velocity_allocator: ${error.message}`); process.exit(1); });
