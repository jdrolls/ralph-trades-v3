import { describe, expect, test } from 'bun:test';
import {
  classifySessionRegime,
  isRegimeReachable,
  regimeCapacityVerdict,
  loadRegimeCapacity,
  REGIME_CAPACITY_MIN_BARS_PER_SESSION,
  REGIME_CAPACITY_MIN_SESSIONS,
  type RegimeCapacity,
} from '../regime_capacity.ts';

describe('classifySessionRegime — execution_verify parity', () => {
  test.each([
    { name: 'high volatility', closes: [100, 100.2, 99.8], expected: 'high_vol' },
    { name: 'low volatility', closes: [100, 100.01, 100.02], expected: 'low_vol' },
    { name: 'trend after mid-range volatility', closes: [100, 100.1, 100.2, 100.3, 100.6], expected: 'trend' },
    { name: 'chop after mid-range volatility', closes: [100, 100.1, 100, 100.1, 100], expected: 'chop' },
    { name: 'empty session', closes: [], expected: 'low_vol' },
    { name: 'single bar', closes: [100], expected: 'low_vol' },
    { name: 'non-finite values leave fewer than two usable closes', closes: [Number.NaN, Number.POSITIVE_INFINITY, 100], expected: 'low_vol' },
    { name: 'non-finite values are filtered before returns', closes: [100, Number.NaN, 100.2], expected: 'low_vol' },
    { name: 'zero previous close is skipped', closes: [0, 100, 0], expected: 'low_vol' },
    { name: 'all zero previous closes leave empty returns', closes: [0, 0], expected: 'low_vol' },
  ])('$name', ({ closes, expected }) => {
    expect(classifySessionRegime(closes)).toBe(expected);
  });

  test('classifies treasury-like and trend real-number shapes', () => {
    const treasuryLike = [112, 112.0008, 112.0001, 112.0009, 112.0003];
    const trend = [100, 100.1, 100.2, 100.3, 100.6];
    expect(classifySessionRegime(treasuryLike)).toBe('low_vol');
    expect(classifySessionRegime(trend)).toBe('trend');
  });
});

describe('loadRegimeCapacity — complete-session evidence', () => {
  test('excludes a sub-120-bar preload stub from every capacity bucket', async () => {
    const rows = [
      { instrument_id: 'ES.v.0', closes: Array.from({ length: REGIME_CAPACITY_MIN_BARS_PER_SESSION - 1 }, () => 100) },
      { instrument_id: 'ES.v.0', closes: Array.from({ length: REGIME_CAPACITY_MIN_BARS_PER_SESSION }, () => 100) },
    ];
    // The loader performs one tagged SQL call; this fixture returns the two grouped sessions.
    const sql = (async () => rows) as unknown as Parameters<typeof loadRegimeCapacity>[0];
    const capacity = await loadRegimeCapacity(sql);
    expect(capacity.get('ES.v.0')).toEqual({
      sessions: 1,
      distinctRegimes: 1,
      buckets: { low_vol: 1 },
      minorityShare: 0,
    });
  });
});

describe('isRegimeReachable', () => {
  test('requires both regime count and a meaningful minority share', () => {
    const balanced: RegimeCapacity = {
      sessions: 20,
      distinctRegimes: 2,
      buckets: { low_vol: 15, trend: 5 },
      minorityShare: 0.25,
    };
    const rareTail: RegimeCapacity = { ...balanced, buckets: { low_vol: 19, trend: 1 }, minorityShare: 0.05 };
    expect(isRegimeReachable(balanced, 2, 0.1)).toBe(true);
    expect(isRegimeReachable(rareTail, 2, 0.1)).toBe(false);
  });
});

describe('regimeCapacityVerdict — bootstrap-safe capacity evidence', () => {
  const dead: RegimeCapacity = {
    sessions: REGIME_CAPACITY_MIN_SESSIONS,
    distinctRegimes: 1,
    buckets: { low_vol: REGIME_CAPACITY_MIN_SESSIONS },
    minorityShare: 0,
  };

  test('marks absent capacity unmeasured instead of capped', () => {
    expect(regimeCapacityVerdict(undefined, 2, 0.05)).toBe('unmeasured');
  });

  test('marks an under-sampled one-bucket instrument unmeasured', () => {
    expect(regimeCapacityVerdict({ ...dead, sessions: REGIME_CAPACITY_MIN_SESSIONS - 1, buckets: { low_vol: REGIME_CAPACITY_MIN_SESSIONS - 1 } }, 2, 0.05)).toBe('unmeasured');
  });

  test('caps only a well-sampled instrument that fails capacity', () => {
    expect(regimeCapacityVerdict(dead, 2, 0.05)).toBe('capped');
  });

  test('keys timestamptz sessions in UTC rather than the connection TimeZone', async () => {
    const source = await Bun.file(new URL('../regime_capacity.ts', import.meta.url)).text();
    expect(source).toContain("(bar_start_utc AT TIME ZONE 'UTC')::date");
  });
});
