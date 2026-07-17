/** #1099 deterministic, observe-first evidence-velocity planner.
 *
 * The planner is deliberately pure. The CLI reads data and, when asked to
 * record, persists the immutable plan body plus its seat actions. The migration
 * installs narrow release, replacement, repair-ledger, audit, and rollback
 * functions; the CLI intentionally dispatches certified release only until the
 * catalog read model exposes exact candidate-to-target identity for bounded
 * replacement activation.
 */
import postgres from 'postgres';

export const SEAT_CLASSIFICATIONS = [
  'no_counterfactual_signal', 'signal_not_emitted', 'expected_gate_block',
  'order_not_sent', 'broker_not_filled', 'fill_not_reconciled', 'fidelity_failed',
  'healthy_accruing', 'certified', 'blocked_data', 'unknown_degraded',
] as const;
export type SeatClassification = typeof SEAT_CLASSIFICATIONS[number];
export type Disposition = 'keep' | 'repair' | 'replace_candidate' | 'release_certified' | 'blocked';
export type PlannerMode = 'observe' | 'bounded_write' | 'campaign';
export type Blocker = 'candidate_supply' | 'capacity' | 'firm_legality' | 'instrument_legality' |
  'session_legality' | 'roll_legality' | 'stop_legality' | 'enrollment_legality' |
  'zero_valid_candidate' | 'inherited_same_fingerprint' | 'certified_exact' | 'blocked_data';

export type FreshnessInput = {
  catalog_as_of: string | null;
  archetype_verifier_as_of: string | null;
  seat_evidence_as_of: string | null;
  max_age_hours: number;
};
export type Freshness = { fresh: boolean; blockers: string[] };
export type ExecutionEvidence = {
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
  sim_account_id: string;
  empirical_matched_velocity: number;
  projected_certification_days: number | null;
  opportunity_rate: number;
  edge_health: number;
  execution_health: number;
  near_certified_depth: number;
  current_lanes: number;
  low_frequency: boolean;
  legal: Partial<Record<'firm' | 'instrument' | 'session' | 'roll' | 'stop' | 'enrollment', boolean>>;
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
  low_frequency: boolean;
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
export type Action = {
  key: string;
  disposition: Disposition;
  classification: SeatClassification;
  live_strategy_id: number;
  winner_id: string;
  fingerprint: string | null;
  reason: string;
  projected_days: number | null;
};
export type PlannerInput = {
  input_as_of: string;
  freshness: FreshnessInput;
  targets: CatalogTarget[];
  candidates: Candidate[];
  seats: Seat[];
  available_capacity: number;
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

const HOUR_MS = 3_600_000;
const legalBlockers: Array<[keyof Candidate['legal'], Blocker]> = [
  ['firm', 'firm_legality'], ['instrument', 'instrument_legality'], ['session', 'session_legality'],
  ['roll', 'roll_legality'], ['stop', 'stop_legality'], ['enrollment', 'enrollment_legality'],
];

function ageHours(value: string | null, asOf: string): number | null {
  if (!value || Number.isNaN(Date.parse(value)) || Number.isNaN(Date.parse(asOf))) return null;
  return Math.max(0, (Date.parse(asOf) - Date.parse(value)) / HOUR_MS);
}

export function assessFreshness(input: FreshnessInput, inputAsOf: string): Freshness {
  const blockers: string[] = [];
  for (const [name, timestamp] of Object.entries({
    catalog: input.catalog_as_of, archetype_verifier: input.archetype_verifier_as_of,
    seat_evidence: input.seat_evidence_as_of,
  })) {
    const age = ageHours(timestamp, inputAsOf);
    if (age === null || age > input.max_age_hours) blockers.push(`${name}_stale`);
  }
  return { fresh: blockers.length === 0, blockers };
}

/** The classification is a total, ordered partition: it never infers health. */
export function classifyEvidence(evidence: ExecutionEvidence, certified = false): SeatClassification {
  if (!evidence.fresh) return 'blocked_data';
  // Certification is an exact, fresh verifier fact.  It must not be obscured by
  // optional/incomplete pipeline evidence that is otherwise fail-closed.
  if (certified) return 'certified';
  const required = [evidence.expected_counterfactual_signal, evidence.signal_emitted,
    evidence.expected_gate_blocked, evidence.live_orders, evidence.broker_fills, evidence.nt_fills,
    evidence.reconciled_fills, evidence.matched, evidence.unmatched_bt, evidence.unmatched_live];
  if (required.some((value) => value === null)) return 'unknown_degraded';
  if (!evidence.expected_counterfactual_signal) return 'no_counterfactual_signal';
  if (!evidence.signal_emitted) return 'signal_not_emitted';
  if (evidence.expected_gate_blocked) return 'expected_gate_block';
  if (evidence.live_orders === 0) return 'order_not_sent';
  if (evidence.broker_fills === 0) return 'broker_not_filled';
  if (evidence.nt_fills === 0 || evidence.reconciled_fills === 0) return 'fill_not_reconciled';
  if (evidence.unmatched_bt > 0 || evidence.unmatched_live > 0 || /fidelity|mismatch|t0/i.test(evidence.reason ?? '')) return 'fidelity_failed';
  if (evidence.matched > 0) return 'healthy_accruing';
  return 'unknown_degraded';
}

export function classifySeat(seat: Seat, inputAsOf: string, fresh = true): Action {
  const evidence = { ...seat.evidence, fresh: seat.evidence.fresh && fresh };
  const classification = classifyEvidence(evidence, seat.certificate_current_exact);
  const elapsedDays = Math.max(1, (Date.parse(inputAsOf) - Date.parse(seat.enrolled_at)) / 86_400_000);
  const velocity = seat.matched_trades / elapsedDays;
  const projected = velocity > 0 ? Math.max(0, (20 - seat.matched_trades) / velocity) : null;
  let disposition: Disposition = 'keep';
  let reason = classification;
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
    Math.max(0, 4 - target.current_lanes) * 5;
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
    a.winner_id.localeCompare(b.winner_id) || a.sim_account_id.localeCompare(b.sim_account_id);
}
function compareTargets(a: CatalogTarget, b: CatalogTarget, candidates: Map<string, Candidate[]>): number {
  return targetPriority(b, candidates.get(b.target_id)) - targetPriority(a, candidates.get(a.target_id)) ||
    a.archetype_key.localeCompare(b.archetype_key) || a.target_id.localeCompare(b.target_id);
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
  const usedWinners = new Set<string>(); const usedAccounts = new Set<string>();
  let capacity = Math.max(0, input.available_capacity);
  const ranked = [...input.targets].sort((a, b) => compareTargets(a, b, byTarget));
  const low = ranked.filter((target) => target.low_frequency);
  // A deterministic 25%-ish visibility reservation, then merit order.  This
  // only chooses which target receives a scarce first lane; it never bypasses legality.
  const quota = Math.min(low.length, Math.ceil(Math.min(capacity, ranked.length) * 0.25));
  const firstPass = [...low.slice(0, quota), ...ranked.filter((target) => !low.slice(0, quota).includes(target))];
  for (let lane = 1; lane <= 4; lane++) {
    const order = lane === 1 ? firstPass : ranked;
    for (const target of order) {
      const allocation = allocations.get(target.target_id)!;
      if (target.certificate_current_exact || target.inherited_same_fingerprint) {
        if (lane === 1) allocation.blockers.push(target.inherited_same_fingerprint ? 'inherited_same_fingerprint' : 'certified_exact');
        continue;
      }
      const candidates = (byTarget.get(target.target_id) ?? []).filter((candidate) =>
        !usedWinners.has(candidate.winner_id) && !usedAccounts.has(candidate.sim_account_id));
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
      if (capacity === 0) { if (lane === 1) allocation.blockers.push('capacity'); continue; }
      const chosen = legal[0];
      allocation.lanes.push({ lane, winner_id: chosen.winner_id, sim_account_id: chosen.sim_account_id, blocker: null, reason: 'selected' });
      usedWinners.add(chosen.winner_id); usedAccounts.add(chosen.sim_account_id); capacity--;
    }
  }
  for (const target of input.targets) {
    const allocation = allocations.get(target.target_id)!;
    for (const blocker of target.catalog_blockers) {
      const mapped = blocker === 'capacity' ? 'capacity' : blocker === 'candidate_supply' || blocker === 'no_supply' ? 'candidate_supply' : null;
      if (mapped && !allocation.blockers.includes(mapped)) allocation.blockers.push(mapped);
    }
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
  const actions = input.seats.filter((seat) => seat.enabled).sort((a, b) => a.id - b.id)
    .map((seat) => classifySeat(seat, input.input_as_of, freshness.fresh));
  let changes = 0;
  for (const action of actions) if (['release_certified', 'replace_candidate'].includes(action.disposition)) {
    changes++;
    if (changes > cap) { action.disposition = 'blocked'; action.reason = 'change_cap'; action.key = `blocked:${action.live_strategy_id}:${action.winner_id}:${action.fingerprint ?? 'none'}`; }
  }
  const summary = Object.fromEntries((['keep', 'repair', 'replace_candidate', 'release_certified', 'blocked'] as Disposition[])
    .map((disposition) => [disposition, actions.filter((action) => action.disposition === disposition).length])) as Record<Disposition, number>;
  return { schema_version: 'evidence-velocity-plan/v2', input_as_of: input.input_as_of, freshness, max_changes: cap,
    target_allocations: allocateTargets(input, freshness), actions, summary };
}

/** Stable JSON has no wall-clock fields; callers must supply input_as_of. */
export function planHash(plan: EvidenceVelocityPlan): string {
  const hasher = new Bun.CryptoHasher('sha256'); hasher.update(JSON.stringify(plan)); return hasher.digest('hex');
}

export type ApplyOutcome = { applied: boolean; detail: string };
export type ReleaseDispatcher = (action: Action) => Promise<ApplyOutcome[]>;
export type ReleaseTransaction = (operation: (dispatch: ReleaseDispatcher) => Promise<ApplyOutcome[]>) => Promise<ApplyOutcome[]>;

/**
 * Apply the complete selected release set as one all-or-nothing transaction.
 * A database function may report only an exact idempotent retry as non-applied;
 * stale, deferred, cap, and refusal outcomes abort the enclosing transaction.
 */
export async function applySelectedCertifiedReleases(
  actions: readonly Action[], transaction: ReleaseTransaction,
): Promise<ApplyOutcome[]> {
  const selected = actions.filter((action) => action.disposition === 'release_certified');
  return transaction(async (dispatch) => {
    const outcomes: ApplyOutcome[] = [];
    for (const action of selected) {
      const results = await dispatch(action);
      if (results.length === 0) throw new Error(`release ${action.key} returned no outcome`);
      for (const outcome of results) {
        if (!outcome.applied && outcome.detail !== 'idempotent: already applied') {
          throw new Error(`release ${action.key} not applied: ${outcome.detail}`);
        }
        outcomes.push(outcome);
      }
    }
    return outcomes;
  });
}

function option(name: string): string | undefined {
  const inline = process.argv.find((argument) => argument.startsWith(`${name}=`));
  if (inline) return inline.slice(name.length + 1);
  const index = process.argv.indexOf(name); return index >= 0 ? process.argv[index + 1] : undefined;
}
function parseMode(): PlannerMode {
  const mode = option('--mode') ?? 'observe';
  if (!['observe', 'bounded_write', 'campaign'].includes(mode)) throw new Error('--mode must be observe|bounded_write|campaign');
  return mode as PlannerMode;
}
async function loadInput(sql: postgres.Sql, inputAsOf: string, maxAgeHours: number): Promise<PlannerInput> {
  const snapshots = await sql<{ id: number; created_at: string }[]>`SELECT id,created_at::text FROM archetype_catalog_snapshots WHERE is_current=true ORDER BY id`;
  if (snapshots.length !== 1) throw new Error(`expected exactly one current catalog snapshot, found ${snapshots.length}`);
  const targets = await sql<any[]>`SELECT t.target_id,t.archetype_key,t.execution_fingerprint AS fingerprint,t.candidate_supply,t.edge_validated_supply,t.lifecycle_status,t.blockers,t.lane::int AS current_lanes,
    COALESCE(av.pooled_matched,0)::int pooled_matched,20::int certification_threshold,0::float opportunity_rate,1::float edge_health,1::float execution_health,0::int near_certified_depth,
    false AS low_frequency,(av.status='archetype_verified' AND av.lifecycle_status='certified') AS certificate_current_exact,
    (t.lifecycle_status='inherited') AS inherited_same_fingerprint,av.source_run_at::text AS verifier_as_of
    FROM archetype_catalog_targets t LEFT JOIN archetype_verdicts av ON av.archetype_key=t.archetype_key
      AND av.key_schema_version=t.key_schema_version AND av.execution_fingerprint=t.execution_fingerprint
      AND av.fingerprint_schema_version=t.fingerprint_schema_version
    WHERE t.snapshot_id=${snapshots[0].id} ORDER BY t.target_id`;
  const seatRows = await sql<any[]>`SELECT ls.id,ls.winner_id::text,ls.sim_account_id::text,NULL::text AS target_id,ls.archetype_key,av.execution_fingerprint AS fingerprint,ls.is_enabled AS enabled,
    true AS dedicated,false AS inherited_same_fingerprint,EXISTS(SELECT 1 FROM live_positions lp WHERE lp.live_strategy_id=ls.id AND lp.closed_at IS NULL) AS has_open_position,
    (av.status='archetype_verified' AND av.lifecycle_status='certified') AS certificate_current_exact,ftb.enrolled_at::text,COALESCE(ls.matched_trades,0)::int matched_trades,
    COALESCE(ls.execution_verified_at,ls.updated_at,ftb.enrolled_at)::text AS evidence_as_of,
    NULL::boolean AS expected_counterfactual_signal,NULL::boolean AS signal_emitted,NULL::boolean AS expected_gate_blocked,
    COALESCE((SELECT count(*) FROM live_orders lo WHERE lo.live_strategy_id=ls.id),0)::int AS live_orders,
    COALESCE((SELECT sum(lo.filled_quantity) FROM live_orders lo WHERE lo.live_strategy_id=ls.id),0)::int AS broker_fills,
    NULL::int AS nt_fills,NULL::int AS reconciled_fills,COALESCE(ls.matched_trades,0)::int AS matched,
    NULL::int AS unmatched_bt,NULL::int AS unmatched_live,ls.fail_reason
    FROM live_strategies ls JOIN forward_test_bench ftb ON ftb.winner_id=ls.winner_id AND ftb.sim_account_id=ls.sim_account_id AND ftb.status IN ('testing','graduated')
    LEFT JOIN archetype_verdicts av ON av.archetype_key=ls.archetype_key WHERE ls.role='bench' AND ls.is_enabled=true ORDER BY ls.id`;
  const verifierTimes = targets.map((target) => target.verifier_as_of);
  const seatTimes = seatRows.map((seat) => seat.evidence_as_of);
  const verifierAsOf = verifierTimes.some((value) => !value) ? null : [...verifierTimes].sort()[0] ?? null;
  const seatAsOf = seatTimes.some((value) => !value) ? null : [...seatTimes].sort()[0] ?? null;
  const seats: Seat[] = seatRows.map((row) => ({ ...row, evidence: { expected_counterfactual_signal: row.expected_counterfactual_signal, signal_emitted: row.signal_emitted, expected_gate_blocked: row.expected_gate_blocked, live_orders: row.live_orders, broker_fills: row.broker_fills, nt_fills: row.nt_fills, reconciled_fills: row.reconciled_fills, matched: row.matched, unmatched_bt: row.unmatched_bt, unmatched_live: row.unmatched_live, reason: row.fail_reason, fresh: true } }));
  return { input_as_of: inputAsOf, freshness: { catalog_as_of: snapshots[0].created_at, archetype_verifier_as_of: verifierAsOf, seat_evidence_as_of: seatAsOf, max_age_hours: maxAgeHours }, targets: targets.map((row) => ({ ...row, catalog_blockers: row.blockers ?? [] })), candidates: [], seats, available_capacity: 0 };
}
async function main(): Promise<void> {
  const mode = parseMode(); const record = process.argv.includes('--record'); const apply = process.argv.includes('--apply');
  const confirm = process.argv.includes('--confirm'); const expectedHash = option('--plan-hash');
  const inputAsOf = option('--input-as-of'); const maxAgeHours = Number(option('--max-age-hours') ?? '26');
  if (!inputAsOf) throw new Error('--input-as-of is required for a deterministic plan');
  if (!Number.isFinite(maxAgeHours) || maxAgeHours < 0) throw new Error('--max-age-hours must be non-negative');
  if (apply && (!record || !confirm || !expectedHash)) throw new Error('--apply requires --record --confirm --plan-hash');
  if (apply && mode === 'observe') throw new Error('--apply requires --mode bounded_write|campaign');
  const url = process.env.DATABASE_URL; if (!url) throw new Error('DATABASE_URL is required');
  const sql = postgres(url, { max: 1 });
  try {
    const plan = buildPlan(await loadInput(sql, inputAsOf, maxAgeHours)); const hash = planHash(plan);
    if (apply && expectedHash !== hash) throw new Error('--plan-hash does not match generated plan');
    let planId: number | null = null;
    if (record) await sql.begin(async (tx) => {
      const inserted = await tx<{ id: number }[]>`INSERT INTO evidence_velocity_plans(plan_hash,mode,input_as_of,body) VALUES (${hash},${mode},${plan.input_as_of},${JSON.stringify(plan)}::jsonb) ON CONFLICT(plan_hash) DO NOTHING RETURNING id`;
      const existing = inserted.length ? inserted : await tx<{ id: number }[]>`SELECT id FROM evidence_velocity_plans WHERE plan_hash=${hash}`;
      if (existing.length !== 1) throw new Error(`unable to resolve immutable plan ${hash}`);
      planId = existing[0].id;
      for (const action of plan.actions) await tx`INSERT INTO evidence_velocity_actions(plan_id,action_key,disposition,live_strategy_id,winner_id,fingerprint,payload) VALUES (${planId},${action.key},${action.disposition},${action.live_strategy_id},${action.winner_id}::uuid,${action.fingerprint},${JSON.stringify(action)}::jsonb) ON CONFLICT(plan_id,action_key) DO NOTHING`;
    });
    const outcomes: ApplyOutcome[] = [];
    if (apply && planId !== null && plan.freshness.fresh) outcomes.push(...await applySelectedCertifiedReleases(
      plan.actions,
      async (operation) => sql.begin(async (tx) => operation(async (action) =>
        tx<ApplyOutcome[]>`SELECT * FROM apply_evidence_velocity_release(${planId!},${action.key})`)),
    ));
    process.stdout.write(JSON.stringify({ plan_id: planId, plan_hash: hash, plan, outcomes }, null, 2) + '\n');
  } finally { await sql.end({ timeout: 5 }); }
}
if (import.meta.main) main().catch((error: Error) => { console.error(`evidence_velocity_allocator: ${error.message}`); process.exit(1); });
