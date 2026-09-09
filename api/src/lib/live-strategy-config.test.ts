/**
 * Pure-function tests for live-strategy-config.ts (#1697).
 *
 * No database. Run: bun test src/lib/live-strategy-config.test.ts
 */

import { describe, expect, test } from 'bun:test';
import {
  HAS_MINI_INSTRUMENTS,
  assertRealSeatLimits,
  parseEnableBody,
  parsePatchBody,
  resolveLandingLimit,
  validateContractSize,
  type ParseErr,
  type ParseResult,
} from './live-strategy-config';

function expectFail(result: ParseResult<unknown>, status: 400 | 422, code: string): ParseErr {
  expect(result.ok).toBe(false);
  if (result.ok) throw new Error('expected parse failure');
  expect(result.status).toBe(status);
  expect(result.code).toBe(code);
  return result;
}

describe('HAS_MINI_INSTRUMENTS', () => {
  test('SI.v.0 is a mini', () => {
    expect(HAS_MINI_INSTRUMENTS.has('SI.v.0')).toBe(true);
  });

  test('6E.v.0 is not a mini', () => {
    expect(HAS_MINI_INSTRUMENTS.has('6E.v.0')).toBe(false);
  });

  test('keeps the current live.ts set (does not shrink to engine discovery)', () => {
    expect(HAS_MINI_INSTRUMENTS).toEqual(new Set([
      'ES.v.0', 'NQ.v.0', 'YM.v.0', 'RTY.v.0', 'CL.v.0', 'NG.v.0', 'GC.v.0', 'SI.v.0',
    ]));
  });
});

describe('parseEnableBody / parsePatchBody type rejections', () => {
  const badBodies = [
    null,
    undefined,
    true,
    false,
    '1',
    1,
    [],
    ['sim_account_id'],
    NaN,
    Infinity,
    -Infinity,
  ];

  for (const body of badBodies) {
    test(`enable rejects ${String(body)}`, () => {
      expect(() => parseEnableBody(body)).not.toThrow();
      expectFail(parseEnableBody(body), 422, 'invalid_type');
    });

    test(`patch rejects ${String(body)}`, () => {
      expect(() => parsePatchBody(body)).not.toThrow();
      expectFail(parsePatchBody(body), 422, 'invalid_type');
    });
  }

  test('string/bool/array/NaN/Infinity field types are 422 invalid_type', () => {
    const cases: unknown[] = [
      { sim_account_id: '1', contract_size: 1 },
      { sim_account_id: 1, contract_size: '1' },
      { sim_account_id: 1, contract_size: true },
      { sim_account_id: 1, contract_size: [] },
      { sim_account_id: 1, contract_size: {} },
      { sim_account_id: 1, contract_size: NaN },
      { sim_account_id: 1, contract_size: Infinity },
      { sim_account_id: 1, max_positions: '1' },
      { sim_account_id: 1, max_positions: 1.5 },
      { sim_account_id: 1, daily_loss_limit: '500' },
      { sim_account_id: 1, daily_loss_limit: true },
      { sim_account_id: 1, daily_loss_limit: NaN },
      { sim_account_id: 1, max_drawdown: Infinity },
      { sim_account_id: true },
    ];
    for (const body of cases) {
      expectFail(parseEnableBody(body), 422, 'invalid_type');
    }
  });
});

describe('validateContractSize', () => {
  test('fractional unsupported qty: ES 1.5, NQ 2.7, mini 0.25, mini 0', () => {
    expectFail(validateContractSize('ES.v.0', 1.5), 422, 'invalid_contract_size');
    expectFail(validateContractSize('NQ.v.0', 2.7), 422, 'invalid_contract_size');
    expectFail(validateContractSize('SI.v.0', 0.25), 422, 'invalid_contract_size');
    expectFail(validateContractSize('SI.v.0', 0), 422, 'invalid_contract_size');
  });

  test('legal mini 0.1 / 0.5 / 1.0 and integer 1 / 2', () => {
    expect(validateContractSize('SI.v.0', 0.1)).toEqual({ ok: true, value: 0.1 });
    expect(validateContractSize('GC.v.0', 0.5)).toEqual({ ok: true, value: 0.5 });
    expect(validateContractSize('ES.v.0', 1.0)).toEqual({ ok: true, value: 1 });
    expect(validateContractSize('6E.v.0', 1)).toEqual({ ok: true, value: 1 });
    expect(validateContractSize('6E.v.0', 2)).toEqual({ ok: true, value: 2 });
  });

  test('non-mini fractional sizes are rejected', () => {
    expectFail(validateContractSize('6E.v.0', 1.5), 422, 'invalid_contract_size');
    expectFail(validateContractSize('6E.v.0', 0.1), 422, 'invalid_contract_size');
  });

  test('extreme contract_size 1e9 fails', () => {
    expectFail(validateContractSize('ES.v.0', 1e9), 422, 'invalid_contract_size');
    expectFail(parseEnableBody({ sim_account_id: 1, contract_size: 1e9 }), 422, 'invalid_contract_size');
  });
});

describe('max_positions', () => {
  test('extreme max_positions 99 fails', () => {
    expectFail(parseEnableBody({ sim_account_id: 1, max_positions: 99 }), 422, 'invalid_max_positions');
    expectFail(parsePatchBody({ max_positions: 99 }), 422, 'invalid_max_positions');
  });

  test('enable omit defaults to 1, not null', () => {
    const parsed = parseEnableBody({ sim_account_id: 7 });
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.value.max_positions).toBe(1);
    expect(parsed.value.contract_size).toBe(1);
  });

  test('explicit null skips the cap', () => {
    const enable = parseEnableBody({ sim_account_id: 7, max_positions: null });
    expect(enable.ok).toBe(true);
    if (enable.ok) expect(enable.value.max_positions).toBeNull();

    const patch = parsePatchBody({ max_positions: null });
    expect(patch.ok).toBe(true);
    if (patch.ok) expect(patch.value.max_positions).toBeNull();
  });

  test('integers 1–10 are accepted', () => {
    const parsed = parseEnableBody({ sim_account_id: 7, max_positions: 10 });
    expect(parsed.ok).toBe(true);
    if (parsed.ok) expect(parsed.value.max_positions).toBe(10);
  });
});

describe('daily_loss_limit / max_drawdown presence (#565)', () => {
  test('omitted vs explicit null vs number vs 0', () => {
    const omitted = parseEnableBody({ sim_account_id: 1 });
    expect(omitted.ok).toBe(true);
    if (omitted.ok) {
      expect(omitted.value.hasDailyLossLimit).toBe(false);
      expect(omitted.value.hasMaxDrawdown).toBe(false);
      expect(omitted.value.daily_loss_limit).toBeNull();
      expect(omitted.value.max_drawdown).toBeNull();
    }

    const explicitNull = parseEnableBody({
      sim_account_id: 1,
      daily_loss_limit: null,
      max_drawdown: null,
    });
    expect(explicitNull.ok).toBe(true);
    if (explicitNull.ok) {
      expect(explicitNull.value.hasDailyLossLimit).toBe(true);
      expect(explicitNull.value.hasMaxDrawdown).toBe(true);
      expect(explicitNull.value.daily_loss_limit).toBeNull();
      expect(explicitNull.value.max_drawdown).toBeNull();
    }

    const numbers = parseEnableBody({
      sim_account_id: 1,
      daily_loss_limit: 500,
      max_drawdown: 2500,
    });
    expect(numbers.ok).toBe(true);
    if (numbers.ok) {
      expect(numbers.value.hasDailyLossLimit).toBe(true);
      expect(numbers.value.hasMaxDrawdown).toBe(true);
      expect(numbers.value.daily_loss_limit).toBe(500);
      expect(numbers.value.max_drawdown).toBe(2500);
    }

    expectFail(
      parseEnableBody({ sim_account_id: 1, daily_loss_limit: 0 }),
      422,
      'nonpositive_limit',
    );
    expectFail(
      parseEnableBody({ sim_account_id: 1, max_drawdown: -1 }),
      422,
      'nonpositive_limit',
    );
    expectFail(
      parsePatchBody({ daily_loss_limit: 0 }),
      422,
      'nonpositive_limit',
    );
    expectFail(
      parseEnableBody({ sim_account_id: 1, daily_loss_limit: 1_000_001 }),
      422,
      'invalid_limit',
    );
  });
});

describe('assertRealSeatLimits', () => {
  test('real+enabled+null/0 fail', () => {
    expectFail(assertRealSeatLimits({
      isRealSeat: true,
      isEnabled: true,
      dailyLossLimit: null,
      maxDrawdown: 2500,
    }), 422, 'real_seat_breaker_required');

    expectFail(assertRealSeatLimits({
      isRealSeat: true,
      isEnabled: true,
      dailyLossLimit: 500,
      maxDrawdown: null,
    }), 422, 'real_seat_breaker_required');

    expectFail(assertRealSeatLimits({
      isRealSeat: true,
      isEnabled: true,
      dailyLossLimit: 0,
      maxDrawdown: 2500,
    }), 422, 'real_seat_breaker_required');
  });

  test('paper+null pass', () => {
    const paper = assertRealSeatLimits({
      isRealSeat: false,
      isEnabled: true,
      dailyLossLimit: null,
      maxDrawdown: null,
    });
    expect(paper).toEqual({ ok: true, value: true });
  });

  test('real+enabled+positive pass', () => {
    const armed = assertRealSeatLimits({
      isRealSeat: true,
      isEnabled: true,
      dailyLossLimit: 500,
      maxDrawdown: 2500,
    });
    expect(armed).toEqual({ ok: true, value: true });
  });

  test('real+disabled+null pass (row cannot trade)', () => {
    const disabled = assertRealSeatLimits({
      isRealSeat: true,
      isEnabled: false,
      dailyLossLimit: null,
      maxDrawdown: null,
    });
    expect(disabled).toEqual({ ok: true, value: true });
  });
});

describe('resolveLandingLimit', () => {
  test('explicit body value always wins', () => {
    expect(resolveLandingLimit({
      bodyHasField: true,
      bodyValue: 1000,
      hasExistingRow: true,
      existingValue: 500,
      derivedValue: null,
    })).toBe(1000);
    expect(resolveLandingLimit({
      bodyHasField: true,
      bodyValue: null,
      hasExistingRow: true,
      existingValue: 500,
      derivedValue: 2000,
    })).toBeNull();
  });

  test('omit on re-enable preserves existing, not the unused derivation', () => {
    expect(resolveLandingLimit({
      bodyHasField: false,
      bodyValue: null,
      hasExistingRow: true,
      existingValue: 1000,
      derivedValue: null,
    })).toBe(1000);
  });

  test('omit on a new row uses derivation', () => {
    expect(resolveLandingLimit({
      bodyHasField: false,
      bodyValue: null,
      hasExistingRow: false,
      existingValue: null,
      derivedValue: 2500,
    })).toBe(2500);
  });
});

describe('parsePatchBody config-field requirement', () => {
  test('empty object fails', () => {
    expectFail(parsePatchBody({}), 400, 'no_fields');
  });

  test('patch with only expected_updated_at fails (no config fields)', () => {
    expectFail(
      parsePatchBody({ expected_updated_at: '2026-08-01T12:00:00.000Z' }),
      400,
      'no_fields',
    );
  });

  test('config field plus expected_updated_at is accepted', () => {
    const parsed = parsePatchBody({
      contract_size: 2,
      expected_updated_at: '2026-08-01T12:00:00.000Z',
    });
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.value.hasContractSize).toBe(true);
    expect(parsed.value.contract_size).toBe(2);
    expect(parsed.value.expected_updated_at).toBeInstanceOf(Date);
  });
});
