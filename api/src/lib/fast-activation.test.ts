import { describe, expect, test } from 'bun:test';
import type { SQL } from '../db';
import {
  classifyAck,
  directForbiddenGates,
  resolveFastActivationRiskLimits,
  stopFloorProxyRisk,
  warnStopFloorProxyRisk,
} from './fast-activation';

function diagnosticQuery(row: Record<string, unknown> | null, shouldFail = false): SQL {
  return ((strings: TemplateStringsArray, ...values: unknown[]) => {
    void strings;
    void values;
    if (shouldFail) return Promise.reject(new Error('telemetry unavailable'));
    return Promise.resolve(row ? [row] : []);
  }) as unknown as SQL;
}

async function capturedErrors(run: () => Promise<void>): Promise<unknown[][]> {
  const original = console.error;
  const calls: unknown[][] = [];
  console.error = ((...args: unknown[]) => { calls.push(args); }) as typeof console.error;
  try {
    await run();
    return calls;
  } finally {
    console.error = original;
  }
}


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

  test('logs below-floor proxy risk for the fast activation path without vetoing it', async () => {
    expect(stopFloorProxyRisk(4, 5)).toBe(true);
    const calls = await capturedErrors(() => warnStopFloorProxyRisk(diagnosticQuery({
      sim_account_id: 1, winner_id: 'winner-1', instrument_id: 'CL.v.0', sl_ticks: 4, floor: 5,
    }), 42, 'fast_activation'));
    expect(calls).toHaveLength(1);
    expect(calls[0]?.[0]).toBe('🚨 seat_enable_stop_floor_proxy_broker_rejection_risk');
    expect(calls[0]?.[1]).toMatchObject({ live_strategy_id: 42, activation_path: 'fast_activation', sl_ticks: 4, instrument_floor_ticks: 5 });
  });

  test('logs missing or non-numeric proxy stops for assignment activation, while a valid floor is quiet', async () => {
    for (const slTicks of [null, 'not-a-number']) {
      const calls = await capturedErrors(() => warnStopFloorProxyRisk(diagnosticQuery({
        sim_account_id: 2, winner_id: 'winner-2', instrument_id: 'NQ.v.0', sl_ticks: slTicks, floor: 5,
      }), 43, 'assignment_activation'));
      expect(calls).toHaveLength(1);
      expect(calls[0]?.[1]).toMatchObject({ activation_path: 'assignment_activation', sl_ticks: null });
    }
    expect(stopFloorProxyRisk(5, 5)).toBe(false);
    const validCalls = await capturedErrors(() => warnStopFloorProxyRisk(diagnosticQuery({
      sim_account_id: 2, winner_id: 'winner-2', instrument_id: 'NQ.v.0', sl_ticks: 5, floor: 5,
    }), 43, 'assignment_activation'));
    expect(validCalls).toHaveLength(0);
  });

  test('telemetry lookup failure logs an observability warning but does not reject activation', async () => {
    const calls = await capturedErrors(() => warnStopFloorProxyRisk(diagnosticQuery(null, true), 44, 'fast_activation'));
    expect(calls).toEqual([['seat_enable_stop_floor_proxy_telemetry_unavailable', {
      live_strategy_id: 44, activation_path: 'fast_activation',
    }]]);
  });
});
