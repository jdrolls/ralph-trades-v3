import { describe, expect, test } from 'bun:test';
import {
  CANDIDATE_PAGE_MAX,
  MODES,
  PERIODS,
  PROFIT_PERIODS,
  parseBoundedInt,
  parseEnum,
} from './query-params';

describe('parseEnum', () => {
  test('accepts allowed values', () => {
    expect(parseEnum('7d', PERIODS, { name: 'period' })).toEqual({ ok: true, value: '7d' });
    expect(parseEnum('eval', MODES, { name: 'mode' })).toEqual({ ok: true, value: 'eval' });
  });

  test('missing with default returns default', () => {
    expect(parseEnum(undefined, PERIODS, { default: 'all', name: 'period' })).toEqual({
      ok: true,
      value: 'all',
    });
  });

  test('missing required mode matches existing 400 copy', () => {
    expect(parseEnum(undefined, MODES, { required: true, name: 'mode' })).toEqual({
      ok: false,
      error: 'mode must be eval or pa',
      status: 400,
    });
  });

  test('unknown period is rejected, not coerced to all', () => {
    expect(parseEnum('nope', PERIODS, { default: 'all', name: 'period' })).toEqual({
      ok: false,
      error: 'period must be 7d, 30d, 90d, or all',
      status: 400,
    });
    expect(parseEnum('ALL', PERIODS, { default: 'all', name: 'period' }).ok).toBe(false);
  });

  test('unknown mode is rejected', () => {
    expect(parseEnum("eval' OR '1'='1", MODES, { name: 'mode' })).toEqual({
      ok: false,
      error: 'mode must be eval or pa',
      status: 400,
    });
  });

  test('profit period is a finite enum', () => {
    expect(parseEnum('90', PROFIT_PERIODS, { default: '90', name: 'profit_period' }).ok).toBe(true);
    expect(parseEnum('7', PROFIT_PERIODS, { default: '90', name: 'profit_period' }).ok).toBe(false);
  });
});

describe('parseBoundedInt', () => {
  test('defaults missing and non-integers', () => {
    expect(parseBoundedInt(undefined, { default: 20, min: 1, max: 100 })).toBe(20);
    expect(parseBoundedInt('abc', { default: 20, min: 1, max: 100 })).toBe(20);
    expect(parseBoundedInt('25abc', { default: 20, min: 1, max: 100 })).toBe(20);
    expect(parseBoundedInt('20.5', { default: 20, min: 1, max: 100 })).toBe(20);
  });

  test('clamps above max and below min', () => {
    expect(parseBoundedInt('999999', { default: 25, min: 1, max: 100 })).toBe(100);
    expect(parseBoundedInt('0', { default: 25, min: 1, max: 100 })).toBe(1);
    expect(parseBoundedInt('2000', { default: 25, min: 1, max: CANDIDATE_PAGE_MAX })).toBe(200);
  });

  test('never returns NaN', () => {
    expect(Number.isNaN(parseBoundedInt('foo', { default: 50, min: 1, max: 100 }))).toBe(false);
  });
});
