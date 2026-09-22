import { describe, expect, test } from 'bun:test';
import { classifyAck, directForbiddenGates, resolveFastActivationRiskLimits } from './fast-activation';

describe('fast activation gate and acknowledgement classification', () => {
  test('operator_direct never waives operational or unclassified gates', () => {
    expect(directForbiddenGates(['edge_rejected'], [{ gate_code: 'edge_rejected', gate_class: 'evidence_lifecycle_assignment', operator_direct_allowed: true }])).toEqual([]);
    expect(directForbiddenGates(['stop_floor', 'unknown'], [{ gate_code: 'stop_floor', gate_class: 'operational', operator_direct_allowed: false }])).toEqual(['stop_floor', 'unknown']);
  });

  test('persists the tightest modeled follower limit and permits only tighter internal breakers', () => {
    const followers = [
      { firm: 'apex', accountSize: 100000, apexTrailType: 'eod' },
      { firm: 'apex', accountSize: 50000, apexTrailType: 'eod' },
    ];
    expect(resolveFastActivationRiskLimits({ followers, requestedDailyLossLimit: 1500, requestedMaxDrawdown: 5000 })).toEqual({
      ok: true, dailyLossLimit: 1000, maxDrawdown: 2000, source: 'mixed',
    });
    expect(resolveFastActivationRiskLimits({ followers, requestedDailyLossLimit: 500, requestedMaxDrawdown: 1500 })).toEqual({
      ok: true, dailyLossLimit: 500, maxDrawdown: 1500, source: 'mixed',
    });
  });

  test('requires an internal daily breaker when a follower has no modeled daily limit', () => {
    const followers = [{ firm: 'tradeify', accountSize: 50000, apexTrailType: null }];
    expect(resolveFastActivationRiskLimits({ followers, requestedMaxDrawdown: 2000 })).toEqual({
      ok: false,
      code: 'daily_loss_limit_internal_breaker_required',
      detail: 'at least one follower has no modeled daily loss limit; supply or retain a positive internal daily_loss_limit',
    });
    expect(resolveFastActivationRiskLimits({ followers, requestedDailyLossLimit: 400, requestedMaxDrawdown: 3000 })).toEqual({
      ok: true, dailyLossLimit: 400, maxDrawdown: 2000, source: 'mixed',
    });
  });

  test('unknown Apex trail type fails closed even with explicit breakers', () => {
    expect(resolveFastActivationRiskLimits({ followers: [{ firm: 'apex', accountSize: 50000, apexTrailType: null }], requestedDailyLossLimit: 5000, requestedMaxDrawdown: 5000 })).toMatchObject({ ok: false, code: 'apex_trail_type_required' });
  });

  test('does not call an enabled assignment loaded without an exact executor receipt', () => {
    expect(classifyAck(null, false)).toEqual({ outcome: 'waiting_for_executor', runtime_state: 'not_loaded' });
    expect(classifyAck({ state: 'not_loaded' }, true)).toEqual({ outcome: 'ack_timeout', runtime_state: 'not_loaded' });
    expect(classifyAck({ state: 'entry_blocked' }, false)).toEqual({ outcome: 'blocked', runtime_state: 'entry_blocked' });
    expect(classifyAck({ state: 'loaded' }, false)).toEqual({ outcome: 'loaded', runtime_state: 'loaded' });
  });
});
