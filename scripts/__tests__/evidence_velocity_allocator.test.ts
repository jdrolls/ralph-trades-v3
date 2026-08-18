import { describe, expect, test } from 'bun:test';
import { allocateTargets, applyCampaignActions, applySelectedCertifiedReleases, assessFreshness, buildPlan, classifyEvidence, classifySeat, exactLaneCount, expectedCounterfactualSignal, laneLedgerDivergence, persistEvidenceVelocityPlan, planHash, producerAsOf, rollbackCampaignActions, seatEvidenceFresh, validateExactTargets, type Action, type CampaignDispatchers, type Candidate, type CatalogTarget, type ExecutionEvidence, type PlannerInput, type ReleaseTransaction, type Seat, type SeatClassification } from '../evidence_velocity_allocator.ts';

const asOf = '2026-07-17T12:00:00.000Z';
const evidence: ExecutionEvidence = { execution_status: 'execution_verified', t0_count: 0, expected_counterfactual_signal: true, signal_emitted: true, expected_gate_blocked: false, live_orders: 1, broker_fills: 1, nt_fills: 1, reconciled_fills: 1, matched: 1, unmatched_bt: 0, unmatched_live: 0, reason: null, fresh: true };
const seat: Seat = { id: 1, winner_id: '00000000-0000-0000-0000-000000000001', sim_account_id: 'a1', target_id: 't1', archetype_key: 'NQ|x', fingerprint: 'fp1', enabled: true, has_open_position: false, certificate_current_exact: false, enrolled_at: '2026-07-10T00:00:00.000Z', matched_trades: 1, evidence };
function target(id: string, extra: Partial<CatalogTarget> = {}): CatalogTarget { return { target_id: id, archetype_key: `key-${id}`, fingerprint: `fp-${id}`, candidate_supply: 4, edge_validated_supply: 4, lifecycle_status: 'candidate_backed', catalog_blockers: [], pooled_matched: 10, certification_threshold: 20, opportunity_rate: 1, edge_health: 1, execution_health: 1, near_certified_depth: 0, current_lanes: 0, low_frequency: false, verifier_fresh: true, certificate_current_exact: false, inherited_same_fingerprint: false,
  // #1555: a healthy target has no un-enrolled bench row, so occupancy mirrors the
  // enrolled lane count unless a case sets it explicitly to model an orphan.
  occupancy_lanes: extra.occupancy_lanes ?? extra.current_lanes ?? 0,
  non_bench_occupancy_lanes: extra.non_bench_occupancy_lanes ?? 0, ...extra }; }
function candidate(targetId: string, n: number, extra: Partial<Candidate> = {}): Candidate { return { target_id: targetId, winner_id: `winner-${targetId}-${n}`, empirical_matched_velocity: n, projected_certification_days: 10 - n, opportunity_rate: 1, edge_health: 1, execution_health: 1, near_certified_depth: 0, low_frequency: false, legal: { data: true, edge: true, firm: true, instrument: true, session: true, roll: true, stop: true, enrollment: true }, ...extra }; }
function accounts(n = 4): string[] { return Array.from({ length: n }, (_, i) => `account-${i + 1}`); }
function currentSeats(n: number): Seat[] {
  return Array.from({ length: n }, (_, i) => ({
    ...seat,
    id: i + 1,
    winner_id: `current-winner-${i + 1}`,
    sim_account_id: `current-account-${i + 1}`,
    target_id: 't1',
  }));
}
const catalogHash = `sha256:${'a'.repeat(64)}`;
function input(extra: Partial<PlannerInput> = {}): PlannerInput { return { input_as_of: asOf, freshness: { catalog_as_of: asOf, persisted_catalog_hash: catalogHash, catalog_content_hash: catalogHash, archetype_verifier_as_of: asOf, seat_evidence_as_of: asOf, bench_refresh_degraded: false, max_age_hours: 26 }, targets: [target('t1')], candidates: [1, 2, 3, 4].map((n) => candidate('t1', n)), seats: [], available_account_ids: accounts(), ...extra }; }
function campaignAction(key: string, disposition: Action['disposition'], extra: Partial<Action> = {}): Action {
  const base = { key, disposition, classification: 'certified' as SeatClassification, live_strategy_id: 1,
    winner_id: seat.winner_id, fingerprint: 'fp-campaign', reason: disposition, projected_days: null };
  if (disposition === 'replace_candidate') return { ...base, ...extra, disposition,
    candidate_winner_id: '00000000-0000-0000-0000-000000000099', target_id: 'target-campaign', sim_account_id: 99, firm: 'Apex' };
  return { ...base, ...extra, disposition } as Action;
}
function campaignDispatchers(calls: string[]): CampaignDispatchers {
  return {
    release: async (action) => { calls.push(`release:${action.key}`); return [{ applied: true, detail: 'released' }]; },
    replace: async (action) => { calls.push(`replace:${action.key}`); return [{ applied: true, detail: 'replaced' }]; },
    repair: async (action) => { calls.push(`repair:${action.key}`); return [{ applied: true, recorded: true, detail: 'recorded' }]; },
  };
}
async function campaign(actions: Action[], dispatchers: CampaignDispatchers, options: Parameters<typeof applyCampaignActions>[2]) {
  return applyCampaignActions(actions, async (operation) => operation(dispatchers), options);
}
function exactRow(extra: Record<string, unknown> = {}) {
  const target_identity = { strategy_type_id: 'orb', instrument_id: 'MNQ.v.0', contract_scale: 'micro', bracket_band: 'tight' };
  const hasher = new Bun.CryptoHasher('sha256'); hasher.update(JSON.stringify({ bracket_band: 'tight', contract_scale: 'micro', instrument_id: 'MNQ.v.0', strategy_type_id: 'orb' }));
  return { target_id: `sha256:${hasher.digest('hex')}`, target_identity, strategy_type_id: 'orb', instrument_id: 'MNQ.v.0', contract_scale: 'micro', bracket_band: 'tight', candidate_winner_ids: ['11111111-1111-4111-8111-111111111111'], edge_candidate_winner_ids: ['11111111-1111-4111-8111-111111111111'], candidate_supply: 1, edge_validated_supply: 1, identity_unavailable: false, ...extra };
}

describe('#1099 evidence velocity planner', () => {
  test('#1099: producer recency uses the latest valid write without mutating its source population', () => {
    const times = ['2026-07-16T00:00:00.000Z', '2026-07-17T11:00:00.000Z', '2026-07-17T10:00:00.000Z'];
    const original = [...times];
    expect(producerAsOf(times)).toBe('2026-07-17T11:00:00.000Z');
    expect(times).toEqual(original);
    expect(producerAsOf(['2026-07-17T11:00:00.000Z', null, null, undefined, null])).toBe('2026-07-17T11:00:00.000Z');
    expect(producerAsOf([])).toBeNull();
    expect(producerAsOf([null, undefined, ''])).toBeNull();
    expect(producerAsOf(['2026-07-17T11:00:00.000Z', 'not-a-date'])).toBeNull();
  });
  test('#1099: seat evidence freshness is individually fail-closed', () => {
    expect(seatEvidenceFresh('2026-07-17T11:00:00.000Z', asOf, 2)).toBe(true);
    expect(seatEvidenceFresh('2026-07-17T09:00:00.000Z', asOf, 2)).toBe(false);
    expect(seatEvidenceFresh(null, asOf, 2)).toBe(false);
    expect(seatEvidenceFresh('not-a-date', asOf, 2)).toBe(false);
    expect(seatEvidenceFresh(asOf, 'not-a-date', 2)).toBe(false);
    expect(seatEvidenceFresh(asOf, asOf, Number.POSITIVE_INFINITY)).toBe(false);
    expect(seatEvidenceFresh(asOf, asOf, -1)).toBe(false);
  });
  test('#1099: future-dated producer and seat evidence fail closed rather than becoming zero-age', () => {
    const future = '2099-01-01T00:00:00.000Z';
    expect(seatEvidenceFresh(future, asOf, 26)).toBe(false);
    // Exactly five minutes is tolerated for producer clock skew; one millisecond
    // beyond it is not evidence from this allocator input horizon.
    expect(seatEvidenceFresh('2026-07-17T12:05:00.000Z', asOf, 26)).toBe(true);
    expect(seatEvidenceFresh('2026-07-17T12:05:00.001Z', asOf, 26)).toBe(false);
    expect(assessFreshness({ ...input().freshness, archetype_verifier_as_of: future, seat_evidence_as_of: future }, asOf))
      .toEqual({ fresh: false, blockers: ['archetype_verifier_stale', 'seat_evidence_stale'] });
    const plan = buildPlan(input({
      freshness: { ...input().freshness, archetype_verifier_as_of: future, seat_evidence_as_of: future },
      seats: [],
    }));
    expect(plan.freshness.fresh).toBe(false);
    expect(plan.target_allocations[0]!.lanes.every((lane) => lane.winner_id === null)).toBe(true);
  });
  test('#1099: fresh producer recency does not bless a stale target verifier row', () => {
    const plan = buildPlan(input({
      targets: [target('stale', { verifier_fresh: false }), target('fresh')],
      candidates: [candidate('stale', 1), candidate('fresh', 1)],
      available_account_ids: accounts(8),
    }));
    expect(plan.freshness).toEqual({ fresh: true, blockers: [] });
    const stale = plan.target_allocations.find((allocation) => allocation.target_id === 'stale')!;
    const fresh = plan.target_allocations.find((allocation) => allocation.target_id === 'fresh')!;
    expect(stale.blockers).toContain('blocked_data');
    expect(stale.lanes.every((lane) => lane.winner_id === null)).toBe(true);
    expect(fresh.lanes.some((lane) => lane.reason === 'selected')).toBe(true);
  });
  test('#1099: fresh producers isolate stale evidence to its individual seat', () => {
    const seats = [{ ...seat, id: 1, target_id: null, evidence: { ...evidence, fresh: true } },
      { ...seat, id: 2, target_id: null, winner_id: '00000000-0000-0000-0000-000000000002', evidence: { ...evidence, fresh: false } }];
    const plan = buildPlan(input({ seats }));
    expect(plan.freshness).toEqual({ fresh: true, blockers: [] });
    expect(plan.actions.find((action) => action.live_strategy_id === 1)).toMatchObject({ classification: 'healthy_accruing', disposition: 'keep' });
    expect(plan.actions.find((action) => action.live_strategy_id === 2)).toMatchObject({ classification: 'blocked_data', disposition: 'blocked' });
    const degraded = buildPlan(input({ seats, freshness: { ...input().freshness, bench_refresh_degraded: true } }));
    expect(degraded.actions).toEqual(expect.arrayContaining([
      expect.objectContaining({ live_strategy_id: 1, classification: 'blocked_data', disposition: 'blocked' }),
      expect.objectContaining({ live_strategy_id: 2, classification: 'blocked_data', disposition: 'blocked' }),
    ]));
  });
  test('classifies all eleven labels in definitive order despite unrelated optional nulls', () => {
    const cases: Array<[SeatClassification, Partial<ExecutionEvidence>]> = [
      ['blocked_data', { fresh: false }],
      ['fidelity_failed', { t0_count: 1, expected_counterfactual_signal: null, signal_emitted: null, live_orders: null }],
      ['no_counterfactual_signal', { expected_counterfactual_signal: false, signal_emitted: null, expected_gate_blocked: null }],
      ['signal_not_emitted', { expected_counterfactual_signal: true, signal_emitted: false, live_orders: null }],
      ['expected_gate_block', { expected_counterfactual_signal: null, signal_emitted: null, expected_gate_blocked: true }],
      ['order_not_sent', { expected_counterfactual_signal: null, signal_emitted: true, live_orders: 0, broker_fills: null }],
      ['broker_not_filled', { expected_counterfactual_signal: null, signal_emitted: null, live_orders: 1, broker_fills: 0, nt_fills: null }],
      ['fill_not_reconciled', { expected_counterfactual_signal: null, signal_emitted: null, live_orders: null, nt_fills: 1, reconciled_fills: 0 }],
      ['healthy_accruing', { expected_counterfactual_signal: null, signal_emitted: null, expected_gate_blocked: null, live_orders: null, broker_fills: null, nt_fills: null, reconciled_fills: null, matched: 1, t0_count: 0, execution_status: null }],
      ['unknown_degraded', { expected_counterfactual_signal: null, signal_emitted: null, expected_gate_blocked: null, live_orders: null, broker_fills: null, nt_fills: null, reconciled_fills: null, matched: null, t0_count: null, execution_status: null }],
    ];
    for (const [classification, patch] of cases) expect(classifyEvidence({ ...evidence, ...patch })).toBe(classification);
    expect(classifyEvidence(evidence, true)).toBe('certified');
    expect(classifyEvidence({ ...evidence, fresh: false }, true)).toBe('blocked_data');
    expect(classifyEvidence({ ...evidence, execution_status: 'exec_failed', t0_count: null }, true)).toBe('certified');
    expect(classifyEvidence({ ...evidence, t0_count: 1, expected_counterfactual_signal: false })).toBe('fidelity_failed');
    expect(classifyEvidence({ ...evidence, execution_status: 'quarantined' })).toBe('fidelity_failed');
    expect(classifyEvidence({ ...evidence, reason: 'fidelity mismatch', expected_counterfactual_signal: null })).toBe('fidelity_failed');
  });
  test('fails closed for unavailable identity, bad hash, map/count mismatch, empty positive map, or non-subset edge map', () => {
    for (const patch of [
      { identity_unavailable: true }, { target_id: 'sha256:not-the-hash' }, { candidate_supply: 2 },
      { target_identity: { strategy_type_id: 'orb', instrument_id: 'MNQ.v.0', contract_scale: 'micro' } },
      { candidate_winner_ids: [], candidate_supply: 1 },
      { edge_candidate_winner_ids: ['22222222-2222-4222-8222-222222222222'] },
    ]) expect(() => validateExactTargets([exactRow(patch)])).toThrow();
    expect(validateExactTargets([exactRow()])[0].candidate_winner_ids).toEqual(['11111111-1111-4111-8111-111111111111']);
  });
  test('uses the exact target map without cross-target candidate smearing', () => {
    const allocations = allocateTargets(input({ targets: [target('a', { candidate_supply: 1, edge_validated_supply: 1 }), target('b', { candidate_supply: 1, edge_validated_supply: 1 })], candidates: [candidate('a', 1)], available_account_ids: accounts(2) }));
    expect(allocations.find((row) => row.target_id === 'a')!.lanes[0].winner_id).toBe('winner-a-1');
    expect(allocations.find((row) => row.target_id === 'b')!.lanes[0]).toMatchObject({ winner_id: null, blocker: 'zero_valid_candidate' });
  });
  test('selects candidates first then assigns the first stable free account, without a winner-account Cartesian product', () => {
    const selected = allocateTargets(input({ candidates: [candidate('t1', 1)], available_account_ids: ['account-z', 'account-a', 'account-b'] }))[0].lanes;
    expect(selected[0]).toMatchObject({ winner_id: 'winner-t1-1', sim_account_id: 'account-a', reason: 'selected' });
    expect(selected.filter((lane) => lane.winner_id)).toHaveLength(1);
  });
  test('emits every target as exactly four total lanes with distinct selected winners and accounts', () => {
    const plan = buildPlan(input({ targets: [target('a'), target('b')], candidates: [1,2,3,4].flatMap((n) => [candidate('a', n), candidate('b', n)]), available_account_ids: accounts(8) }));
    expect(plan.target_allocations.map((row) => row.target_id)).toEqual(['a', 'b']);
    expect(plan.target_allocations.every((row) => row.lanes.length === 4)).toBe(true);
    const lanes = plan.target_allocations.flatMap((row) => row.lanes).filter((lane) => lane.reason === 'selected');
    expect(new Set(lanes.map((lane) => lane.winner_id)).size).toBe(8);
    expect(new Set(lanes.map((lane) => lane.sim_account_id)).size).toBe(8);
  });
  test('preserves current exact lanes, keeps global winner/account uniqueness, and never emits a fifth target lane', () => {
    const current: Seat = { ...seat, target_id: 't1', winner_id: 'current-winner', sim_account_id: 'current-account' };
    const allocations = allocateTargets(input({ targets: [target('t1', { current_lanes: 1 }), target('t2', { candidate_supply: 1, edge_validated_supply: 1 })], candidates: [candidate('t1', 1), { ...candidate('t2', 1), winner_id: 'winner-t1-1' }], seats: [current], available_account_ids: ['free-1', 'free-2'] }));
    const lanes = allocations.flatMap((row) => row.lanes).filter((lane) => lane.winner_id);
    expect(allocations[0].lanes[0]).toMatchObject({ winner_id: 'current-winner', sim_account_id: 'current-account', reason: 'current_exact' });
    expect(new Set(lanes.map((lane) => lane.winner_id)).size).toBe(lanes.length);
    expect(new Set(lanes.map((lane) => lane.sim_account_id)).size).toBe(lanes.length);
    expect(allocations.every((row) => row.lanes.length === 4)).toBe(true);
  });
  test('soft-blocks an over-capacity target at exactly four represented current lanes', () => {
    const allocation = allocateTargets(input({
      targets: [target('t1', { current_lanes: 5 })],
      seats: currentSeats(5),
      candidates: [1, 2, 3, 4].map((n) => candidate('t1', n)),
      available_account_ids: accounts(4),
    }))[0];
    expect(allocation.blockers).toContain('lane_over_capacity');
    expect(allocation.lanes).toHaveLength(4);
    expect(allocation.lanes.every((lane) => lane.reason === 'current_exact')).toBe(true);
    expect(allocation.lanes.some((lane) => lane.reason === 'selected')).toBe(false);
    expect(allocation.lanes.map((lane) => lane.winner_id)).toEqual([
      'current-winner-1', 'current-winner-2', 'current-winner-3', 'current-winner-4',
    ]);
  });
  test('keeps an exactly-four-lane target unchanged', () => {
    const allocation = allocateTargets(input({
      targets: [target('t1', { current_lanes: 4 })],
      seats: currentSeats(4),
      candidates: [1, 2, 3, 4].map((n) => candidate('t1', n)),
      available_account_ids: accounts(4),
    }))[0];
    expect(allocation.blockers).not.toContain('lane_over_capacity');
    expect(allocation.lanes).toHaveLength(4);
    expect(allocation.lanes.every((lane) => lane.reason === 'current_exact')).toBe(true);
    expect(allocation.lanes.some((lane) => lane.reason === 'selected')).toBe(false);
  });
  test('freezes a divergent target without poisoning normal allocation', () => {
    const divergent = target('divergent', { current_lanes: 1, candidate_supply: 4, edge_validated_supply: 4 });
    const healthy = target('healthy', { candidate_supply: 1, edge_validated_supply: 1 });
    const allocations = allocateTargets(input({
      targets: [divergent, healthy],
      candidates: [1, 2, 3, 4].map((n) => candidate('divergent', n)).concat(candidate('healthy', 1)),
      available_account_ids: accounts(8),
    }));
    const frozen = allocations.find((row) => row.target_id === 'divergent')!;
    const normal = allocations.find((row) => row.target_id === 'healthy')!;
    expect(frozen.blockers).toEqual(['lane_ledger_divergence']);
    expect(frozen.lanes).toHaveLength(4);
    expect(frozen.lanes).toEqual(Array.from({ length: 4 }, (_, index) => ({
      lane: index + 1, winner_id: null, sim_account_id: null,
      blocker: 'lane_ledger_divergence', reason: 'lane_ledger_divergence',
    })));
    expect(normal.lanes[0]).toMatchObject({ winner_id: 'winner-healthy-1', reason: 'selected' });
    expect(normal.lanes.some((lane) => lane.reason === 'selected')).toBe(true);
  });
  test('#1555: lane-ledger divergence names both shapes and never reports fewer than the pre-fix check', () => {
    // Clause 1 — the two derivations disagree. Now a should-never-fire invariant guard.
    expect(laneLedgerDivergence({ current_lanes: 1, occupancy_lanes: 1 }, 0)).toBe('derivation_mismatch');
    // Clause 2 — an enabled bench row on this target carries no active enrollment.
    expect(laneLedgerDivergence({ current_lanes: 0, occupancy_lanes: 1 }, 0)).toBe('enrollment_orphan');
    expect(laneLedgerDivergence({ current_lanes: 2, occupancy_lanes: 3 }, 2)).toBe('enrollment_orphan');
    // Occupancy counts a superset, so occupancy < current is impossible — fail closed.
    expect(laneLedgerDivergence({ current_lanes: 2, occupancy_lanes: 1 }, 2)).toBe('enrollment_orphan');
    // Clause 3 — an enabled bench row on a sim account this planner can never own.
    // The lane counts exclude it, so WITHOUT this clause the sim-account scope would
    // silently unfreeze a target the pre-#1555 check froze.
    expect(laneLedgerDivergence({ current_lanes: 0, occupancy_lanes: 0, non_bench_occupancy_lanes: 1 }, 0)).toBe('non_bench_account');
    // A missing/malformed count must never read as "healthy", for either column.
    for (const bad of [undefined, null, Number.NaN, 1.5, '1']) {
      expect(laneLedgerDivergence({ current_lanes: 0, occupancy_lanes: bad as unknown as number, non_bench_occupancy_lanes: 0 }, 0)).toBe('enrollment_orphan');
      expect(laneLedgerDivergence({ current_lanes: 0, occupancy_lanes: 0, non_bench_occupancy_lanes: bad as unknown as number }, 0)).toBe('non_bench_account');
    }
    // Agreement across all counts is the only clean state.
    expect(laneLedgerDivergence({ current_lanes: 0, occupancy_lanes: 0, non_bench_occupancy_lanes: 0 }, 0)).toBeNull();
    expect(laneLedgerDivergence({ current_lanes: 3, occupancy_lanes: 3, non_bench_occupancy_lanes: 0 }, 3)).toBeNull();
    // DIFFERENTIAL — the claim the whole fix rests on. The pre-#1555 catalog count was
    // UNSCOPED, so it equals `occupancy + non_bench`; the old check blocked iff
    // `seats !== occupancy + non_bench`. Sweep the full space, including the non-bench
    // split the sim-account scope introduced, and assert every previously-blocked
    // combination is still blocked. (An earlier revision swept only occupancy and
    // missed exactly this: a lone row on a copy_master account went from frozen to
    // clean — caught in cross-vendor review, not by the test.)
    let everBlockedBefore = 0;
    for (let seats = 0; seats <= 4; seats++) {
      for (let occupancy = 0; occupancy <= 4; occupancy++) {
        for (let nonBench = 0; nonBench <= 4; nonBench++) {
          const preFixCatalogCount = occupancy + nonBench;
          const blockedBefore = seats !== preFixCatalogCount;
          if (blockedBefore) everBlockedBefore++;
          for (let enrolled = 0; enrolled <= occupancy; enrolled++) {
            const blockedAfter = laneLedgerDivergence(
              { current_lanes: enrolled, occupancy_lanes: occupancy, non_bench_occupancy_lanes: nonBench }, seats) !== null;
            if (blockedBefore) expect(blockedAfter).toBe(true);
          }
        }
      }
    }
    // Guard the guard: a sweep that never exercised the blocked branch proves nothing.
    expect(everBlockedBefore).toBeGreaterThan(50);
  });
  test('#1556: lane occupancy SQL excludes inactive and real-linked accounts exactly like capacity SQL', async () => {
    const source = await Bun.file(new URL('../evidence_velocity_allocator.ts', import.meta.url)).text();
    const compact = source.replace(/\s+/g, ' ');
    expect(compact).toContain("JOIN sim_accounts csa ON csa.id=cls.sim_account_id AND csa.role='bench' AND csa.is_active=true");
    expect(compact).toContain("cpfa.sim_account_id=cls.sim_account_id AND cpfa.status IN ('pa_active','funded')");
    expect(compact).toContain("JOIN sim_accounts osa ON osa.id=ols.sim_account_id AND osa.role='bench' AND osa.is_active=true");
    expect(compact).toContain("opfa.sim_account_id=ols.sim_account_id AND opfa.status IN ('pa_active','funded')");
    expect(compact).toContain("nsa.role IS DISTINCT FROM 'bench' OR nsa.is_active IS DISTINCT FROM true");
    expect(compact).toContain("npfa.sim_account_id=nls.sim_account_id AND npfa.status IN ('pa_active','funded')");
  });

  test('#1555: a duplicated active enrollment freezes as derivation_mismatch, not a miscount', () => {
    // A (winner, sim_account) pair can carry two active forward_test_bench rows —
    // collapsing exactly that is what reconcile's collapse step is for. The seat query
    // emits one row per (seat, enrollment), so the pair yields TWO seats against ONE
    // enrolled lane. EXISTS keeps current_lanes from multiplying to match, so the
    // disagreement stays visible and carries the accurate label.
    expect(laneLedgerDivergence({ current_lanes: 1, occupancy_lanes: 1, non_bench_occupancy_lanes: 0 }, 2))
      .toBe('derivation_mismatch');
    // And the superset property EXISTS actually buys: occupancy is never below current,
    // so occupancy != current always means an un-enrolled row, never join cardinality.
    expect(laneLedgerDivergence({ current_lanes: 2, occupancy_lanes: 1, non_bench_occupancy_lanes: 0 }, 2))
      .toBe('enrollment_orphan');
  });
  test('#1555: a malformed lane count fails closed instead of coercing to a healthy zero', () => {
    // Number(null) and Number('') are both 0 — a plain Number() in the row mapper would
    // turn a malformed column into a clean-looking target before any check ran.
    for (const bad of [null, undefined, '', '  ', 'x', Number.NaN, 1.5, -1, '-1', '1.5', {}, []]) {
      expect(Number.isNaN(exactLaneCount(bad))).toBe(true);
    }
    // Exact non-negative integers survive, in the shapes a pg driver actually returns.
    expect(exactLaneCount(0)).toBe(0);
    expect(exactLaneCount(3)).toBe(3);
    expect(exactLaneCount('7')).toBe(7);
    expect(exactLaneCount(' 7 ')).toBe(7);
    expect(exactLaneCount(2n)).toBe(2);
    // And a NaN reaching the check is a divergence on every clause, never a pass.
    expect(laneLedgerDivergence({ current_lanes: Number.NaN, occupancy_lanes: 0, non_bench_occupancy_lanes: 0 }, 0)).toBe('derivation_mismatch');
    expect(laneLedgerDivergence({ current_lanes: 0, occupancy_lanes: Number.NaN, non_bench_occupancy_lanes: 0 }, 0)).toBe('enrollment_orphan');
    expect(laneLedgerDivergence({ current_lanes: 0, occupancy_lanes: 0, non_bench_occupancy_lanes: Number.NaN }, 0)).toBe('non_bench_account');
  });
  test('#1555: a malformed count freezes its own target without reordering the others', () => {
    const broken = target('broken', { current_lanes: Number.NaN, candidate_supply: 4, edge_validated_supply: 4 });
    const healthy = target('healthy', { candidate_supply: 1, edge_validated_supply: 1 });
    const allocations = allocateTargets(input({
      targets: [broken, healthy],
      candidates: [1, 2, 3, 4].map((n) => candidate('broken', n)).concat(candidate('healthy', 1)),
      seats: [], available_account_ids: accounts(8),
    }));
    expect(allocations.find((row) => row.target_id === 'broken')!.blockers).toEqual(['lane_ledger_divergence']);
    const normal = allocations.find((row) => row.target_id === 'healthy')!;
    expect(normal.blockers).toEqual([]);
    expect(Number.isFinite(normal.priority)).toBe(true);
    expect(normal.lanes.some((lane) => lane.reason === 'selected')).toBe(true);
  });
  test('#1555: an enabled bench seat with no active enrollment freezes its target', () => {
    // The production shape: live_strategies 407/629 are enabled bench rows the seat
    // query drops (no testing/graduated forward_test_bench row), so the target has
    // zero evidence-bearing lanes but one occupied bench account.
    const orphaned = target('orphaned', { current_lanes: 0, occupancy_lanes: 1, candidate_supply: 4, edge_validated_supply: 4 });
    const nonBench = target('non-bench', { current_lanes: 0, occupancy_lanes: 0, non_bench_occupancy_lanes: 1, candidate_supply: 4, edge_validated_supply: 4 });
    const healthy = target('healthy', { candidate_supply: 1, edge_validated_supply: 1 });
    const allocations = allocateTargets(input({
      targets: [orphaned, nonBench, healthy],
      candidates: [1, 2, 3, 4].map((n) => candidate('orphaned', n))
        .concat([1, 2, 3, 4].map((n) => candidate('non-bench', n))).concat(candidate('healthy', 1)),
      seats: [],
      available_account_ids: accounts(8),
    }));
    for (const id of ['orphaned', 'non-bench']) {
      const frozen = allocations.find((row) => row.target_id === id)!;
      expect(frozen.blockers).toEqual(['lane_ledger_divergence']);
      expect(frozen.lanes.every((lane) => lane.blocker === 'lane_ledger_divergence')).toBe(true);
      expect(frozen.lanes.some((lane) => lane.reason === 'selected')).toBe(false);
    }
    // The freeze stays scoped to the offending targets.
    expect(allocations.find((row) => row.target_id === 'healthy')!.blockers).toEqual([]);
  });
  test('#1555: a fully enrolled target is no longer frozen by the missing bench join', () => {
    // Pre-#1555 the catalog side counted a seat the seat query also counted, so this
    // agreed by luck; the regression that matters is that agreement is now by
    // construction — enrolled seats, enrolled catalog count, equal occupancy.
    const seated = { ...seat, target_id: 'enrolled' };
    const allocations = allocateTargets(input({
      targets: [target('enrolled', { current_lanes: 1, occupancy_lanes: 1, candidate_supply: 4, edge_validated_supply: 4 })],
      candidates: [1, 2, 3, 4].map((n) => candidate('enrolled', n)),
      seats: [seated],
      available_account_ids: accounts(8),
    }));
    expect(allocations[0].blockers).not.toContain('lane_ledger_divergence');
    expect(allocations[0].lanes[0]).toMatchObject({ reason: 'current_exact', winner_id: seated.winner_id });
  });
  test('makes capacity and target-specific machine-readable legality blockers explicit', () => {
    expect(allocateTargets(input({ candidates: [], targets: [target('t1', { candidate_supply: 0, edge_validated_supply: 0 })] }))[0].blockers).toContain('candidate_supply');
    expect(allocateTargets(input({ available_account_ids: [] }))[0].blockers).toContain('capacity');
    expect(allocateTargets(input({ candidates: [candidate('t1', 1, { legal: { data: true, edge: false } })] }))[0].blockers).toContain('edge_legality');
    expect(allocateTargets(input({ candidates: [candidate('t1', 1, { legal: { data: false } })] }))[0].blockers).toContain('blocked_data');
    expect(allocateTargets(input({ candidates: [candidate('t1', 1, { legal: { data: true, edge: true, firm: false } })] }))[0].blockers).toContain('firm_legality');
  });
  test('keeps breadth, low-frequency visibility, and near-certification priority deterministic', () => {
    const breadth = allocateTargets(input({ targets: [target('a'), target('b')], candidates: [1,2,3,4].flatMap((n) => [candidate('a', n), candidate('b', n)]), available_account_ids: accounts(2) }));
    expect(breadth.map((row) => row.lanes.filter((lane) => lane.reason === 'selected').length)).toEqual([1, 1]);
    const targets = ['a', 'b', 'c', 'd'].map((id, index) => target(id, { low_frequency: index === 3, opportunity_rate: index === 3 ? 0 : 10, candidate_supply: 1, edge_validated_supply: 1 }));
    const lowFrequency = allocateTargets(input({ targets, candidates: targets.map((row) => candidate(row.target_id, 1)), available_account_ids: accounts(4) }));
    expect(lowFrequency.find((row) => row.target_id === 'd')!.lanes[0].winner_id).not.toBeNull();
    const high = target('high', { pooled_matched: 19, opportunity_rate: 1, candidate_supply: 1, edge_validated_supply: 1 }); const low = target('low', { pooled_matched: 0, opportunity_rate: 2, candidate_supply: 1, edge_validated_supply: 1 });
    expect(allocateTargets(input({ targets: [low, high], candidates: [candidate('low', 1), candidate('high', 1)], available_account_ids: accounts(1) })).find((row) => row.target_id === 'high')!.lanes[0].winner_id).not.toBeNull();
  });
  test('keeps deployable priority on contested seats while preserving low-frequency visibility', () => {
    const research = Array.from({ length: 10 }, (_, index) => target(`research-${index}`, {
      catalog_blockers: ['firm_unavailable'], opportunity_rate: 100, candidate_supply: 4, edge_validated_supply: 4,
    }));
    const deployable = Array.from({ length: 10 }, (_, index) => target(`deployable-${index}`, {
      opportunity_rate: 1, candidate_supply: 4, edge_validated_supply: 4,
    }));
    const targets = [...research, ...deployable];
    const candidates = targets.flatMap((row) => [1, 2, 3, 4].map((n) => candidate(row.target_id, n)));
    const allocated = allocateTargets(input({ targets, candidates, available_account_ids: accounts(30) }));
    const selected = allocated.flatMap((row) => row.lanes).filter((lane) => lane.reason === 'selected');
    const selectedResearch = selected.filter((lane) => lane.winner_id!.startsWith('winner-research-'));
    expect(selected).toHaveLength(30);
    expect(selectedResearch).toHaveLength(5); // round(30 * 0.175): 16.7% contested-seat reserve
    expect(selectedResearch.length / selected.length).toBeGreaterThanOrEqual(0.15);
    expect(selectedResearch.length / selected.length).toBeLessThanOrEqual(0.175);
    expect(selected.filter((lane) => lane.winner_id!.startsWith('winner-deployable-'))).toHaveLength(25);
    expect(allocated.filter((row) => row.target_id.startsWith('research-') && row.blockers.includes('research_cap')).length).toBeGreaterThan(0);

    const illegal = target('research-illegal', { catalog_blockers: ['firm_unavailable'] });
    const illegalAllocation = allocateTargets(input({
      targets: [illegal], candidates: [candidate(illegal.target_id, 1, { legal: { data: true, edge: true, firm: false } })],
      available_account_ids: accounts(1),
    }));
    expect(illegalAllocation[0].lanes[0]).toMatchObject({ winner_id: null, blocker: 'firm_legality' });
    const lowResearch = Array.from({ length: 20 }, (_, index) => target(`low-research-${index}`, {
      catalog_blockers: ['firm_unavailable'], low_frequency: true, opportunity_rate: 100,
      candidate_supply: 4, edge_validated_supply: 4,
    }));
    const lowDeployable = Array.from({ length: 20 }, (_, index) => target(`low-deployable-${index}`, {
      low_frequency: true, opportunity_rate: 1, candidate_supply: 1, edge_validated_supply: 1,
    }));
    const lowTargets = [...lowResearch, ...lowDeployable];
    const lowCandidates = [
      ...lowResearch.flatMap((row) => [1, 2, 3, 4].map((n) => candidate(row.target_id, n))),
      ...lowDeployable.map((row) => candidate(row.target_id, 1)),
    ];
    const lowPlan = buildPlan(input({ targets: lowTargets, candidates: lowCandidates, available_account_ids: accounts(20) }));
    const lowSelected = lowPlan.target_allocations.flatMap((row) => row.lanes).filter((lane) => lane.reason === 'selected');
    expect(lowSelected.filter((lane) => lane.winner_id!.startsWith('winner-low-research-'))).toHaveLength(4);
    expect(lowSelected.filter((lane) => lane.winner_id!.startsWith('winner-low-deployable-')).length).toBeGreaterThanOrEqual(5);
    const plans = Array.from({ length: 25 }, () => buildPlan(input({ targets, candidates, available_account_ids: accounts(30) })));
    expect(new Set(plans.map((plan) => JSON.stringify(plan))).size).toBe(1);
  });
  test('sweeps every legal idle research seat and rounds the contested-seat reserve across capacities', () => {
    const research = Array.from({ length: 40 }, (_, index) => target(`research-${index}`, {
      catalog_blockers: ['firm_unavailable'], opportunity_rate: 100,
    }));
    const researchCandidates = research.flatMap((row) => [1, 2, 3, 4].map((n) => candidate(row.target_id, n)));
    const deployable = Array.from({ length: 64 }, (_, index) => target(`deployable-${index}`, {
      opportunity_rate: 1,
    }));
    const deployableCandidates = deployable.flatMap((row) => [1, 2, 3, 4].map((n) => candidate(row.target_id, n)));
    for (let capacity = 1; capacity <= 64; capacity++) {
      const free = accounts(capacity);
      const researchOnly = allocateTargets(input({ targets: research, candidates: researchCandidates, available_account_ids: free }));
      const researchOnlySelected = researchOnly.flatMap((row) => row.lanes).filter((lane) => lane.reason === 'selected');
      // This matches origin/main's unconstrained research-only result: no legal
      // candidate and free account may be left unmatched.
      expect(researchOnlySelected).toHaveLength(capacity);
      expect(researchOnlySelected.map((lane) => lane.sim_account_id).sort()).toEqual([...free].sort());
      expect(researchOnly.flatMap((row) => row.blockers)).not.toContain('research_cap');

      const contested = allocateTargets(input({
        targets: [...research, ...deployable], candidates: [...researchCandidates, ...deployableCandidates], available_account_ids: free,
      }));
      const selected = contested.flatMap((row) => row.lanes).filter((lane) => lane.reason === 'selected');
      const researchSelected = selected.filter((lane) => lane.winner_id!.startsWith('winner-research-')).length;
      expect(selected).toHaveLength(capacity);
      const bandSatisfiable = Array.from({ length: capacity }, (_, index) => (index + 1) / capacity)
        .some((share) => share >= 0.15 && share <= 0.20);
      if (bandSatisfiable) expect(researchSelected / selected.length).toBeGreaterThanOrEqual(0.15);
      if (bandSatisfiable) expect(researchSelected / selected.length).toBeLessThanOrEqual(0.20);
    }
  });
  test('uses realistic free capacity rather than a fixed seat constant', () => {
    const targets = Array.from({ length: 5 }, (_, i) => target(`t${i}`, { candidate_supply: 4, edge_validated_supply: 4 }));
    const candidates = targets.flatMap((row) => [1, 2, 3, 4].map((n) => candidate(row.target_id, n)));
    const occupied = Array.from({ length: 38 }, (_, i) => ({ ...seat, id: i + 1, target_id: null, winner_id: `occupied-winner-${i}`, sim_account_id: `occupied-${i}` }));
    const free = Array.from({ length: 17 }, (_, i) => `free-${String(i + 1).padStart(2, '0')}`);
    const selected = allocateTargets(input({ targets, candidates, seats: occupied, available_account_ids: free }))
      .flatMap((row) => row.lanes).filter((lane) => lane.reason === 'selected');
    expect(selected).toHaveLength(17);
    expect(selected.map((lane) => lane.sim_account_id).sort()).toEqual(free);
  });
  test('plan and hash are deterministic for an explicit input_as_of', () => {
    const one = buildPlan(input()); const two = buildPlan(input()); expect(two).toEqual(one); expect(planHash(two)).toBe(planHash(one));
  });
  test('binds an illegal seat replacement to its selected free allocation lane', () => {
    const illegalSeat: Seat = { ...seat, sim_account_id: '1', firm: 'Apex', legal: false };
    const plan = buildPlan(input({ targets: [target('t1', { current_lanes: 1 })], seats: [illegalSeat], available_account_ids: ['2'] }));
    const action = plan.actions[0];
    expect(action).toMatchObject({ disposition: 'replace_candidate', candidate_winner_id: 'winner-t1-4', target_id: 't1', sim_account_id: 2, firm: 'Apex' });
    if (action.disposition !== 'replace_candidate' || !('candidate_winner_id' in action)) throw new Error('expected replacement action');
    expect(action.sim_account_id).not.toBe(Number(illegalSeat.sim_account_id));
    expect(plan.target_allocations.find((row) => row.target_id === action.target_id)?.lanes).toContainEqual({
      lane: 2, winner_id: action.candidate_winner_id, sim_account_id: String(action.sim_account_id), blocker: null, reason: 'selected',
    });
    const sameInput = input({ targets: [target('t1', { current_lanes: 1 })], seats: [illegalSeat], available_account_ids: ['2'] });
    expect(planHash(buildPlan(sameInput))).toBe(planHash(buildPlan(sameInput)));
  });
  test('blocks illegal-seat replacement when no free or legal candidate allocation lane exists', () => {
    const illegalSeat: Seat = { ...seat, sim_account_id: '1', firm: 'Apex', legal: false };
    for (const extra of [
      { available_account_ids: [] },
      { available_account_ids: ['2'], candidates: [candidate('t1', 2, { legal: { data: true, edge: false } })] },
    ]) {
      const plan = buildPlan(input({ targets: [target('t1', { current_lanes: 1 })], seats: [illegalSeat], ...extra }));
      expect(plan.actions[0]).toMatchObject({ disposition: 'blocked', reason: 'replacement_inputs_unavailable' });
    }
  });
  test('persistence binds plan and action JavaScript objects through the Postgres.js JSON API', async () => {
    const plan = buildPlan(input({ seats: [{ ...seat, target_id: null }] }));
    const queries: Array<{ text: string; values: unknown[] }> = [];
    const jsonValues: unknown[] = [];
    const tx: any = Object.assign(
      (strings: TemplateStringsArray, ...values: unknown[]) => {
        queries.push({ text: strings.join('?'), values });
        return Promise.resolve(strings.join('').includes('RETURNING id') ? [{ id: 42 }] : []);
      },
      { json: (value: unknown) => { jsonValues.push(value); return { postgresJson: value }; } },
    );
    await expect(persistEvidenceVelocityPlan(tx, 'object-bound-plan', 'observe', plan)).resolves.toBe(42);
    expect(jsonValues).toEqual([plan, ...plan.actions]);
    expect(queries[0].values).toContainEqual({ postgresJson: plan });
    for (const [index, action] of plan.actions.entries()) {
      expect(queries[index + 1].values).toContainEqual({ postgresJson: action });
    }
    expect(queries.flatMap((query) => query.values)).not.toContain(JSON.stringify(plan));
    expect(queries.flatMap((query) => query.values)).not.toContain(JSON.stringify(plan.actions[0]));
  });
  test('caps only mutating seat dispositions at ten', () => {
    const seats = Array.from({ length: 11 }, (_, index) => ({ ...seat, id: index + 1, target_id: null, winner_id: `00000000-0000-0000-0000-${String(index + 1).padStart(12, '0')}`, certificate_current_exact: true }));
    expect(buildPlan(input({ seats, max_changes: 10 })).summary).toMatchObject({ release_certified: 10, blocked: 1 });
  });
  test('releases an exact certified dedicated seat but never allocates inherited fingerprint coverage', () => {
    expect(classifySeat({ ...seat, certificate_current_exact: true }, asOf)).toMatchObject({ disposition: 'release_certified', classification: 'certified' });
    expect(classifySeat({ ...seat, has_open_position: true, certificate_current_exact: true }, asOf)).toMatchObject({ disposition: 'blocked', classification: 'certified', reason: 'open_position' });
    const allocation = allocateTargets(input({ targets: [target('t1', { inherited_same_fingerprint: true })] }))[0];
    expect(allocation.lanes.every((lane) => lane.winner_id === null)).toBe(true); expect(allocation.blockers).toContain('inherited_same_fingerprint');
  });
  test('stale seat_evidence blocks writes and records blocked data', () => {
    const plan = buildPlan(input({ seats: [{ ...seat, target_id: null }], freshness: { catalog_as_of: asOf, persisted_catalog_hash: catalogHash, catalog_content_hash: catalogHash, archetype_verifier_as_of: asOf, seat_evidence_as_of: '2026-07-15T00:00:00Z', bench_refresh_degraded: false, max_age_hours: 1 } }));
    expect(plan.freshness.fresh).toBe(false); expect(plan.freshness.blockers).toContain('seat_evidence_stale'); expect(plan.actions[0]).toMatchObject({ classification: 'blocked_data', disposition: 'blocked' }); expect(plan.target_allocations[0].blockers).toContain('blocked_data');
  });
  test('#1198: a wall-clock-old catalog is fresh only when canonical content verification matches', () => {
    const fresh = assessFreshness({ catalog_as_of: '2026-07-12T00:00:00.000Z', persisted_catalog_hash: catalogHash, catalog_content_hash: catalogHash, archetype_verifier_as_of: asOf, seat_evidence_as_of: asOf, bench_refresh_degraded: false, max_age_hours: 26 }, asOf);
    expect(fresh).toEqual({ fresh: true, blockers: [] });
  });
  test('#1198: missing or mismatched catalog content verification fails closed', () => {
    const base = { catalog_as_of: asOf, persisted_catalog_hash: catalogHash, catalog_content_hash: catalogHash, archetype_verifier_as_of: asOf, seat_evidence_as_of: asOf, bench_refresh_degraded: false, max_age_hours: 26 };
    expect(assessFreshness({ ...base, catalog_content_hash: null }, asOf).blockers).toEqual(['catalog_stale']);
    expect(assessFreshness({ ...base, catalog_content_hash: `sha256:${'b'.repeat(64)}` }, asOf).blockers).toEqual(['catalog_stale']);
    expect(assessFreshness({ ...base, catalog_as_of: null }, asOf).blockers).toEqual(['catalog_stale']);
  });
  test('#1198: genuine verifier and seat producer staleness retain their age gates', () => {
    const base = { catalog_as_of: asOf, persisted_catalog_hash: catalogHash, catalog_content_hash: catalogHash, archetype_verifier_as_of: asOf, seat_evidence_as_of: asOf, bench_refresh_degraded: false, max_age_hours: 26 };
    expect(assessFreshness({ ...base, archetype_verifier_as_of: '2026-07-12T00:00:00.000Z' }, asOf).blockers).toEqual(['archetype_verifier_stale']);
    expect(assessFreshness({ ...base, seat_evidence_as_of: '2026-07-12T00:00:00.000Z' }, asOf).blockers).toEqual(['seat_evidence_stale']);
  });
  test('#1099: bench-refresh guard refusal degrades otherwise-fresh seat state', () => {
    const base = { catalog_as_of: asOf, persisted_catalog_hash: catalogHash, catalog_content_hash: catalogHash, archetype_verifier_as_of: asOf, seat_evidence_as_of: asOf, max_age_hours: 26 };
    expect(assessFreshness({ ...base, bench_refresh_degraded: true }, asOf)).toEqual({ fresh: false, blockers: ['bench_refresh_degraded'] });
    expect(assessFreshness({ ...base, bench_refresh_degraded: false }, asOf)).toEqual({ fresh: true, blockers: [] });
  });
  test('#1099: bench-refresh degradation composes once with stale producers', () => {
    const freshness = assessFreshness({ catalog_as_of: null, persisted_catalog_hash: catalogHash, catalog_content_hash: catalogHash,
      archetype_verifier_as_of: '2026-07-12T00:00:00.000Z', seat_evidence_as_of: '2026-07-12T00:00:00.000Z',
      bench_refresh_degraded: true, max_age_hours: 26 }, asOf);
    expect(freshness).toEqual({ fresh: false, blockers: ['catalog_stale', 'archetype_verifier_stale', 'seat_evidence_stale', 'bench_refresh_degraded'] });
  });
  test('rolls back the complete selected release set when a later action refuses', async () => {
    const released = new Set<number>(); const actions: Action[] = [
      { key: 'release-1', disposition: 'release_certified', classification: 'certified', live_strategy_id: 1, winner_id: seat.winner_id, fingerprint: 'fp-1', reason: 'certified', projected_days: null },
      { key: 'release-2', disposition: 'release_certified', classification: 'certified', live_strategy_id: 2, winner_id: '00000000-0000-0000-0000-000000000002', fingerprint: 'fp-2', reason: 'certified', projected_days: null },
    ];
    const transaction: ReleaseTransaction = async (operation) => { const before = new Set(released); try { return await operation(async (action) => { if (action.live_strategy_id === 2) return [{ applied: false, detail: 'refused: daily seat-change cap' }]; released.add(action.live_strategy_id); return [{ applied: true, detail: 'released' }]; }); } catch (error) { released.clear(); for (const id of before) released.add(id); throw error; } };
    await expect(applySelectedCertifiedReleases(actions, transaction)).rejects.toThrow('release release-2 not applied'); expect(released).toEqual(new Set());
  });
  test('accepts only explicit already-applied idempotency as a non-applied release outcome', async () => {
    const action: Action = { key: 'release-idempotent', disposition: 'release_certified', classification: 'certified', live_strategy_id: 1, winner_id: seat.winner_id, fingerprint: 'fp-1', reason: 'certified', projected_days: null };
    expect(await applySelectedCertifiedReleases([action], async (operation) => operation(async () => [{ applied: false, detail: 'idempotent: already applied' }]))).toEqual([{ applied: false, detail: 'idempotent: already applied' }]);
  });
  test('observe mode accounts for every action without dispatching', async () => {
    const calls: string[] = []; const actions = [
      campaignAction('observe-release', 'release_certified'), campaignAction('observe-replace', 'replace_candidate'),
      campaignAction('observe-repair', 'repair'), campaignAction('observe-keep', 'keep'), campaignAction('observe-blocked', 'blocked', { reason: 'open_position' }),
    ];
    const outcomes = await campaign(actions, campaignDispatchers(calls), { mode: 'observe' });
    expect(calls).toEqual([]); expect(outcomes).toHaveLength(actions.length);
    expect(outcomes.every((outcome) => outcome.dispatched === false && outcome.detail === 'skipped: observe mode')).toBe(true);
  });
  test('a stale plan dispatches nothing even in campaign mode', async () => {
    const calls: string[] = []; const actions = [
      campaignAction('stale-release', 'release_certified'), campaignAction('stale-replace', 'replace_candidate'),
    ];
    const outcomes = await campaign(actions, campaignDispatchers(calls), { mode: 'campaign', fresh: false });
    expect(calls).toEqual([]); expect(outcomes).toHaveLength(actions.length);
    expect(outcomes.every((outcome) => outcome.dispatched === false && outcome.detail === 'skipped: plan is not write-fresh')).toBe(true);
  });
  test('bounded_write dispatches releases and defers replacements and repairs', async () => {
    const calls: string[] = []; const outcomes = await campaign([
      campaignAction('bounded-release', 'release_certified'), campaignAction('bounded-replace', 'replace_candidate'), campaignAction('bounded-repair', 'repair'),
    ], campaignDispatchers(calls), { mode: 'bounded_write', repairs: new Map([['bounded-repair', { outcome: 'verified_fixed', issue_reference: 'issue-1' }]]) });
    expect(calls).toEqual(['release:bounded-release']);
    expect(outcomes.map((outcome) => outcome.detail)).toEqual(['released', 'deferred: requires --mode campaign', 'deferred: requires --mode campaign']);
  });
  test('campaign dispatches release, replacement, and supplied verified repair', async () => {
    const calls: string[] = []; const outcomes = await campaign([
      campaignAction('campaign-release', 'release_certified'), campaignAction('campaign-replace', 'replace_candidate'), campaignAction('campaign-repair', 'repair'),
    ], campaignDispatchers(calls), { mode: 'campaign', repairs: new Map([['campaign-repair', { outcome: 'verified_failed', issue_reference: 'issue-2' }]]) });
    expect(calls).toEqual(['release:campaign-release', 'replace:campaign-replace', 'repair:campaign-repair']);
    expect(outcomes.every((outcome) => outcome.dispatched)).toBe(true);
  });
  test('defers repairs without an independently verified resolution or fingerprint', async () => {
    const calls: string[] = []; const outcomes = await campaign([
      campaignAction('repair-unresolved', 'repair'), campaignAction('repair-no-fingerprint', 'repair', { fingerprint: null }),
    ], campaignDispatchers(calls), { mode: 'campaign' });
    expect(calls).toEqual([]);
    expect(outcomes.map((outcome) => outcome.detail)).toEqual([
      'deferred: repair requires a verified outcome and durable issue reference',
      'deferred: repair requires an execution fingerprint',
    ]);
  });
  test('keeps and blocked actions are reported without reaching dispatchers', async () => {
    const calls: string[] = []; const outcomes = await campaign([
      campaignAction('keep', 'keep'), campaignAction('blocked', 'blocked', { reason: 'open_position' }),
    ], campaignDispatchers(calls), { mode: 'campaign' });
    expect(calls).toEqual([]);
    expect(outcomes).toMatchObject([
      { dispatched: false, detail: 'skipped: no write for keep' },
      { dispatched: false, detail: 'skipped: no write for blocked: open_position' },
    ]);
  });
  test('caps seat-changing dispatches while allowing repair ledger records', async () => {
    const calls: string[] = []; const outcomes = await campaign([
      campaignAction('cap-release', 'release_certified'), campaignAction('cap-replace', 'replace_candidate'), campaignAction('cap-repair', 'repair'),
    ], campaignDispatchers(calls), { mode: 'campaign', maxApply: 1, repairs: new Map([['cap-repair', { outcome: 'post_budget_rotation', issue_reference: 'issue-3' }]]) });
    expect(calls).toEqual(['release:cap-release', 'repair:cap-repair']);
    expect(outcomes[1]).toMatchObject({ dispatched: false, detail: 'refused: client seat-change cap' });
  });
  test('idempotent seat changes do not consume the client cap', async () => {
    const calls: string[] = []; const dispatchers = campaignDispatchers(calls);
    dispatchers.release = async (action) => { calls.push(`release:${action.key}`); return [{ applied: false, detail: 'idempotent: already applied' }]; };
    const outcomes = await campaign([
      campaignAction('idempotent-release', 'release_certified'), campaignAction('after-idempotent', 'replace_candidate'),
    ], dispatchers, { mode: 'campaign', maxApply: 1 });
    expect(calls).toEqual(['release:idempotent-release', 'replace:after-idempotent']);
    expect(outcomes.every((outcome) => outcome.dispatched)).toBe(true);
  });
  test('replacement refusal aborts before later campaign actions dispatch', async () => {
    const calls: string[] = []; const dispatchers = campaignDispatchers(calls);
    dispatchers.replace = async (action) => { calls.push(`replace:${action.key}`); return [{ applied: false, detail: 'stale: candidate evidence' }]; };
    await expect(campaign([
      campaignAction('bad-replace', 'replace_candidate'), campaignAction('later-release', 'release_certified'),
    ], dispatchers, { mode: 'campaign' })).rejects.toThrow('replace_candidate bad-replace not applied: stale: candidate evidence');
    expect(calls).toEqual(['replace:bad-replace']);
  });
  test('#1099: invalid freshness windows fail closed for every age-gated producer', () => {
    const freshInput = input();
    expect(assessFreshness({ ...freshInput.freshness, max_age_hours: Number.NaN }, asOf))
      .toEqual({ fresh: false, blockers: ['archetype_verifier_stale', 'seat_evidence_stale'] });
    expect(assessFreshness({ ...freshInput.freshness, max_age_hours: -1 }, asOf))
      .toEqual({ fresh: false, blockers: ['archetype_verifier_stale', 'seat_evidence_stale'] });
    expect(assessFreshness({ ...freshInput.freshness, max_age_hours: 26 }, asOf))
      .toEqual({ fresh: true, blockers: [] });
  });
  test('rolls back supplied keys in order and accepts only explicit idempotency', async () => {
    const calls: string[] = [];
    const outcomes = await rollbackCampaignActions(['one', 'two'], async (operation) => operation(), async (key) => {
      calls.push(key); return [{ rolled_back: key === 'one', detail: key === 'one' ? 'rolled back' : 'idempotent: already rolled back' }];
    });
    expect(calls).toEqual(['one', 'two']); expect(outcomes).toHaveLength(2);
  });
});

describe('#1142 pipeline-boundary seat evidence', () => {
  test('derives a verified zero-opportunity window and keeps the seat unblocked', () => {
    const expected = expectedCounterfactualSignal(0, 0);
    const action = classifySeat({ ...seat, matched_trades: 0, evidence: { ...evidence, matched: 0, unmatched_bt: 0, expected_counterfactual_signal: expected, signal_emitted: null, expected_gate_blocked: false, live_orders: 0, broker_fills: 0, nt_fills: 0, reconciled_fills: 0 } }, asOf);
    expect(expected).toBe(false); expect(action).toMatchObject({ classification: 'no_counterfactual_signal', disposition: 'keep' }); expect(action.disposition).not.toBe('blocked');
  });
  test('classifies an expected signal that was not emitted', () => {
    expect(classifySeat({ ...seat, evidence: { ...evidence, expected_counterfactual_signal: true, signal_emitted: false } }, asOf)).toMatchObject({ classification: 'signal_not_emitted', disposition: 'keep' });
  });
  test('classifies a current gate block before the order-not-sent fallback', () => {
    expect(classifySeat({ ...seat, evidence: { ...evidence, expected_counterfactual_signal: true, signal_emitted: true, expected_gate_blocked: true, live_orders: 0 } }, asOf)).toMatchObject({ classification: 'expected_gate_block', disposition: 'keep' });
  });
  test('keeps missing verifier evidence unknown and blocked', () => {
    const expected = expectedCounterfactualSignal(null, null);
    expect(expected).toBeNull();
    expect(classifySeat({ ...seat, matched_trades: 0, evidence: { ...evidence, execution_status: 'verifying', t0_count: 0, expected_counterfactual_signal: expected, signal_emitted: null, expected_gate_blocked: false, live_orders: 0, broker_fills: 0, nt_fills: 0, reconciled_fills: 0, matched: null, unmatched_bt: null, unmatched_live: null } }, asOf)).toMatchObject({ classification: 'unknown_degraded', disposition: 'blocked' });
  });
  test('derives the counterfactual only when verifier coverage exists', () => {
    expect(expectedCounterfactualSignal(null, null)).toBeNull(); expect(expectedCounterfactualSignal(0, 0)).toBe(false); expect(expectedCounterfactualSignal(0, 1)).toBe(true);
  });
});

describe('#1214 lane-over-capacity migration allowlists', () => {
  test('widens both table checks and both plan-body function allowlists', async () => {
    const migration = await Bun.file(
      new URL('../migrate_2026-07-23_evidence_velocity_lane_over_capacity.sql', import.meta.url),
    ).text();
    const allocationsCheck = migration.match(
      /ADD CONSTRAINT evidence_velocity_target_allocations_blocker_known_check[\s\S]*?;/,
    )?.[0] ?? '';
    const blockersCheck = migration.match(
      /ADD CONSTRAINT evidence_velocity_target_blockers_blocker_known_check[\s\S]*?;/,
    )?.[0] ?? '';
    const fn = migration.match(
      /CREATE OR REPLACE FUNCTION assert_evidence_velocity_plan_body_valid\(p_body jsonb\) RETURNS void AS \$\$[\s\S]*?END \$\$ LANGUAGE plpgsql;/,
    )?.[0] ?? '';
    const targetAllowlist = fn.match(
      /jsonb_array_elements\(a->'blockers'\)[\s\S]*?NOT IN \([\s\S]*?\)\s*\)/,
    )?.[0] ?? '';
    const laneAllowlist = fn.match(
      /l->>'blocker' NOT IN \([\s\S]*?\)/,
    )?.[0] ?? '';
    expect(allocationsCheck).toContain("'lane_over_capacity'");
    expect(blockersCheck).toContain("'lane_over_capacity'");
    for (const allowlist of [targetAllowlist, laneAllowlist]) {
      expect(allowlist).toContain("'lane_over_capacity'");
      expect(allowlist).toContain("'research_cap'");
    }
  });
});

describe('#1099 lane-ledger-divergence migration allowlists', () => {
  test('widens both table checks and both plan-body function allowlists', async () => {
    const migration = await Bun.file(
      new URL('../migrate_2026-08-05_evidence_velocity_lane_ledger_divergence.sql', import.meta.url),
    ).text();
    expect((migration.match(/'lane_ledger_divergence'/g) ?? [])).toHaveLength(4);
    expect(migration).toContain('SELECT current_database(), inet_server_port();');
  });
});
