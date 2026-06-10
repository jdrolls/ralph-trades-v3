import { describe, expect, test } from 'bun:test';
import { planCoverageEnrollment, type CoverageCandidate } from '../refresh_bench.ts';

function makeCandidate(overrides: Partial<{
  winner_id: string;
  akey: string;
  firm: string;
  score: number;
}>): CoverageCandidate {
  return {
    winner_id: overrides.winner_id ?? 'WIN_X',
    firm: overrides.firm ?? 'apex',
    phase: 'pa',
    backtest_expectancy_per_trade: 5,
    backtest_pa_score_at_enrollment: 0.9,
    backtest_eval_score_at_enrollment: 0.9,
    backtest_training_end_date: '2026-04-01',
    expected_weekly_trades: 10,
    instrument_id: 'ES.v.0',
    strategy_type_id: 'orb',
    score: overrides.score ?? 100,
    akey: overrides.akey ?? 'ES|standard|stop_breakout|mid',
  };
}

describe('planCoverageEnrollment — target ordering and quorum math', () => {
  test('marches below-quorum archetypes in discovery-volume order', () => {
    const plan = planCoverageEnrollment({
      targets: [
        { akey: 'LOW', discoveryVolume: 10, currentDistinctBenchWinners: 0 },
        { akey: 'HIGH', discoveryVolume: 100, currentDistinctBenchWinners: 0 },
      ],
      validatedCandidates: [
        makeCandidate({ winner_id: 'L1', akey: 'LOW', score: 100 }),
        makeCandidate({ winner_id: 'H1', akey: 'HIGH', score: 100 }),
      ],
      firmHeadroom: { apex: 2 },
      quorum: 1,
    });

    expect(plan.picks.map((p) => p.akey)).toEqual(['HIGH', 'LOW']);
  });

  test('have=1 and quorum=3 produces exactly two distinct picks', () => {
    const plan = planCoverageEnrollment({
      targets: [{ akey: 'A', discoveryVolume: 50, currentDistinctBenchWinners: 1 }],
      validatedCandidates: [
        makeCandidate({ winner_id: 'A1', akey: 'A', score: 100 }),
        makeCandidate({ winner_id: 'A2', akey: 'A', score: 90 }),
        makeCandidate({ winner_id: 'A3', akey: 'A', score: 80 }),
      ],
      firmHeadroom: { apex: 3 },
      quorum: 3,
    });

    expect(plan.picks.map((p) => p.winner_id)).toEqual(['A1', 'A2']);
    expect(new Set(plan.picks.map((p) => p.winner_id)).size).toBe(2);
    expect(plan.demand).toEqual([]);
  });

  test('at-quorum archetype is skipped entirely', () => {
    const plan = planCoverageEnrollment({
      targets: [{ akey: 'A', discoveryVolume: 50, currentDistinctBenchWinners: 3 }],
      validatedCandidates: [makeCandidate({ winner_id: 'A1', akey: 'A', score: 100 })],
      firmHeadroom: { apex: 1 },
      quorum: 3,
    });

    expect(plan.picks).toEqual([]);
    expect(plan.demand).toEqual([]);
  });
});

describe('planCoverageEnrollment — winner and firm assignment', () => {
  test('same winner cannot be picked twice across archetypes', () => {
    const plan = planCoverageEnrollment({
      targets: [
        { akey: 'A', discoveryVolume: 100, currentDistinctBenchWinners: 0 },
        { akey: 'B', discoveryVolume: 90, currentDistinctBenchWinners: 0 },
      ],
      validatedCandidates: [
        makeCandidate({ winner_id: 'SHARED', akey: 'A', score: 100 }),
        makeCandidate({ winner_id: 'SHARED', akey: 'B', score: 100 }),
      ],
      firmHeadroom: { apex: 2 },
      quorum: 1,
    });

    expect(plan.picks).toEqual([{ winner_id: 'SHARED', akey: 'A', firm: 'apex' }]);
    expect(plan.demand).toEqual([{
      akey: 'B',
      discoveryVolume: 90,
      have: 0,
      need: 1,
      validatedSupply: 1,
      shortfall: 1,
      reason: 'no_validated_supply',
    }]);
  });

  test('duplicate rows within one archetype still produce distinct winner picks only', () => {
    const plan = planCoverageEnrollment({
      targets: [{ akey: 'A', discoveryVolume: 50, currentDistinctBenchWinners: 0 }],
      validatedCandidates: [
        makeCandidate({ winner_id: 'DUP', akey: 'A', score: 100 }),
        makeCandidate({ winner_id: 'DUP', akey: 'A', score: 95 }),
        makeCandidate({ winner_id: 'NEXT', akey: 'A', score: 90 }),
      ],
      firmHeadroom: { apex: 2 },
      quorum: 2,
    });

    expect(plan.picks.map((p) => p.winner_id)).toEqual(['DUP', 'NEXT']);
  });

  test('uses largest remaining firm headroom with firm-name tie-break', () => {
    const plan = planCoverageEnrollment({
      targets: [{ akey: 'A', discoveryVolume: 50, currentDistinctBenchWinners: 0 }],
      validatedCandidates: [
        makeCandidate({ winner_id: 'A1', akey: 'A', score: 100 }),
        makeCandidate({ winner_id: 'A2', akey: 'A', score: 90 }),
        makeCandidate({ winner_id: 'A3', akey: 'A', score: 80 }),
      ],
      firmHeadroom: { a: 1, b: 3 },
      quorum: 3,
    });

    expect(plan.picks.map((p) => p.firm)).toEqual(['b', 'b', 'a']);
  });
});

describe('planCoverageEnrollment — demand', () => {
  test('records capacity_starved after partial seating when firm headroom runs out', () => {
    const plan = planCoverageEnrollment({
      targets: [{ akey: 'A', discoveryVolume: 50, currentDistinctBenchWinners: 0 }],
      validatedCandidates: [
        makeCandidate({ winner_id: 'A1', akey: 'A', score: 100 }),
        makeCandidate({ winner_id: 'A2', akey: 'A', score: 90 }),
      ],
      firmHeadroom: { apex: 1 },
      quorum: 2,
    });

    expect(plan.picks).toEqual([{ winner_id: 'A1', akey: 'A', firm: 'apex' }]);
    expect(plan.demand).toEqual([{
      akey: 'A',
      discoveryVolume: 50,
      have: 0,
      need: 2,
      validatedSupply: 2,
      shortfall: 1,
      reason: 'capacity_starved',
    }]);
  });

  test('records no_validated_supply after partial seating when candidates run out', () => {
    const plan = planCoverageEnrollment({
      targets: [{ akey: 'A', discoveryVolume: 50, currentDistinctBenchWinners: 0 }],
      validatedCandidates: [makeCandidate({ winner_id: 'A1', akey: 'A', score: 100 })],
      firmHeadroom: { apex: 3 },
      quorum: 3,
    });

    expect(plan.picks).toEqual([{ winner_id: 'A1', akey: 'A', firm: 'apex' }]);
    expect(plan.demand).toEqual([{
      akey: 'A',
      discoveryVolume: 50,
      have: 0,
      need: 3,
      validatedSupply: 1,
      shortfall: 2,
      reason: 'no_validated_supply',
    }]);
  });

  test('validatedSupply is the group size, not post-pick remaining', () => {
    const plan = planCoverageEnrollment({
      targets: [{ akey: 'A', discoveryVolume: 50, currentDistinctBenchWinners: 0 }],
      validatedCandidates: [
        makeCandidate({ winner_id: 'A1', akey: 'A', score: 100 }),
        makeCandidate({ winner_id: 'A2', akey: 'A', score: 90 }),
        makeCandidate({ winner_id: 'A3', akey: 'A', score: 80 }),
      ],
      firmHeadroom: { apex: 2 },
      quorum: 3,
    });

    expect(plan.picks.length).toBe(2);
    expect(plan.demand[0].validatedSupply).toBe(3);
    expect(plan.demand[0].shortfall).toBe(1);
  });

  test('empty inputs produce empty picks and sensible demand', () => {
    expect(planCoverageEnrollment({ targets: [], validatedCandidates: [], firmHeadroom: {}, quorum: 3 })).toEqual({
      picks: [],
      demand: [],
    });

    const noCandidatePlan = planCoverageEnrollment({
      targets: [{ akey: 'A', discoveryVolume: 10, currentDistinctBenchWinners: 0 }],
      validatedCandidates: [],
      firmHeadroom: { apex: 3 },
      quorum: 1,
    });
    expect(noCandidatePlan.picks).toEqual([]);
    expect(noCandidatePlan.demand[0].reason).toBe('no_validated_supply');

    const noHeadroomPlan = planCoverageEnrollment({
      targets: [{ akey: 'A', discoveryVolume: 10, currentDistinctBenchWinners: 0 }],
      validatedCandidates: [makeCandidate({ winner_id: 'A1', akey: 'A' })],
      firmHeadroom: {},
      quorum: 1,
    });
    expect(noHeadroomPlan.picks).toEqual([]);
    expect(noHeadroomPlan.demand[0].reason).toBe('capacity_starved');
  });
});

describe('planCoverageEnrollment — determinism', () => {
  test('same input produces identical pick order across calls', () => {
    const input = {
      targets: [
        { akey: 'B', discoveryVolume: 50, currentDistinctBenchWinners: 0 },
        { akey: 'A', discoveryVolume: 50, currentDistinctBenchWinners: 0 },
      ],
      validatedCandidates: [
        makeCandidate({ winner_id: 'B2', akey: 'B', score: 100 }),
        makeCandidate({ winner_id: 'B1', akey: 'B', score: 100 }),
        makeCandidate({ winner_id: 'A1', akey: 'A', score: 100 }),
      ],
      firmHeadroom: { b: 1, a: 2 },
      quorum: 1,
    };

    const first = planCoverageEnrollment(input);
    const second = planCoverageEnrollment(input);
    expect(first).toEqual(second);
    expect(first.picks).toEqual([
      { winner_id: 'A1', akey: 'A', firm: 'a' },
      { winner_id: 'B1', akey: 'B', firm: 'a' },
    ]);
  });
});
