import { describe, expect, test } from 'bun:test';
import { canonicalRequestDigest, classifyIdempotency, parseFastActivation } from './fast-activation-contract';

const normal = {
  idempotency_key: 'operator-1986-1', winner_id: '11111111-1111-4111-8111-111111111111', sim_account_id: 7,
  account: { kind: 'new', firm: 'Apex', account_name: 'PA-1', account_size: 50000, drawdown_type: 'trailing', status: 'eval' },
  config: { contract_size: 1, max_positions: 1, daily_loss_limit: 500, max_drawdown: 2500 }, mode: 'normal',
};

describe('fast activation contract', () => {
  test('is strict and restricts direct confirmation to direct mode', () => {
    expect(parseFastActivation(normal).ok).toBe(true);
    expect(parseFastActivation({ ...normal, unknown: true }).ok).toBe(false);
    expect(parseFastActivation({ ...normal, mode: 'operator_direct' }).ok).toBe(false);
    expect(parseFastActivation({ ...normal, mode: 'operator_direct', reason: 'reviewed evidence', direct_confirmation: true }).ok).toBe(true);
    expect(parseFastActivation({ ...normal, direct_confirmation: true }).ok).toBe(false);
  });

  test('accepts fractional mini contract input for locked instrument validation', () => {
    const parsed = parseFastActivation({ ...normal, config: { ...normal.config, contract_size: 0.5 } });
    expect(parsed.ok).toBe(true);
    if (parsed.ok) expect(parsed.value.config.contract_size).toBe(0.5);
  });

  test('rejects oversized risk breakers and ambiguous Apex trail types', () => {
    expect(parseFastActivation({ ...normal, config: { ...normal.config, daily_loss_limit: 1000001 } }).ok).toBe(false);
    expect(parseFastActivation({ ...normal, config: { ...normal.config, max_drawdown: 1000001 } }).ok).toBe(false);
    expect(parseFastActivation({ ...normal, account: { ...normal.account, drawdown_type: 'unknown' } }).ok).toBe(false);
  });

  test('allows omitted risk limits but rejects invalid explicit risk limits', () => {
    const { daily_loss_limit: _dailyLossLimit, max_drawdown: _maxDrawdown, ...configWithoutRiskLimits } = normal.config;
    expect(parseFastActivation({ ...normal, config: configWithoutRiskLimits }).ok).toBe(true);

    for (const riskLimit of ['daily_loss_limit', 'max_drawdown'] as const) {
      for (const value of [null, NaN, Infinity, -1, 0]) {
        const parsed = parseFastActivation({ ...normal, config: { ...normal.config, [riskLimit]: value } });
        expect(parsed.ok).toBe(false);
        if (!parsed.ok) expect(parsed.code).toBe('invalid_request');
      }
    }
  });

  test('canonical request digest and durable ledger classification are deterministic', () => {
    const parsed = parseFastActivation(normal);
    if (!parsed.ok) throw new Error(parsed.error);
    const digest = canonicalRequestDigest(parsed.value);
    expect(digest).toMatch(/^sha256:[0-9a-f]{64}$/);
    expect(classifyIdempotency(null, 'operator-a', digest)).toBe('new');
    expect(classifyIdempotency({ actor: 'operator-a', payload: { request_digest: digest } }, 'operator-a', digest)).toBe('replay');
    expect(classifyIdempotency({ actor: 'operator-b', payload: { request_digest: digest } }, 'operator-a', digest)).toBe('conflict');
    expect(classifyIdempotency({ actor: 'operator-a', payload: { request_digest: 'sha256:other' } }, 'operator-a', digest)).toBe('conflict');
  });
});
