import { describe, expect, test } from 'bun:test';
import { mkdtempSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import {
  buildDigestLines,
  nextRegimeCapacityFailureState,
  readRegimeCapacityFailureState,
  REGIME_CAPACITY_FAILURE_ESCALATION_THRESHOLD,
  regimeCapacityFailureDigestLine,
  writeRegimeCapacityFailureState,
  type DigestPayload,
  type RegimeCapacityFailureState,
} from '../refresh_bench.ts';

const firstAt = '2026-08-05T04:00:00.000Z';
const secondAt = '2026-08-06T04:00:00.000Z';

function emptyDigestPayload(overrides: Partial<DigestPayload> = {}): DigestPayload {
  return {
    graduations: [],
    retirements: [],
    enrollments: [],
    rotations: [],
    promotions: [],
    bypassCount: 0,
    windowStart: firstAt,
    rowErrors: [],
    reservedSlices: [],
    ...overrides,
  };
}

describe('#1464 regime-capacity failure streak', () => {
  test('increments consecutive failures and preserves the first failure time', () => {
    const first = nextRegimeCapacityFailureState(null, { failed: true, at: firstAt, error: new Error('live_bars unavailable') });
    const second = nextRegimeCapacityFailureState(first, { failed: true, at: secondAt, error: new Error('still unavailable') });
    expect(second).toEqual({
      consecutiveFailures: 2,
      firstFailureAt: firstAt,
      lastFailureAt: secondAt,
      lastError: 'still unavailable',
    });
  });

  test('success resets a streak and clears escalation fields', () => {
    const reset = nextRegimeCapacityFailureState(
      { consecutiveFailures: 2, firstFailureAt: firstAt, lastFailureAt: secondAt, lastError: 'unavailable' },
      { failed: false, at: secondAt },
    );
    expect(reset).toEqual({ consecutiveFailures: 0, firstFailureAt: null, lastFailureAt: null, lastError: null });
  });

  test('failure after success starts a new streak', () => {
    const first = nextRegimeCapacityFailureState(null, { failed: true, at: firstAt, error: 'first' });
    const reset = nextRegimeCapacityFailureState(first, { failed: false, at: secondAt });
    const restarted = nextRegimeCapacityFailureState(reset, { failed: true, at: secondAt, error: 'second' });
    expect(restarted).toMatchObject({ consecutiveFailures: 1, firstFailureAt: secondAt, lastError: 'second' });
  });

  test('treats corrupt prior failure counts as zero', () => {
    for (const corrupt of [NaN, 'two'] as unknown[]) {
      const state = nextRegimeCapacityFailureState(
        { consecutiveFailures: corrupt, firstFailureAt: firstAt, lastFailureAt: firstAt, lastError: 'old' } as unknown as RegimeCapacityFailureState,
        { failed: true, at: secondAt, error: 'new' },
      );
      expect(state).toMatchObject({ consecutiveFailures: 1, firstFailureAt: secondAt, lastError: 'new' });
    }
  });

  test('formats only active streaks and marks threshold breaches as escalated', () => {
    expect(regimeCapacityFailureDigestLine({ consecutiveFailures: 0, firstFailureAt: null, lastFailureAt: null, lastError: null })).toBeNull();
    expect(regimeCapacityFailureDigestLine({ consecutiveFailures: 1, firstFailureAt: firstAt, lastFailureAt: firstAt, lastError: 'unavailable' }))
      .toStartWith('Regime-capacity load FAILED 1 consecutive run(s)');
    const escalated = regimeCapacityFailureDigestLine({
      consecutiveFailures: REGIME_CAPACITY_FAILURE_ESCALATION_THRESHOLD,
      firstFailureAt: firstAt,
      lastFailureAt: secondAt,
      lastError: 'unavailable',
    });
    expect(escalated).toStartWith('ESCALATED: Regime-capacity load FAILED 3 consecutive run(s)');
    expect(regimeCapacityFailureDigestLine({ consecutiveFailures: 4, firstFailureAt: firstAt, lastFailureAt: secondAt, lastError: 'unavailable' }))
      .toStartWith('ESCALATED: ');
  });

  test('round-trips state files and degrades safely on absent, corrupt, and disabled paths', () => {
    const dir = mkdtempSync(join(tmpdir(), 'refresh-bench-regime-capacity-'));
    try {
      const path = join(dir, 'nested', 'state.json');
      const state: RegimeCapacityFailureState = { consecutiveFailures: 2, firstFailureAt: firstAt, lastFailureAt: secondAt, lastError: 'unavailable' };
      const warnings: string[] = [];
      writeRegimeCapacityFailureState(path, state, (warning) => warnings.push(warning));
      expect(readRegimeCapacityFailureState(path, (warning) => warnings.push(warning))).toEqual(state);
      expect(readRegimeCapacityFailureState(join(dir, 'missing.json'), (warning) => warnings.push(warning))).toBeNull();
      expect(warnings).toEqual([]);

      writeFileSync(path, '{not json');
      expect(readRegimeCapacityFailureState(path, (warning) => warnings.push(warning))).toBeNull();
      expect(warnings).toHaveLength(1);

      const disabledWarnings: string[] = [];
      const entriesBeforeDisabledWrite = readdirSync(dir);
      writeRegimeCapacityFailureState('', state, (warning) => disabledWarnings.push(warning));
      expect(readRegimeCapacityFailureState('', (warning) => disabledWarnings.push(warning))).toBeNull();
      expect(disabledWarnings).toEqual([]);
      expect(readdirSync(dir)).toEqual(entriesBeforeDisabledWrite);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test('keeps the escalated capacity failure above truncated row skips', () => {
    const lines = buildDigestLines(emptyDigestPayload({
      rowErrors: Array.from({ length: 8 }, (_, index) => `row ${index + 1}`),
      regimeCapacityFailure: { consecutiveFailures: 4, firstFailureAt: firstAt, lastFailureAt: secondAt, lastError: 'live_bars unavailable' },
    }));
    expect(lines).not.toBeNull();
    const capacityIndex = lines!.findIndex((line) => /ESCALATED: Regime-capacity load FAILED 4 consecutive run/.test(line));
    const rowSkipsIndex = lines!.findIndex((line) => line.startsWith('Row skips (non-fatal):'));
    expect(capacityIndex).toBeGreaterThanOrEqual(0);
    expect(capacityIndex).toBeLessThan(rowSkipsIndex);
    expect(lines!.filter((line) => line.startsWith('  • row '))).toHaveLength(5);
  });

  test('is silent when no activity exists, but emits for the only active failure signal', () => {
    expect(buildDigestLines(emptyDigestPayload({ regimeCapacityFailure: { consecutiveFailures: 0, firstFailureAt: null, lastFailureAt: null, lastError: null } }))).toBeNull();
    expect(buildDigestLines(emptyDigestPayload({
      regimeCapacityFailure: { consecutiveFailures: 1, firstFailureAt: firstAt, lastFailureAt: firstAt, lastError: 'unavailable' },
    }))).not.toBeNull();
  });
});
