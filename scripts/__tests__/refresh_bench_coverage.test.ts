import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import {
  coverageCandidateIsPlannable,
  coverageCandidateCanAccrue,
  coverageTargetFromVerdict,
  loadCoverageRegimeCapacity,
  orderCoverageDemandForDigest,
  pickLeastLoadedAttributionFirm,
  planCoverageEnrollment,
  planDepthStackEnrollment,
  type ArchetypeTarget,
  type Candidate,
  type CoverageCandidate,
  type DiversitySnapshot,
  type NearVerifiedArchetype,
} from '../refresh_bench.ts';

function makeTarget(overrides: Partial<ArchetypeTarget> & Pick<ArchetypeTarget, 'akey'>): ArchetypeTarget {
  return {
    akey: overrides.akey,
    instrumentId: overrides.instrumentId ?? 'ES.v.0',
    discoveryVolume: overrides.discoveryVolume ?? 100,
    currentDistinctBenchWinners: overrides.currentDistinctBenchWinners ?? 0,
    regimeVerdict: overrides.regimeVerdict ?? 'reachable',
    gatesRemaining: overrides.gatesRemaining ?? 5,
    verifiedSeatsRemaining: overrides.verifiedSeatsRemaining,
  };
}

function makeCandidate(overrides: Partial<{
  winner_id: string;
  akey: string;
  firm: string;
  score: number;
  expected_weekly_trades: number | null;
}>): CoverageCandidate {
  return {
    winner_id: overrides.winner_id ?? 'WIN_X',
    firm: overrides.firm ?? 'apex',
    phase: 'pa',
    backtest_expectancy_per_trade: 5,
    backtest_pa_score_at_enrollment: 0.9,
    backtest_eval_score_at_enrollment: 0.9,
    backtest_training_end_date: '2026-04-01',
    expected_weekly_trades: overrides.expected_weekly_trades === undefined ? 10 : overrides.expected_weekly_trades,
    instrument_id: 'ES.v.0',
    strategy_type_id: 'orb',
    score: overrides.score ?? 100,
    akey: overrides.akey ?? 'ES|standard|stop_breakout|mid',
  };
}

function makeDepthCandidate(overrides: Partial<{
  winner_id: string;
  instrument_id: string;
  strategy_type_id: string;
  score: number;
  archetype_key: string;
}> = {}): Candidate {
  return {
    winner_id: overrides.winner_id ?? 'WIN_X',
    firm: 'apex',
    phase: 'eval',
    backtest_expectancy_per_trade: 5,
    backtest_pa_score_at_enrollment: 0.9,
    backtest_eval_score_at_enrollment: 0.9,
    backtest_training_end_date: '2026-04-01',
    expected_weekly_trades: 10,
    instrument_id: overrides.instrument_id ?? 'ES.v.0',
    strategy_type_id: overrides.strategy_type_id ?? 'trend',
    score: overrides.score ?? 100,
    archetype_key: overrides.archetype_key ?? 'ES|standard|type:trend|mid',
  };
}

function emptyDepthSnap(): DiversitySnapshot {
  return {
    enrolledWinnerIds: new Set<string>(),
    instrumentCount: new Map<string, number>(),
    strategyTypeCount: new Map<string, number>(),
    benchRows: [],
  };
}

function nearVerified(...keys: string[]): Map<string, NearVerifiedArchetype> {
  return new Map(keys.map((akey) => [akey, { akey, pooled_matched: 100, pooled_t0: 0 }]));
}

describe('planCoverageEnrollment — globally capacity-ranked coverage', () => {
  test('prefers the last contributor over a higher-volume equal-gate target', () => {
    const plan = planCoverageEnrollment({
      targets: [
        makeTarget({ akey: 'NEAR', discoveryVolume: 1, gatesRemaining: 1, verifiedSeatsRemaining: 1 }),
        makeTarget({ akey: 'FAR', discoveryVolume: 999, gatesRemaining: 1, verifiedSeatsRemaining: 3 }),
      ],
      validatedCandidates: [makeCandidate({ akey: 'NEAR', winner_id: 'N' }), makeCandidate({ akey: 'FAR', winner_id: 'F' })],
      verificationSeatCapacity: 1, quorum: 3,
    });
    expect(plan.picks).toEqual([{ akey: 'NEAR', winner_id: 'N' }]);
  });

  test('prefers evidence-window viable candidates, but retains slower research supply', () => {
    const plan = planCoverageEnrollment({
      targets: [makeTarget({ akey: 'A' })],
      validatedCandidates: [
        makeCandidate({ akey: 'A', winner_id: 'SLOW', score: 999, expected_weekly_trades: 0.25 }),
        makeCandidate({ akey: 'A', winner_id: 'FAST', score: 1, expected_weekly_trades: 10 }),
        makeCandidate({ akey: 'A', winner_id: 'UNKNOWN', score: 2, expected_weekly_trades: null }),
      ],
      verificationSeatCapacity: 3, quorum: 3,
    });
    expect(plan.picks.map(p => p.winner_id)).toEqual(['FAST', 'SLOW', 'UNKNOWN']);
    expect(coverageCandidateCanAccrue(10 * 7 / 90)).toBe(true);
    for (const rate of [null, 0, -1, NaN, Infinity, 0.25]) expect(coverageCandidateCanAccrue(rate)).toBe(false);
  });

  test('fills physical global capacity even when every per-firm quota would be exhausted', () => {
    const plan = planCoverageEnrollment({
      targets: [
        makeTarget({ akey: 'HIGH', discoveryVolume: 100 }),
        makeTarget({ akey: 'LOW', discoveryVolume: 10 }),
      ],
      validatedCandidates: [
        makeCandidate({ winner_id: 'H1', akey: 'HIGH', score: 1 }),
        makeCandidate({ winner_id: 'H2', akey: 'HIGH', score: 0.9 }),
        makeCandidate({ winner_id: 'L1', akey: 'LOW', score: 999 }),
      ],
      // This is physical verification-seat capacity; no firm quota belongs here.
      verificationSeatCapacity: 3,
      quorum: 2,
    });
    expect(plan.picks).toEqual([
      { winner_id: 'H1', akey: 'HIGH' },
      { winner_id: 'H2', akey: 'HIGH' },
      { winner_id: 'L1', akey: 'LOW' },
    ]);
  });

  test('orders uncovered keys by discovery volume before candidate score and has no firm axis', () => {
    const plan = planCoverageEnrollment({
      targets: [
        makeTarget({ akey: 'COVERED', discoveryVolume: 999, currentDistinctBenchWinners: 2 }),
        makeTarget({ akey: 'UNcovered-low', discoveryVolume: 10 }),
        makeTarget({ akey: 'UNcovered-high', discoveryVolume: 100 }),
      ],
      validatedCandidates: [
        makeCandidate({ winner_id: 'LOW', akey: 'UNcovered-low', score: 1000 }),
        makeCandidate({ winner_id: 'HIGH', akey: 'UNcovered-high', score: 1 }),
      ],
      verificationSeatCapacity: 2,
      quorum: 1,
    });
    expect(plan.picks.map((pick) => pick.akey)).toEqual(['UNcovered-high', 'UNcovered-low']);
    expect(plan.picks.every((pick) => !('firm' in pick))).toBe(true);
  });

  test('preserves uniqueness and reports physical capacity starvation', () => {
    const plan = planCoverageEnrollment({
      targets: [makeTarget({ akey: 'A', discoveryVolume: 50 })],
      validatedCandidates: [
        makeCandidate({ winner_id: 'DUP', akey: 'A', score: 100 }),
        makeCandidate({ winner_id: 'DUP', akey: 'A', score: 90 }),
        makeCandidate({ winner_id: 'NEXT', akey: 'A', score: 80 }),
      ],
      verificationSeatCapacity: 1,
      quorum: 2,
    });
    expect(plan.picks).toEqual([{ winner_id: 'DUP', akey: 'A' }]);
    expect(plan.demand[0]?.reason).toBe('capacity_starved');
  });

  test('retains quorum math and distinguishes candidate supply from capacity', () => {
    const supplied = planCoverageEnrollment({
      targets: [makeTarget({ akey: 'A', discoveryVolume: 50, currentDistinctBenchWinners: 1 })],
      validatedCandidates: [
        makeCandidate({ winner_id: 'A1', akey: 'A', score: 100 }),
        makeCandidate({ winner_id: 'A2', akey: 'A', score: 90 }),
      ],
      verificationSeatCapacity: 2,
      quorum: 3,
    });
    expect(supplied.picks.map((pick) => pick.winner_id)).toEqual(['A1', 'A2']);
    expect(supplied.demand).toEqual([]);

    const unavailable = planCoverageEnrollment({
      targets: [makeTarget({ akey: 'B', discoveryVolume: 10 })],
      validatedCandidates: [],
      verificationSeatCapacity: 99,
      quorum: 1,
    });
    expect(unavailable.demand[0]?.reason).toBe('no_validated_supply');
  });

  test('is deterministic across equal discovery-volume keys', () => {
    const input = {
      targets: [
        makeTarget({ akey: 'B', discoveryVolume: 50 }),
        makeTarget({ akey: 'A', discoveryVolume: 50 }),
      ],
      validatedCandidates: [
        makeCandidate({ winner_id: 'B2', akey: 'B', score: 100 }),
        makeCandidate({ winner_id: 'B1', akey: 'B', score: 100 }),
        makeCandidate({ winner_id: 'A1', akey: 'A', score: 100 }),
      ],
      verificationSeatCapacity: 2,
      quorum: 1,
    };
    expect(planCoverageEnrollment(input)).toEqual(planCoverageEnrollment(input));
    expect(planCoverageEnrollment(input).picks).toEqual([
      { winner_id: 'A1', akey: 'A' },
      { winner_id: 'B1', akey: 'B' },
    ]);
  });

  test('records regime-capped demand without seating an unreachable target', () => {
    const plan = planCoverageEnrollment({
      targets: [makeTarget({ akey: 'YM', discoveryVolume: 999, regimeVerdict: 'capped', gatesRemaining: 1 })],
      validatedCandidates: [makeCandidate({ winner_id: 'YM1', akey: 'YM' })],
      verificationSeatCapacity: 1,
      quorum: 1,
    });
    expect(plan.picks).toEqual([]);
    expect(plan.demand).toEqual([expect.objectContaining({ akey: 'YM', reason: 'regime_capped', shortfall: 1 })]);
  });

  test('seats an unmeasured target but reports bootstrap state outside unmet demand', () => {
    const plan = planCoverageEnrollment({
      targets: [makeTarget({ akey: 'NEW', regimeVerdict: 'unmeasured', gatesRemaining: 1 })],
      validatedCandidates: [makeCandidate({ winner_id: 'NEW1', akey: 'NEW' })],
      verificationSeatCapacity: 1,
      quorum: 1,
    });
    expect(plan.picks).toEqual([{ winner_id: 'NEW1', akey: 'NEW' }]);
    expect(plan.demand).toEqual([]);
    expect(plan.capacityUnmeasured).toEqual(['NEW']);
  });

  test('keeps unmeasured targets visible without duplicate or satisfied demand rows', () => {
    const plan = planCoverageEnrollment({
      targets: [
        makeTarget({ akey: 'NO_SUPPLY', regimeVerdict: 'unmeasured' }),
        makeTarget({ akey: 'ALREADY_SEATED', regimeVerdict: 'unmeasured', currentDistinctBenchWinners: 1 }),
      ],
      validatedCandidates: [],
      verificationSeatCapacity: 1,
      quorum: 1,
    });
    expect(plan.capacityUnmeasured).toEqual(['ALREADY_SEATED', 'NO_SUPPLY']);
    expect(plan.demand).toEqual([expect.objectContaining({ akey: 'NO_SUPPLY', shortfall: 1, reason: 'no_validated_supply' })]);
    expect(new Set(plan.demand.map((row) => row.akey)).size).toBe(plan.demand.length);
    expect(plan.demand.every((row) => row.shortfall > 0)).toBe(true);
  });

  test('keeps an under-sampled one-bucket target seatable', () => {
    const target = coverageTargetFromVerdict({
      akey: 'SHORT_HISTORY',
      instrumentId: 'ZN.v.0',
      discoveryVolume: 100,
      currentDistinctBenchWinners: 0,
      capacity: { sessions: 19, distinctRegimes: 1, buckets: { low_vol: 19 }, minorityShare: 0 },
      verdict: undefined,
    });
    expect(target?.regimeVerdict).toBe('unmeasured');
    expect(planCoverageEnrollment({
      targets: [target!],
      validatedCandidates: [makeCandidate({ winner_id: 'SHORT_1', akey: 'SHORT_HISTORY' })],
      verificationSeatCapacity: 1,
      quorum: 1,
    }).picks).toEqual([{ winner_id: 'SHORT_1', akey: 'SHORT_HISTORY' }]);
  });

  test('archetype evidence promotes ES despite an instrument-level capped prediction', () => {
    const esCapacity = {
      sessions: 71,
      distinctRegimes: 2,
      buckets: { low_vol: 68, trend: 3 },
      minorityShare: 3 / 71,
    };
    const verdict = (pooled_regimes: number) => ({
      status: 'archetype_unverified',
      verified_seats: 1,
      pooled_regimes,
      pooled_matched: 77,
      distinct_seats: 1,
      every_contributor_t0_zero: true,
    });
    const demonstrated = coverageTargetFromVerdict({
      akey: 'ES|standard|stop_breakout|tight',
      instrumentId: 'ES.v.0',
      discoveryVolume: 77,
      currentDistinctBenchWinners: 1,
      capacity: esCapacity,
      verdict: verdict(3),
    });
    const notYetDemonstrated = coverageTargetFromVerdict({
      akey: 'ES|standard|type:trend_mtf|mid',
      instrumentId: 'ES.v.0',
      discoveryVolume: 77,
      currentDistinctBenchWinners: 0,
      capacity: esCapacity,
      verdict: verdict(1),
    });

    expect(demonstrated?.regimeVerdict).toBe('reachable');
    expect(notYetDemonstrated?.regimeVerdict).toBe('capped');
    const plan = planCoverageEnrollment({
      targets: [demonstrated!, notYetDemonstrated!],
      validatedCandidates: [
        makeCandidate({ winner_id: 'ES_DEMONSTRATED', akey: demonstrated!.akey }),
        makeCandidate({ winner_id: 'ES_NOT_DEMONSTRATED', akey: notYetDemonstrated!.akey }),
      ],
      verificationSeatCapacity: 1,
      quorum: 3,
    });
    expect(plan.picks).toEqual([{ winner_id: 'ES_DEMONSTRATED', akey: demonstrated!.akey }]);
    expect(plan.demand).toContainEqual(expect.objectContaining({
      akey: notYetDemonstrated!.akey,
      reason: 'regime_capped',
    }));
  });

  test('omits an at-quorum regime-capped target from demand', () => {
    const plan = planCoverageEnrollment({
      targets: [makeTarget({
        akey: 'YM|standard|stop_breakout|wide',
        currentDistinctBenchWinners: 3,
        regimeVerdict: 'capped',
        gatesRemaining: 1,
        discoveryVolume: 246,
      })],
      validatedCandidates: [],
      verificationSeatCapacity: 1,
      quorum: 3,
    });
    expect(plan.demand).toEqual([]);
  });

  test('prioritizes one remaining certification gate over tenfold candidate supply', () => {
    const plan = planCoverageEnrollment({
      targets: [
        makeTarget({ akey: 'FAR', discoveryVolume: 1_000, gatesRemaining: 4 }),
        makeTarget({ akey: 'NEAR', discoveryVolume: 100, gatesRemaining: 1 }),
      ],
      validatedCandidates: [
        makeCandidate({ winner_id: 'FAR1', akey: 'FAR' }),
        makeCandidate({ winner_id: 'NEAR1', akey: 'NEAR' }),
      ],
      verificationSeatCapacity: 1,
      quorum: 1,
    });
    expect(plan.picks).toEqual([{ winner_id: 'NEAR1', akey: 'NEAR' }]);
  });

  test('counts the t0 gate and excludes an already-certified target', () => {
    const base = {
      instrumentId: 'ES.v.0',
      currentDistinctBenchWinners: 0,
      capacity: undefined,
    };
    const t0Failure = coverageTargetFromVerdict({
      ...base,
      akey: 'T0_FAILURE',
      discoveryVolume: 5,
      verdict: {
        status: 'archetype_unverified',
        pooled_matched: 60,
        pooled_regimes: 2,
        distinct_seats: 4,
        verified_seats: 4,
        every_contributor_t0_zero: false,
      },
    });
    const realGate = coverageTargetFromVerdict({
      ...base,
      akey: 'REAL_GATE',
      discoveryVolume: 900,
      verdict: {
        status: 'archetype_unverified',
        pooled_matched: 19,
        pooled_regimes: 2,
        distinct_seats: 4,
        verified_seats: 4,
        every_contributor_t0_zero: true,
      },
    });
    expect(t0Failure?.gatesRemaining).toBe(1);
    expect(realGate?.gatesRemaining).toBe(1);
    expect(planCoverageEnrollment({
      targets: [t0Failure!, realGate!],
      validatedCandidates: [
        makeCandidate({ winner_id: 'T0', akey: 'T0_FAILURE' }),
        makeCandidate({ winner_id: 'REAL', akey: 'REAL_GATE' }),
      ],
      verificationSeatCapacity: 1,
      quorum: 1,
    }).picks).toEqual([{ winner_id: 'REAL', akey: 'REAL_GATE' }]);

    const certified = coverageTargetFromVerdict({
      ...base,
      akey: 'CERTIFIED',
      discoveryVolume: 100,
      verdict: {
        status: 'archetype_verified',
        pooled_matched: 60,
        pooled_regimes: 2,
        distinct_seats: 4,
        verified_seats: 4,
        every_contributor_t0_zero: true,
      },
    });
    expect(certified).toBeNull();
    expect(planCoverageEnrollment({
      targets: certified === null ? [] : [certified],
      validatedCandidates: [makeCandidate({ winner_id: 'CERTIFIED_WINNER', akey: 'CERTIFIED' })],
      verificationSeatCapacity: 1,
      quorum: 1,
    }).picks).toEqual([]);
  });

  test('continues with unmeasured targets after a capacity-load failure', async () => {
    const reported: unknown[] = [];
    const capacity = await loadCoverageRegimeCapacity(
      async () => { throw new Error('live_bars unavailable'); },
      (error) => reported.push(error),
    );
    const target = coverageTargetFromVerdict({
      akey: 'FAIL_OPEN',
      instrumentId: 'ES.v.0',
      discoveryVolume: 100,
      currentDistinctBenchWinners: 0,
      capacity: capacity.get('ES.v.0'),
      verdict: undefined,
    });
    expect(reported).toHaveLength(1);
    expect(target?.regimeVerdict).toBe('unmeasured');
    expect(planCoverageEnrollment({
      targets: [target!],
      validatedCandidates: [makeCandidate({ winner_id: 'FAIL_OPEN_1', akey: 'FAIL_OPEN' })],
      verificationSeatCapacity: 1,
      quorum: 1,
    }).picks).toEqual([{ winner_id: 'FAIL_OPEN_1', akey: 'FAIL_OPEN' }]);
  });

  test('puts actionable demand ahead of regime-only telemetry in the digest window', () => {
    const demand = [
      { akey: 'CAPPED_A', discoveryVolume: 1, have: 0, need: 1, validatedSupply: 1, shortfall: 1, reason: 'regime_capped' as const },
      { akey: 'ACTIONABLE', discoveryVolume: 1, have: 0, need: 1, validatedSupply: 0, shortfall: 1, reason: 'no_validated_supply' as const },
      { akey: 'CAPPED_B', discoveryVolume: 1, have: 0, need: 1, validatedSupply: 1, shortfall: 1, reason: 'regime_capped' as const },
    ];
    expect(orderCoverageDemandForDigest(demand).slice(0, 3).map((row) => row.reason)).toEqual([
      'no_validated_supply', 'regime_capped', 'regime_capped',
    ]);
  });

  test('preserves planner priority within actionable digest demand', () => {
    // Incoming order is the planner's gatesRemaining-then-discoveryVolume ranking.
    const demand = [
      { akey: 'Z_NEAR_CERTIFICATION', discoveryVolume: 900, have: 0, need: 1, validatedSupply: 0, shortfall: 1, reason: 'no_validated_supply' as const },
      { akey: 'A_FAR', discoveryVolume: 10, have: 0, need: 1, validatedSupply: 0, shortfall: 1, reason: 'no_validated_supply' as const },
      { akey: 'B_FAR', discoveryVolume: 10, have: 0, need: 1, validatedSupply: 0, shortfall: 1, reason: 'no_validated_supply' as const },
      { akey: 'C_FAR', discoveryVolume: 10, have: 0, need: 1, validatedSupply: 0, shortfall: 1, reason: 'no_validated_supply' as const },
    ];
    const topThree = orderCoverageDemandForDigest(demand).slice(0, 3).map((row) => row.akey);
    expect(topThree).toEqual(['Z_NEAR_CERTIFICATION', 'A_FAR', 'B_FAR']);
    expect(topThree).toContain('Z_NEAR_CERTIFICATION');
  });

  test('attribution selection is post-plan label balancing, never a capacity constraint', () => {
    const loads = new Map([['apex', 8], ['goat', 8], ['tradeify', 1]]);
    expect(pickLeastLoadedAttributionFirm(loads)).toBe('tradeify');
    loads.set('tradeify', 8);
    expect(pickLeastLoadedAttributionFirm(loads)).toBe('apex');
  });
});

describe('#1121 enrollment safety contracts', () => {
  const source = readFileSync(new URL('../refresh_bench.ts', import.meta.url), 'utf8');

  test('all enrollment candidate/snapshot run joins are scoped to the winner mode', () => {
    const modeJoin = 'AND r.optimization_mode = w.winner_mode';
    expect(source.split(modeJoin).length - 1).toBeGreaterThanOrEqual(4);
  });

  test('coverage uses the shared atomic two-ledger helper and marks its own scope', () => {
    const helperStart = source.indexOf('async function enrollCandidateIntoVerifiedFreeSeat');
    const helperEnd = source.indexOf('async function tryEnrollOne', helperStart);
    const helper = source.slice(helperStart, helperEnd);
    expect(helper).toContain('await sql.begin');
    expect(helper).toContain('INSERT INTO forward_test_bench');
    expect(helper).toContain('INSERT INTO live_strategies');
    expect(helper).toContain('ON CONFLICT (winner_id, sim_account_id)');
    expect(source).toContain("{ seat, enrollmentScope: 'coverage' }");
    expect(source).toContain("AND enrollment_scope <> 'coverage'");
  });
});

describe("coverageCandidateIsPlannable (guard pre-filter)", () => {
  const DAY = 24 * 60 * 60 * 1000;
  const now = Date.parse("2026-06-10T05:00:00Z");
  test("look-ahead: backtest_end inside (or at) the 14d window is NOT plannable; older is", () => {
    expect(coverageCandidateIsPlannable(new Date(now - 13 * DAY), null, false, now)).toBe(false);
    expect(coverageCandidateIsPlannable(new Date(now - 14 * DAY), null, false, now)).toBe(false); // >= boundary, mirrors guard
    expect(coverageCandidateIsPlannable(new Date(now - 15 * DAY), null, false, now)).toBe(true);
    expect(coverageCandidateIsPlannable(null, null, false, now)).toBe(true);
  });
  test("contract roll: roll within (or at) now+14d blocks; later/NULL passes; allowRollTest overrides", () => {
    const oldEnd = new Date(now - 30 * DAY);
    expect(coverageCandidateIsPlannable(oldEnd, new Date(now + 1 * DAY), false, now)).toBe(false);
    expect(coverageCandidateIsPlannable(oldEnd, new Date(now + 14 * DAY), false, now)).toBe(false); // <= boundary
    expect(coverageCandidateIsPlannable(oldEnd, new Date(now + 15 * DAY), false, now)).toBe(true);
    expect(coverageCandidateIsPlannable(oldEnd, null, false, now)).toBe(true);
    expect(coverageCandidateIsPlannable(oldEnd, new Date(now + 1 * DAY), true, now)).toBe(true); // override
  });
  test("roll-blocked high-volume candidates no longer starve plannable picks (the 2026-06-10 roll-week regression shape)", () => {
    // One physical verification seat. Higher-score candidate would be roll-blocked; pre-filter
    // removes it from the pool BEFORE planning, so the plannable one gets the slot.
    const mk = (id: string, akey: string, score: number): CoverageCandidate => ({
      winner_id: id, firm: "", phase: "pa", backtest_expectancy_per_trade: 1,
      backtest_pa_score_at_enrollment: score, backtest_eval_score_at_enrollment: score,
      backtest_training_end_date: "2026-05-01", expected_weekly_trades: 5,
      instrument_id: "X.v.0", strategy_type_id: "orb", score, akey,
    });
    const pool = [mk("PLANNABLE", "GC|standard|stop_breakout|wide", 50)];
    const plan = planCoverageEnrollment({
      targets: [
        makeTarget({ akey: "NG|micro|limit_scalp|wide", discoveryVolume: 500 }),
        makeTarget({ akey: "GC|standard|stop_breakout|wide", discoveryVolume: 84, currentDistinctBenchWinners: 2 }),
      ],
      validatedCandidates: pool, // roll-blocked NG candidate already filtered OUT
      verificationSeatCapacity: 1,
      quorum: 3,
    });
    expect(plan.picks).toEqual([{ winner_id: "PLANNABLE", akey: "GC|standard|stop_breakout|wide" }]);
  });
});

describe('planDepthStackEnrollment — issue #988 bounded reservation', () => {
  test('reserved near-verified picks are ordered before normal picks', () => {
    const near = 'ES|standard|type:trend_mtf|mid';
    const plan = planDepthStackEnrollment({
      candidates: [
        makeDepthCandidate({ winner_id: 'NORMAL_HIGH', score: 500, archetype_key: 'NQ|standard|type:orb|mid', instrument_id: 'NQ.v.0', strategy_type_id: 'orb' }),
        makeDepthCandidate({ winner_id: 'RESERVED_A', score: 100, archetype_key: near, instrument_id: 'ES.v.0', strategy_type_id: 'trend_mtf' }),
        makeDepthCandidate({ winner_id: 'RESERVED_B', score: 90, archetype_key: near, instrument_id: 'CL.v.0', strategy_type_id: 'donchian' }),
        makeDepthCandidate({ winner_id: 'RESERVED_C', score: 80, archetype_key: near, instrument_id: 'YM.v.0', strategy_type_id: 'mr' }),
        makeDepthCandidate({ winner_id: 'NORMAL_A', score: 70, archetype_key: 'GC|standard|type:orb|mid', instrument_id: 'GC.v.0', strategy_type_id: 'orb' }),
      ],
      snap: emptyDepthSnap(), slotsToFill: 10, targetBenchSize: 10, nearVerified: nearVerified(near),
    });

    expect(plan.reservedTarget).toBe(3);
    expect(plan.reservedPicks.map((p) => p.winner_id)).toEqual(['RESERVED_A', 'RESERVED_B', 'RESERVED_C']);
    expect(plan.normalPicks[0]?.winner_id).toBe('NORMAL_HIGH');
  });

  test('short near-verified supply spills unused reserved capacity to the normal picker', () => {
    const near = 'ES|standard|type:trend_mtf|mid';
    const normal = Array.from({ length: 9 }, (_, i) => makeDepthCandidate({
      winner_id: `NORMAL_${i}`, score: 200 - i, archetype_key: `N${i}|standard|type:normal${i}|mid`,
      instrument_id: `I${i}.v.0`, strategy_type_id: `type${i}`,
    }));
    const plan = planDepthStackEnrollment({
      candidates: [makeDepthCandidate({ winner_id: 'ONLY_RESERVED', archetype_key: near, instrument_id: 'ES.v.0', strategy_type_id: 'trend_mtf' }), ...normal],
      snap: emptyDepthSnap(), slotsToFill: 10, targetBenchSize: 10, nearVerified: nearVerified(near),
    });

    expect(plan.reservedPicks.map((p) => p.winner_id)).toEqual(['ONLY_RESERVED']);
    expect(plan.spillover).toBe(2);
    expect(plan.normalPicks).toHaveLength(9);
    expect(plan.normalPicks.map((p) => p.winner_id)).toContain('NORMAL_0');
  });

  test('reserved selection obeys both instrument and strategy-type caps', () => {
    const nearA = 'ES|standard|type:trend|mid';
    const nearB = 'NQ|standard|type:trend|mid';
    const nearC = 'CL|standard|type:orb|mid';
    const plan = planDepthStackEnrollment({
      candidates: [
        makeDepthCandidate({ winner_id: 'ES_TREND_1', score: 100, archetype_key: nearA, instrument_id: 'ES.v.0', strategy_type_id: 'trend' }),
        makeDepthCandidate({ winner_id: 'ES_TREND_2', score: 99, archetype_key: nearA, instrument_id: 'ES.v.0', strategy_type_id: 'trend' }),
        makeDepthCandidate({ winner_id: 'NQ_TREND', score: 98, archetype_key: nearB, instrument_id: 'NQ.v.0', strategy_type_id: 'trend' }),
        makeDepthCandidate({ winner_id: 'CL_ORB', score: 97, archetype_key: nearC, instrument_id: 'CL.v.0', strategy_type_id: 'orb' }),
      ],
      snap: emptyDepthSnap(), slotsToFill: 10, targetBenchSize: 10, nearVerified: nearVerified(nearA, nearB, nearC),
    });

    expect(plan.reservedPicks.map((p) => p.winner_id)).toEqual(['ES_TREND_1', 'CL_ORB']);
    expect(new Set(plan.reservedPicks.map((p) => p.instrument_id)).size).toBe(plan.reservedPicks.length);
    expect(new Set(plan.reservedPicks.map((p) => p.strategy_type_id)).size).toBe(plan.reservedPicks.length);
  });

  test('non-reserved remainder retains the existing diversified selection shape', () => {
    const candidates = Array.from({ length: 6 }, (_, i) => makeDepthCandidate({
      winner_id: `DIVERSE_${i}`, score: 100 - i, archetype_key: `A${i}`,
      instrument_id: `I${i}.v.0`, strategy_type_id: `T${i}`,
    }));
    const plan = planDepthStackEnrollment({
      candidates, snap: emptyDepthSnap(), slotsToFill: 6, targetBenchSize: 20, nearVerified: new Map(),
    });

    expect(plan.reservedPicks).toEqual([]);
    expect(plan.spillover).toBe(2);
    expect(plan.normalPicks.map((p) => p.winner_id)).toEqual(candidates.map((p) => p.winner_id));
  });

  test('missing or empty shadow evidence is benign and deterministic', () => {
    const input = {
      candidates: [
        makeDepthCandidate({ winner_id: 'A', archetype_key: 'A', instrument_id: 'A.v.0', strategy_type_id: 'a' }),
        makeDepthCandidate({ winner_id: 'B', archetype_key: 'B', instrument_id: 'B.v.0', strategy_type_id: 'b', score: 90 }),
      ],
      snap: emptyDepthSnap(), slotsToFill: 4, targetBenchSize: 10, nearVerified: new Map<string, NearVerifiedArchetype>(),
    };
    expect(planDepthStackEnrollment(input)).toEqual(planDepthStackEnrollment(input));
    expect(planDepthStackEnrollment(input).reservedPicks).toEqual([]);
    expect(planDepthStackEnrollment(input).normalPicks.map((p) => p.winner_id)).toEqual(['A', 'B']);
  });

  test('a cross-firm-enrolled winner is excluded from BOTH reserved and normal picks (#406 parity)', () => {
    // Regression guard: the planner must honor the incoming cross-firm ledger so a
    // winner already picked/enrolled on another firm this run is never cloned onto a
    // second firm's bench. enrollFirm registers each firm's picks into the shared
    // ledger; the planner's job is to respect it.
    const near = 'ES|standard|type:trend_mtf|mid';
    const plan = planDepthStackEnrollment({
      candidates: [
        makeDepthCandidate({ winner_id: 'ALREADY_ELSEWHERE', score: 500, archetype_key: near, instrument_id: 'ES.v.0', strategy_type_id: 'trend_mtf' }),
        makeDepthCandidate({ winner_id: 'FRESH_RESERVED', score: 100, archetype_key: near, instrument_id: 'CL.v.0', strategy_type_id: 'donchian' }),
        makeDepthCandidate({ winner_id: 'FRESH_NORMAL', score: 90, archetype_key: 'NQ|standard|type:orb|mid', instrument_id: 'NQ.v.0', strategy_type_id: 'orb' }),
      ],
      snap: emptyDepthSnap(),
      slotsToFill: 10,
      targetBenchSize: 10,
      nearVerified: nearVerified(near),
      crossFirmEnrolledWinnerIds: new Set(['ALREADY_ELSEWHERE']),
    });

    const allPicked = [...plan.reservedPicks, ...plan.normalPicks].map((p) => p.winner_id);
    expect(allPicked).not.toContain('ALREADY_ELSEWHERE');
    expect(plan.reservedPicks.map((p) => p.winner_id)).toEqual(['FRESH_RESERVED']);
    expect(allPicked).toContain('FRESH_NORMAL');
  });
});
