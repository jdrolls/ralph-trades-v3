import { describe, expect, test } from 'bun:test';
import { allocateTargets, applySelectedCertifiedReleases, buildPlan, classifyEvidence, classifySeat, planHash, type Action, type Candidate, type CatalogTarget, type ExecutionEvidence, type PlannerInput, type ReleaseTransaction, type Seat } from '../evidence_velocity_allocator.ts';

const asOf = '2026-07-17T12:00:00.000Z';
const evidence: ExecutionEvidence = { expected_counterfactual_signal: true, signal_emitted: true, expected_gate_blocked: false, live_orders: 1, broker_fills: 1, nt_fills: 1, reconciled_fills: 1, matched: 1, unmatched_bt: 0, unmatched_live: 0, reason: null, fresh: true };
const seat: Seat = { id: 1, winner_id: '00000000-0000-0000-0000-000000000001', sim_account_id: 'a1', target_id: 't1', archetype_key: 'NQ|x', fingerprint: 'fp1', enabled: true, has_open_position: false, certificate_current_exact: false, enrolled_at: '2026-07-10T00:00:00.000Z', matched_trades: 1, evidence };
function target(id: string, extra: Partial<CatalogTarget> = {}): CatalogTarget { return { target_id: id, archetype_key: `key-${id}`, fingerprint: `fp-${id}`, candidate_supply: 4, edge_validated_supply: 4, lifecycle_status: 'candidate_backed', catalog_blockers: [], pooled_matched: 10, certification_threshold: 20, opportunity_rate: 1, edge_health: 1, execution_health: 1, near_certified_depth: 0, current_lanes: 0, low_frequency: false, certificate_current_exact: false, inherited_same_fingerprint: false, ...extra }; }
function candidate(targetId: string, n: number, extra: Partial<Candidate> = {}): Candidate { return { target_id: targetId, winner_id: `winner-${targetId}-${n}`, sim_account_id: `account-${targetId}-${n}`, empirical_matched_velocity: n, projected_certification_days: 10 - n, opportunity_rate: 1, edge_health: 1, execution_health: 1, near_certified_depth: 0, low_frequency: false, legal: { firm: true, instrument: true, session: true, roll: true, stop: true, enrollment: true }, ...extra }; }
function input(extra: Partial<PlannerInput> = {}): PlannerInput { return { input_as_of: asOf, freshness: { catalog_as_of: asOf, archetype_verifier_as_of: asOf, seat_evidence_as_of: asOf, max_age_hours: 26 }, targets: [target('t1')], candidates: [1, 2, 3, 4].map((n) => candidate('t1', n)), seats: [seat], available_capacity: 4, ...extra }; }

describe('#1099 evidence velocity planner', () => {
  test('classifies every evidence boundary exactly and never treats degraded evidence as healthy', () => {
    const cases: Array<[string, Partial<ExecutionEvidence>]> = [
      ['no_counterfactual_signal', { expected_counterfactual_signal: false }], ['signal_not_emitted', { signal_emitted: false }], ['expected_gate_block', { expected_gate_blocked: true }], ['order_not_sent', { live_orders: 0 }], ['broker_not_filled', { broker_fills: 0 }], ['fill_not_reconciled', { nt_fills: 0 }], ['fidelity_failed', { unmatched_live: 1 }], ['healthy_accruing', {}], ['blocked_data', { fresh: false }], ['unknown_degraded', { matched: null }],
    ];
    for (const [classification, patch] of cases) expect(classifyEvidence({ ...evidence, ...patch })).toBe(classification);
    expect(classifyEvidence(evidence, true)).toBe('certified');
    expect(classifyEvidence({ ...evidence, matched: null, nt_fills: null }, true)).toBe('certified');
    expect(classifyEvidence({ ...evidence, matched: null, nt_fills: null })).toBe('unknown_degraded');
  });
  test('rolls back the complete selected release set when a later action refuses', async () => {
    const released = new Set<number>();
    const actions: Action[] = [
      { key: 'release-1', disposition: 'release_certified', classification: 'certified', live_strategy_id: 1, winner_id: seat.winner_id, fingerprint: 'fp-1', reason: 'certified', projected_days: null },
      { key: 'release-2', disposition: 'release_certified', classification: 'certified', live_strategy_id: 2, winner_id: '00000000-0000-0000-0000-000000000002', fingerprint: 'fp-2', reason: 'certified', projected_days: null },
    ];
    const transaction: ReleaseTransaction = async (operation) => {
      const before = new Set(released);
      try {
        return await operation(async (action) => {
          if (action.live_strategy_id === 2) return [{ applied: false, detail: 'refused: daily seat-change cap' }];
          released.add(action.live_strategy_id);
          return [{ applied: true, detail: 'released' }];
        });
      } catch (error) {
        released.clear(); for (const id of before) released.add(id);
        throw error;
      }
    };
    await expect(applySelectedCertifiedReleases(actions, transaction)).rejects.toThrow('release release-2 not applied');
    expect(released).toEqual(new Set());
  });
  test('accepts only explicit already-applied idempotency as a non-applied release outcome', async () => {
    const action: Action = { key: 'release-idempotent', disposition: 'release_certified', classification: 'certified', live_strategy_id: 1, winner_id: seat.winner_id, fingerprint: 'fp-1', reason: 'certified', projected_days: null };
    const outcomes = await applySelectedCertifiedReleases([action], async (operation) => operation(async () => [{ applied: false, detail: 'idempotent: already applied' }]));
    expect(outcomes).toEqual([{ applied: false, detail: 'idempotent: already applied' }]);
  });
  test('emits all catalog targets and exactly four lanes per target', () => {
    const plan = buildPlan(input({ targets: [target('a'), target('b')], candidates: [1,2,3,4].flatMap((n) => [candidate('a', n), candidate('b', n)]), available_capacity: 8 }));
    expect(plan.target_allocations.map((item) => item.target_id)).toEqual(['a', 'b']);
    expect(plan.target_allocations.every((item) => item.lanes.length === 4)).toBe(true);
  });
  test('four lanes use distinct winners and simulation accounts', () => {
    const lanes = allocateTargets(input())[0].lanes.filter((lane) => lane.winner_id);
    expect(new Set(lanes.map((lane) => lane.winner_id)).size).toBe(4);
    expect(new Set(lanes.map((lane) => lane.sim_account_id)).size).toBe(4);
  });
  test('makes supply, capacity, legality, and no-valid-candidate blockers explicit', () => {
    expect(allocateTargets(input({ candidates: [], targets: [target('t1', { candidate_supply: 0 })], available_capacity: 4 }))[0].blockers).toContain('candidate_supply');
    expect(allocateTargets(input({ available_capacity: 0 }))[0].blockers).toContain('capacity');
    expect(allocateTargets(input({ candidates: [candidate('t1', 1, { legal: { firm: false } })] }))[0].blockers).toContain('firm_legality');
    expect(allocateTargets(input({ candidates: [], targets: [target('t1', { candidate_supply: 2 })] }))[0].blockers).toContain('zero_valid_candidate');
  });
  test('plan and hash are deterministic for an explicit input_as_of', () => {
    const one = buildPlan(input()); const two = buildPlan(input()); expect(two).toEqual(one); expect(planHash(two)).toBe(planHash(one));
  });
  test('breadth gets first lanes before depth', () => {
    const lanes = allocateTargets(input({ targets: [target('a'), target('b')], candidates: [1,2,3,4].flatMap((n) => [candidate('a', n), candidate('b', n)]), available_capacity: 2 }));
    expect(lanes.map((item) => item.lanes.filter((lane) => lane.winner_id).length)).toEqual([1, 1]);
  });
  test('reserves around 25 percent of scarce first-lane capacity for low-frequency targets', () => {
    const targets = ['a', 'b', 'c', 'd'].map((id, index) => target(id, { low_frequency: index === 3, opportunity_rate: index === 3 ? 0 : 10 }));
    const candidates = targets.flatMap((item) => [candidate(item.target_id, 1)]);
    const allocations = allocateTargets(input({ targets, candidates, available_capacity: 4 }));
    expect(allocations.find((item) => item.target_id === 'd')!.lanes[0].winner_id).not.toBeNull();
  });
  test('priority prefers near certification then opportunity with stable ties', () => {
    const high = target('high', { pooled_matched: 19, opportunity_rate: 1 }); const low = target('low', { pooled_matched: 0, opportunity_rate: 2 });
    const allocations = allocateTargets(input({ targets: [low, high], candidates: [candidate('low', 1), candidate('high', 1)], available_capacity: 1 }));
    expect(allocations.find((item) => item.target_id === 'high')!.lanes[0].winner_id).not.toBeNull();
  });
  test('caps only mutating seat dispositions at ten', () => {
    const seats = Array.from({ length: 11 }, (_, index) => ({ ...seat, id: index + 1, winner_id: `00000000-0000-0000-0000-${String(index + 1).padStart(12, '0')}`, certificate_current_exact: true }));
    expect(buildPlan(input({ seats, max_changes: 10 })).summary).toMatchObject({ release_certified: 10, blocked: 1 });
  });
  test('releases an exact certified dedicated seat but never allocates inherited fingerprint coverage', () => {
    expect(classifySeat({ ...seat, certificate_current_exact: true }, asOf)).toMatchObject({ disposition: 'release_certified', classification: 'certified' });
    const allocation = allocateTargets(input({ targets: [target('t1', { inherited_same_fingerprint: true })] }))[0];
    expect(allocation.lanes.every((lane) => lane.winner_id === null)).toBe(true); expect(allocation.blockers).toContain('inherited_same_fingerprint');
  });
  test('stale catalog, verifier, or seat evidence blocks writes and records blocked data', () => {
    const plan = buildPlan(input({ freshness: { catalog_as_of: '2026-07-15T00:00:00Z', archetype_verifier_as_of: asOf, seat_evidence_as_of: asOf, max_age_hours: 1 } }));
    expect(plan.freshness.fresh).toBe(false); expect(plan.actions[0]).toMatchObject({ classification: 'blocked_data', disposition: 'blocked' }); expect(plan.target_allocations[0].blockers).toContain('blocked_data');
  });
});
