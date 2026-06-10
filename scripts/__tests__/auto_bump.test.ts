import { describe, expect, test } from 'bun:test';
import {
  DEFAULT_AUTO_BUMP_CONFIG,
  planAutoBump,
  type AutoBumpConfig,
  type SeatOccupant,
  type WaitingCandidate,
} from '../auto_bump.ts';

const NOW = new Date('2026-06-06T12:00:00.000Z');

function cfg(overrides: Partial<AutoBumpConfig> = {}): AutoBumpConfig {
  return {
    ...DEFAULT_AUTO_BUMP_CONFIG,
    totalSeats: 4,
    ...overrides,
  };
}

function hoursAgo(hours: number): Date {
  return new Date(NOW.getTime() - hours * 60 * 60 * 1000);
}

function occupant(overrides: Partial<SeatOccupant> = {}): SeatOccupant {
  return {
    benchRowId: overrides.benchRowId ?? 1,
    winnerId: overrides.winnerId ?? 'OCC_1',
    simAccountId: overrides.simAccountId ?? 101,
    enrolledAt: overrides.enrolledAt ?? hoursAgo(48),
    matchedTrades: overrides.matchedTrades ?? 2,
    targetN: overrides.targetN ?? 30,
    expectedWeeklyTrades: overrides.expectedWeeklyTrades ?? 12,
    forwardScore: overrides.forwardScore ?? 0.5,
    verificationPin: overrides.verificationPin ?? false,
  };
}

function waiting(overrides: Partial<WaitingCandidate> = {}): WaitingCandidate {
  return {
    winnerId: overrides.winnerId ?? 'WAIT_1',
    instrumentId: overrides.instrumentId ?? 'ES.v.0',
    strategyTypeId: overrides.strategyTypeId ?? 'trend',
    expectedWeeklyTrades: overrides.expectedWeeklyTrades ?? 20,
    forwardScore: overrides.forwardScore ?? 0.8,
  };
}

describe('planAutoBump', () => {
  test('empty inputs returns an empty plan without throwing', () => {
    const plan = planAutoBump([], [], 0, NOW, cfg({ totalSeats: 0 }));
    expect(plan.enroll).toEqual([]);
    expect(plan.evict).toEqual([]);
    expect(plan.protectedSlow).toEqual([]);
    expect(plan.reason).toContain('free_filled=0');
  });

  test('free seats fill top-priority waiting with no eviction', () => {
    const plan = planAutoBump(
      [],
      [
        waiting({ winnerId: 'SLOW', expectedWeeklyTrades: 4, forwardScore: 0.95 }),
        waiting({ winnerId: 'FAST', expectedWeeklyTrades: 30, forwardScore: 0.2 }),
        waiting({ winnerId: 'MID', expectedWeeklyTrades: 12, forwardScore: 0.9 }),
      ],
      2,
      NOW,
      cfg(),
    );

    expect(plan.enroll.map((c) => c.winnerId)).toEqual(['FAST', 'MID']);
    expect(plan.evict).toEqual([]);
    expect(plan.reason).toContain('free_filled=2');
  });

  test('tenure floor prevents eviction even when higher-priority waiting exists', () => {
    const plan = planAutoBump(
      [occupant({ benchRowId: 10, enrolledAt: hoursAgo(2), matchedTrades: 0, expectedWeeklyTrades: 1, forwardScore: 0.1 })],
      [waiting({ winnerId: 'FAST_WAIT', expectedWeeklyTrades: 40, forwardScore: 0.99 })],
      0,
      NOW,
      cfg({ minSeatTenureHours: 24, totalSeats: 1 }),
    );

    expect(plan.evict).toEqual([]);
    expect(plan.enroll).toEqual([]);
    expect(plan.reason).toContain('leftover_waiting=1');
  });

  test('slow quota protects slow-but-good pending occupants past tenure', () => {
    const plan = planAutoBump(
      [
        occupant({ benchRowId: 21, enrolledAt: hoursAgo(72), matchedTrades: 4, expectedWeeklyTrades: 3, forwardScore: 0.75 }),
        occupant({ benchRowId: 22, enrolledAt: hoursAgo(72), matchedTrades: 4, expectedWeeklyTrades: 4, forwardScore: 0.72 }),
      ],
      [
        waiting({ winnerId: 'FAST_A', expectedWeeklyTrades: 50, forwardScore: 0.95 }),
        waiting({ winnerId: 'FAST_B', expectedWeeklyTrades: 45, forwardScore: 0.94 }),
      ],
      0,
      NOW,
      cfg({ totalSeats: 4, slowStrategyQuotaFraction: 0.25 }),
    );

    expect(plan.protectedSlow).toEqual([21]);
    expect(plan.evict).toEqual([22]);
    expect(plan.evict).not.toContain(21);
    expect(plan.enroll.map((c) => c.winnerId)).toEqual(['FAST_A']);
  });

  test('reached-N occupant is never evicted for room', () => {
    const plan = planAutoBump(
      [occupant({ benchRowId: 31, enrolledAt: hoursAgo(96), matchedTrades: 30, targetN: 30, expectedWeeklyTrades: 1, forwardScore: 0.1 })],
      [waiting({ winnerId: 'FAST_WAIT', expectedWeeklyTrades: 60, forwardScore: 1.0 })],
      0,
      NOW,
      cfg({ totalSeats: 1 }),
    );

    expect(plan.evict).not.toContain(31);
    expect(plan.evict).toEqual([]);
    expect(plan.enroll).toEqual([]);
  });

  test('evicts out-of-tenure non-slow low-progress occupant when seats are full', () => {
    const plan = planAutoBump(
      [occupant({ benchRowId: 41, enrolledAt: hoursAgo(100), matchedTrades: 1, expectedWeeklyTrades: 20, forwardScore: 0.4 })],
      [waiting({ winnerId: 'BETTER_WAIT', expectedWeeklyTrades: 35, forwardScore: 0.8 })],
      0,
      NOW,
      cfg({ totalSeats: 1 }),
    );

    expect(plan.evict).toEqual([41]);
    expect(plan.enroll.map((c) => c.winnerId)).toEqual(['BETTER_WAIT']);
  });

  test('pinned out-of-tenure low-progress occupant is never evicted for room', () => {
    const plan = planAutoBump(
      [occupant({ benchRowId: 51, enrolledAt: hoursAgo(100), matchedTrades: 0, expectedWeeklyTrades: 20, forwardScore: 0.1, verificationPin: true })],
      [waiting({ winnerId: 'BETTER_WAIT', expectedWeeklyTrades: 35, forwardScore: 0.8 })],
      0,
      NOW,
      cfg({ totalSeats: 1 }),
    );

    expect(plan.evict).not.toContain(51);
    expect(plan.evict).toEqual([]);
    expect(plan.enroll).toEqual([]);
    expect(plan.reason).toContain('pinned=1');
  });

  test('pinned slow-good occupant does not consume slow quota', () => {
    const plan = planAutoBump(
      [
        occupant({ benchRowId: 61, enrolledAt: hoursAgo(72), matchedTrades: 4, expectedWeeklyTrades: 2, forwardScore: 0.99, verificationPin: true }),
        occupant({ benchRowId: 62, enrolledAt: hoursAgo(72), matchedTrades: 4, expectedWeeklyTrades: 3, forwardScore: 0.75 }),
        occupant({ benchRowId: 63, enrolledAt: hoursAgo(72), matchedTrades: 4, expectedWeeklyTrades: 20, forwardScore: 0.2 }),
      ],
      [
        waiting({ winnerId: 'FAST_A', expectedWeeklyTrades: 50, forwardScore: 0.95 }),
        waiting({ winnerId: 'FAST_B', expectedWeeklyTrades: 45, forwardScore: 0.94 }),
      ],
      0,
      NOW,
      cfg({ totalSeats: 4, slowStrategyQuotaFraction: 0.25 }),
    );

    expect(plan.protectedSlow).toEqual([62]);
    expect(plan.protectedSlow).not.toContain(61);
    expect(plan.evict).toEqual([63]);
    expect(plan.evict).not.toContain(61);
  });

  test('waiting priority uses expected progress-rate, not recency or input order', () => {
    const plan = planAutoBump(
      [],
      [
        waiting({ winnerId: 'OLDER_SHAPE_BUT_SLOW', expectedWeeklyTrades: 8, forwardScore: 0.7 }),
        waiting({ winnerId: 'FAST_PROGRESS', expectedWeeklyTrades: 18, forwardScore: 0.7 }),
      ],
      1,
      NOW,
      cfg(),
    );

    expect(plan.enroll.map((c) => c.winnerId)).toEqual(['FAST_PROGRESS']);
    expect(plan.enroll[0].expectedWeeklyTrades).toBe(18);
  });
});
