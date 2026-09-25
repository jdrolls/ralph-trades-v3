import { describe, expect, test } from 'bun:test';
import { classifyAck, directForbiddenGates, resolveFastActivationRiskLimits } from './fast-activation';

describe('fast activation gate and acknowledgement classification', () => {
  test('operator_direct never waives operational or unclassified gates', () => {
    expect(directForbiddenGates(['edge_rejected'], [{ gate_code: 'edge_rejected', gate_class: 'evidence_lifecycle_assignment', operator_direct_allowed: true }])).toEqual([]);
    expect(directForbiddenGates(['stop_floor', 'unknown'], [{ gate_code: 'stop_floor', gate_class: 'operational', operator_direct_allowed: false }])).toEqual(['stop_floor', 'unknown']);
  });

  test('reproduces the old missing-DLL hard-refusal input, then permits the configured no-limit policy', () => {
    // Before #2022 this Tradeify follower with no requested/existing DLL
    // returned daily_loss_limit_internal_breaker_required. It must now be an
    // explicit absent limit, not a modeled or discretionary replacement.
    expect(resolveFastActivationRiskLimits({
      followers: [{ firm: 'tradeify', accountSize: 50000, apexTrailType: null }],
      requestedMaxDrawdown: 2000,
    })).toEqual({
      ok: true, dailyLossLimit: null, maxDrawdown: 2000, source: 'requested',
    });
  });

  test('preserves requested configured limits without tightening them to firm models', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [{ firm: 'apex', accountSize: 50000, apexTrailType: 'eod' }],
      requestedDailyLossLimit: 1500,
      requestedMaxDrawdown: 5000,
    })).toEqual({
      ok: true, dailyLossLimit: 1500, maxDrawdown: 5000, source: 'requested',
    });
  });

  test('preserves existing literal 0 and leaves absent MDD null', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      existingDailyLossLimit: 0,
      existingMaxDrawdown: null,
    })).toEqual({
      ok: true, dailyLossLimit: 0, maxDrawdown: null, source: 'existing',
    });
  });

  test('retains Apex trail-type metadata validation without deriving its limits', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [{ firm: 'apex', accountSize: 50000, apexTrailType: null }],
    })).toMatchObject({ ok: false, code: 'apex_trail_type_required' });
  });

  test('does not call an enabled assignment loaded without an exact executor receipt', () => {
    expect(classifyAck(null, false)).toEqual({ outcome: 'waiting_for_executor', runtime_state: 'not_loaded' });
    expect(classifyAck({ state: 'not_loaded' }, true)).toEqual({ outcome: 'ack_timeout', runtime_state: 'not_loaded' });
    expect(classifyAck({ state: 'entry_blocked' }, false)).toEqual({ outcome: 'blocked', runtime_state: 'entry_blocked' });
    expect(classifyAck({ state: 'loaded' }, false)).toEqual({ outcome: 'loaded', runtime_state: 'loaded' });
  });
});
