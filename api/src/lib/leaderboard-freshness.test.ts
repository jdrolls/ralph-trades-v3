import { describe, expect, test } from 'bun:test';
import {
  assessFreshness,
  STALE_DATA_DAYS,
} from './leaderboard-freshness';

const MS_PER_DAY = 86_400_000;
const NOW = new Date('2026-06-06T12:00:00.000Z');

function daysBeforeNow(days: number): Date {
  return new Date(NOW.getTime() - days * MS_PER_DAY);
}

describe('assessFreshness', () => {
  test('fresh cutoff today is not stale and returns a normalized ISO cutoff', () => {
    const assessment = assessFreshness(NOW.toISOString(), NOW);

    expect(assessment).toEqual({
      fresh_data_end: NOW.toISOString(),
      staleness_days: 0,
      stale: false,
    });
  });

  test('cutoff exactly STALE_DATA_DAYS old is not stale', () => {
    const cutoff = daysBeforeNow(STALE_DATA_DAYS);

    const assessment = assessFreshness(cutoff.toISOString(), NOW);

    expect(assessment.staleness_days).toBe(STALE_DATA_DAYS);
    expect(assessment.stale).toBe(false);
    expect(assessment.fresh_data_end).toBe(cutoff.toISOString());
  });

  test('cutoff older than STALE_DATA_DAYS is stale', () => {
    const cutoff = daysBeforeNow(STALE_DATA_DAYS + 1);

    const assessment = assessFreshness(cutoff.toISOString(), NOW);

    expect(assessment.staleness_days).toBe(STALE_DATA_DAYS + 1);
    expect(assessment.stale).toBe(true);
    expect(assessment.fresh_data_end).toBe(cutoff.toISOString());
  });

  test('null cutoff fails safe as stale with unknown age', () => {
    expect(assessFreshness(null, NOW)).toEqual({
      fresh_data_end: null,
      staleness_days: null,
      stale: true,
    });
  });

  test('undefined cutoff fails safe as stale with unknown age', () => {
    expect(assessFreshness(undefined, NOW)).toEqual({
      fresh_data_end: null,
      staleness_days: null,
      stale: true,
    });
  });

  test('invalid string cutoff fails safe as stale with unknown age', () => {
    expect(assessFreshness('not-a-date', NOW)).toEqual({
      fresh_data_end: null,
      staleness_days: null,
      stale: true,
    });
  });

  test('invalid Date cutoff fails safe as stale with unknown age', () => {
    expect(assessFreshness(new Date('not-a-date'), NOW)).toEqual({
      fresh_data_end: null,
      staleness_days: null,
      stale: true,
    });
  });

  test('Date instance input works identically to ISO string input', () => {
    const cutoff = daysBeforeNow(2);

    expect(assessFreshness(cutoff, NOW)).toEqual(
      assessFreshness(cutoff.toISOString(), NOW),
    );
  });

  test('future cutoff clamps staleness_days to zero and is not stale', () => {
    const cutoff = new Date(NOW.getTime() + MS_PER_DAY);

    const assessment = assessFreshness(cutoff.toISOString(), NOW);

    expect(assessment).toEqual({
      fresh_data_end: cutoff.toISOString(),
      staleness_days: 0,
      stale: false,
    });
  });

  test('now injection is honored for deterministic whole-day staleness', () => {
    const injectedNow = new Date('2026-06-20T00:00:00.000Z');
    const cutoff = new Date('2026-06-12T23:59:59.999Z');

    const assessment = assessFreshness(cutoff.toISOString(), injectedNow);

    expect(assessment.staleness_days).toBe(7);
    expect(assessment.stale).toBe(true);
    expect(assessment.fresh_data_end).toBe(cutoff.toISOString());
  });
});
