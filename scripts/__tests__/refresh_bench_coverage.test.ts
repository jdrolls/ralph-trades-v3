import { describe, expect, test } from 'bun:test';
import { coverageCandidateIsPlannable, planCoverageEnrollment, type CoverageCandidate } from '../refresh_bench.ts';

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
    // One headroom slot. Higher-score candidate would be roll-blocked; pre-filter
    // removes it from the pool BEFORE planning, so the plannable one gets the slot.
    const mk = (id, akey, score) => ({
      winner_id: id, firm: "", phase: "pa", backtest_expectancy_per_trade: 1,
      backtest_pa_score_at_enrollment: score, backtest_eval_score_at_enrollment: score,
      backtest_training_end_date: "2026-05-01", expected_weekly_trades: 5,
      instrument_id: "X.v.0", strategy_type_id: "orb", score, akey,
    });
    const pool = [mk("PLANNABLE", "GC|standard|stop_breakout|wide", 50)];
    const plan = planCoverageEnrollment({
      targets: [
        { akey: "NG|micro|limit_scalp|wide", discoveryVolume: 500, currentDistinctBenchWinners: 0 },
        { akey: "GC|standard|stop_breakout|wide", discoveryVolume: 84, currentDistinctBenchWinners: 2 },
      ],
      validatedCandidates: pool, // roll-blocked NG candidate already filtered OUT
      firmHeadroom: { apex: 1 },
      quorum: 3,
    });
    expect(plan.picks).toEqual([{ winner_id: "PLANNABLE", akey: "GC|standard|stop_breakout|wide", firm: "apex" }]);
  });
});
