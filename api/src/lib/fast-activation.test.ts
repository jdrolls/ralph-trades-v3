import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import { createHmac } from 'node:crypto';
import { resolve as pathResolve } from 'node:path';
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

type RouteScenario = {
  conflict: boolean;
  eligible: boolean;
  pfaPresent: boolean;
  pfaStuck: boolean;
  stop: unknown;
  floor: unknown;
  assignmentReplay: boolean;
};

const routeQueries: Array<{ query: string; values: unknown[] }> = [];
let routeScenario: RouteScenario;
let routeTelemetryCancelCalls = 0;

function neverResolvingQuery<T>(): Promise<T> & { cancel: () => void } {
  const query = new Promise<T>(() => {}) as Promise<T> & { cancel: () => void };
  query.cancel = () => { routeTelemetryCancelCalls += 1; };
  return query;
}
const winnerId = '11111111-1111-4111-8111-111111111111';

const routeSql = ((strings: TemplateStringsArray | string, ...values: unknown[]) => {
  if (typeof strings === 'string') return { query: strings, values };
  const query = strings.join('?');
  routeQueries.push({ query, values });
  if (query.includes('SELECT instrument_id FROM winners')) return Promise.resolve([{ instrument_id: 'CL.v.0' }]);
  if (query.includes('SELECT ls.id, w.name as winner_name')) {
    return Promise.resolve(routeScenario.conflict ? [{ id: 99, winner_name: 'incumbent' }] : []);
  }
  if (query.includes('SELECT daily_loss_limit, max_drawdown')) return Promise.resolve([]);
  if (query.includes('SELECT EXISTS (') && query.includes('FROM prop_farm_accounts')) {
    return routeScenario.pfaStuck
      ? neverResolvingQuery<{ has_prop_farm_account: boolean }[]>()
      : Promise.resolve([{ has_prop_farm_account: routeScenario.pfaPresent }]);
  }
  if (query.includes('FROM live_strategies ls') && query.includes('LEFT JOIN instrument_sl_floor')) {
    return Promise.resolve([{ sim_account_id: 7, winner_id: winnerId, instrument_id: 'CL.v.0', sl_ticks: routeScenario.stop, floor: routeScenario.floor }]);
  }
  if (query.includes('INSERT INTO live_strategies')) return Promise.resolve([{ id: 42, winner_id: winnerId, sim_account_id: 7 }]);
  if (query.includes('SELECT COALESCE((live_strategy_activation_eligibility_for_values')) {
    return Promise.resolve([{ entry_eligible: routeScenario.eligible }]);
  }
  if (query.includes('FROM live_strategy_operator_events') && query.includes('request_key')) {
    return Promise.resolve(routeScenario.assignmentReplay ? [{
      live_strategy_id: 42,
      action: 'activate_normal',
      actor: 'operator-1',
      reason: 'Normal eligibility activation',
      payload: { gate_codes: [] },
    }] : []);
  }
  if (query.includes('SELECT sim_account_id FROM live_strategies')) return Promise.resolve([{ sim_account_id: 7 }]);
  if (query.includes('FROM live_strategies ls') && query.includes('activation_eligibility')) {
    return Promise.resolve([{ id: 42, winner_id: winnerId, sim_account_id: 7, execution_status: null,
      updated_at: '2026-01-01T00:00:00.000Z', edge_status: 'validated', gate_codes: [], fingerprint: 'fingerprint',
      configuration_snapshot: {}, activation_eligibility: { normal_eligible: true, gate_codes: [] } }]);
  }
  if (query.includes('SELECT w.instrument_id')) return Promise.resolve([{ instrument_id: 'CL.v.0' }]);
  if (query.includes('SELECT ls.id FROM live_strategies')) return Promise.resolve([]);
  if (query.includes('SELECT * FROM live_strategies WHERE id')) return Promise.resolve([{ id: 42, winner_id: winnerId }]);
  if (query.includes('UPDATE live_strategies SET is_enabled = TRUE')) return Promise.resolve([{ id: 42, winner_id: winnerId }]);
  return Promise.resolve([]);
}) as unknown as SQL;
(routeSql as any).begin = async (callback: (tx: SQL) => Promise<unknown>) => callback(routeSql);
(routeSql as any).array = (value: unknown) => value;
(routeSql as any).json = (value: unknown) => value;

// The route is dynamically loaded after its DB module is replaced, keeping the
// activation checks isolated from a real database.
const dbAbsPath = pathResolve(import.meta.dir, '..', 'db.ts');
mock.module('../db', () => ({ sql: routeSql }));
mock.module(dbAbsPath, () => ({ sql: routeSql }));
mock.module(dbAbsPath.replace(/\.ts$/, ''), () => ({ sql: routeSql }));

let liveRouter: { request: (input: string, init: RequestInit) => Promise<Response> };
beforeAll(async () => {
  process.env.RALPH_API_INTERNAL_SECRET = 'test-internal-secret';
  process.env.RALPH_OPERATOR_SIGNING_SECRET = 'test-operator-signing-secret-which-is-long-enough';
  liveRouter = (await import('../routes/live')).default;
});

beforeEach(() => {
  routeQueries.length = 0;
  routeTelemetryCancelCalls = 0;
  routeScenario = { conflict: false, eligible: true, pfaPresent: false, pfaStuck: false, stop: 5, floor: 5, assignmentReplay: false };
});

function directEnable(body: Record<string, unknown> = { sim_account_id: 7, contract_size: 1, max_positions: 1 }) {
  return liveRouter.request(`/api/live/strategies/${winnerId}/enable`, {
    method: 'POST',
    headers: { authorization: 'Bearer test-internal-secret', 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
}

function assignmentHeaders() {
  const subject = 'operator-1';
  const email = '';
  const signature = createHmac('sha256', process.env.RALPH_OPERATOR_SIGNING_SECRET!)
    .update(`${subject}\n${email}`)
    .digest('hex');
  return {
    authorization: 'Bearer test-internal-secret',
    'content-type': 'application/json',
    'x-ralph-operator-subject': subject,
    'x-ralph-operator-email': email,
    'x-ralph-operator-signature': signature,
  };
}


describe('fast activation gate and acknowledgement classification', () => {
  test('operator_direct never waives operational or unclassified gates', () => {
    expect(directForbiddenGates(['edge_rejected'], [{ gate_code: 'edge_rejected', gate_class: 'evidence_lifecycle_assignment', operator_direct_allowed: true }])).toEqual([]);
    expect(directForbiddenGates(['stop_floor', 'unknown'], [{ gate_code: 'stop_floor', gate_class: 'operational', operator_direct_allowed: false }])).toEqual(['stop_floor', 'unknown']);
  });

  test('direct enable conflict emits neither post-commit alarm nor telemetry query', async () => {
    routeScenario.conflict = true;
    const calls = await capturedErrors(async () => {
      const response = await directEnable();
      expect(response.status).toBe(409);
    });
    expect(calls).toEqual([]);
    expect(routeQueries.some(({ query }) => query.includes('FROM prop_farm_accounts'))).toBe(false);
    expect(routeQueries.some(({ query }) => query.includes('instrument_sl_floor'))).toBe(false);
  });

  test('direct enable eligibility failures remain blocking and skip post-commit diagnostics', async () => {
    routeScenario.eligible = false;
    const calls = await capturedErrors(async () => {
      const response = await directEnable();
      expect(response.status).toBe(422);
    });
    expect(calls).toEqual([]);
    expect(routeQueries.some(({ query }) => query.includes('FROM prop_farm_accounts'))).toBe(false);
  });

  test('direct enable returns its committed response after a bounded stuck follower diagnostic without cancelling it', async () => {
    routeScenario.pfaStuck = true;
    const startedAt = Date.now();
    const calls = await capturedErrors(async () => {
      const response = await directEnable();
      expect(response.status).toBe(200);
      expect(await response.json()).toMatchObject({ id: 42, winner_id: winnerId, sim_account_id: 7 });
    });
    const elapsedMs = Date.now() - startedAt;
    expect(elapsedMs).toBeGreaterThanOrEqual(1_000);
    expect(elapsedMs).toBeLessThan(2_500);
    expect(routeTelemetryCancelCalls).toBe(0);
    expect(calls).toEqual([['seat_enable_no_prop_farm_account_telemetry_timeout', {
      winnerId,
      sim_account_id: 7,
      activation_path: 'direct_enable',
      deadline_ms: 1500,
    }]]);
  }, 3_000);

  test('direct enable commits both absent and operator-provided limits before diagnostics', async () => {
    for (const body of [
      { sim_account_id: 7, contract_size: 1, max_positions: 1 },
      { sim_account_id: 7, contract_size: 1, max_positions: 1, daily_loss_limit: 500, max_drawdown: 1000 },
    ]) {
      routeQueries.length = 0;
      const calls = await capturedErrors(async () => {
        const response = await directEnable(body);
        expect(response.status).toBe(200);
      });
      const insert = routeQueries.find(({ query }) => query.includes('INSERT INTO live_strategies'));
      expect(insert).toBeDefined();
      expect(insert!.values).toEqual(expect.arrayContaining(
        'daily_loss_limit' in body ? [500, 1000] : [null, null],
      ));
      expect(calls[0]?.[0]).toBe('🚨 seat_enable_no_prop_farm_account');
      expect(calls[0]?.[1]).toMatchObject({
        note: expect.stringContaining('explicitly supplied limits or preserved existing/absent limits'),
      });
    }
  });

  test('assignment activation logs a proxy alarm once and keeps idempotent replay silent', async () => {
    routeScenario.stop = 4;
    const request = () => liveRouter.request('/api/live/assignments/42/activate', {
      method: 'POST', headers: assignmentHeaders(), body: JSON.stringify({ mode: 'normal', idempotency_key: 'replay-key' }),
    });
    const initialCalls = await capturedErrors(async () => {
      const response = await request();
      expect(response.status, await response.text()).toBe(200);
    });
    expect(initialCalls).toHaveLength(1);
    expect(initialCalls[0]?.[0]).toBe('🚨 seat_enable_stop_floor_proxy_broker_rejection_risk');

    routeScenario.assignmentReplay = true;
    const replayCalls = await capturedErrors(async () => {
      const response = await request();
      expect(response.status).toBe(200);
    });
    expect(replayCalls).toEqual([]);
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

  test('preserves existing zero and null limit representations', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      existingDailyLossLimit: 0,
      existingMaxDrawdown: null,
    })).toEqual({
      ok: true, dailyLossLimit: 0, maxDrawdown: null, source: 'existing',
    });
    expect(resolveFastActivationRiskLimits({
      followers: [],
      existingDailyLossLimit: null,
      existingMaxDrawdown: 0,
    })).toEqual({
      ok: true, dailyLossLimit: null, maxDrawdown: 0, source: 'existing',
    });
  });

  test('rejects a negative existing daily loss limit instead of carrying it forward', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      existingDailyLossLimit: -1,
      existingMaxDrawdown: null,
    })).toEqual({
      ok: false,
      code: 'existing_risk_limit_negative',
      detail: 'existing daily_loss_limit or max_drawdown cannot be negative',
    });
  });

  test('rejects a negative existing max drawdown instead of carrying it forward', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      existingDailyLossLimit: null,
      existingMaxDrawdown: -1,
    })).toEqual({
      ok: false,
      code: 'existing_risk_limit_negative',
      detail: 'existing daily_loss_limit or max_drawdown cannot be negative',
    });
  });

  test('rejects selected special or unparseable existing daily loss limits instead of clearing them', () => {
    for (const value of [Number.NaN, Infinity, -Infinity, 'NaN', 'Infinity', '-Infinity', '1e10000', 'not-a-number']) {
      expect(resolveFastActivationRiskLimits({
        followers: [],
        existingDailyLossLimit: value,
        existingMaxDrawdown: 5000,
      })).toEqual({
        ok: false,
        code: 'existing_risk_limit_invalid',
        detail: 'selected existing daily_loss_limit or max_drawdown must be finite numeric',
      });
    }
  });

  test('rejects a selected special existing max drawdown instead of clearing it', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      existingDailyLossLimit: 1500,
      existingMaxDrawdown: 'Infinity',
    })).toEqual({
      ok: false,
      code: 'existing_risk_limit_invalid',
      detail: 'selected existing daily_loss_limit or max_drawdown must be finite numeric',
    });
  });

  test('permits a positive requested daily loss limit to replace invalid existing data', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      requestedDailyLossLimit: 1500,
      existingDailyLossLimit: 'NaN',
      existingMaxDrawdown: 5000,
    })).toEqual({
      ok: true, dailyLossLimit: 1500, maxDrawdown: 5000, source: 'requested',
    });
  });

  test('permits a positive requested max drawdown to replace invalid existing data', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      requestedMaxDrawdown: 5000,
      existingDailyLossLimit: 1500,
      existingMaxDrawdown: '-Infinity',
    })).toEqual({
      ok: true, dailyLossLimit: 1500, maxDrawdown: 5000, source: 'requested',
    });
  });

  test('rejects the remaining invalid existing field after a requested override repairs the other', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      requestedDailyLossLimit: 1500,
      existingDailyLossLimit: 'NaN',
      existingMaxDrawdown: 'Infinity',
    })).toEqual({
      ok: false,
      code: 'existing_risk_limit_invalid',
      detail: 'selected existing daily_loss_limit or max_drawdown must be finite numeric',
    });
  });

  test('defensively rejects non-finite requested helper inputs', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      requestedDailyLossLimit: Number.NaN,
      existingDailyLossLimit: 1500,
      existingMaxDrawdown: 5000,
    })).toEqual({
      ok: false,
      code: 'requested_risk_limit_nonfinite',
      detail: 'requested daily_loss_limit or max_drawdown must be finite',
    });
  });

  test('permits a positive requested daily loss limit to replace a negative existing value', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      requestedDailyLossLimit: 1500,
      existingDailyLossLimit: -1,
      existingMaxDrawdown: 5000,
    })).toEqual({
      ok: true, dailyLossLimit: 1500, maxDrawdown: 5000, source: 'requested',
    });
  });

  test('permits a positive requested max drawdown to replace a negative existing value', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      requestedMaxDrawdown: 5000,
      existingDailyLossLimit: 1500,
      existingMaxDrawdown: -1,
    })).toEqual({
      ok: true, dailyLossLimit: 1500, maxDrawdown: 5000, source: 'requested',
    });
  });

  test('rejects a negative limit that remains after only the other limit is overridden', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      requestedDailyLossLimit: 1500,
      existingDailyLossLimit: -1,
      existingMaxDrawdown: -5000,
    })).toEqual({
      ok: false,
      code: 'existing_risk_limit_negative',
      detail: 'existing daily_loss_limit or max_drawdown cannot be negative',
    });
  });

  test('carries forward unchanged positive existing limits', () => {
    expect(resolveFastActivationRiskLimits({
      followers: [],
      existingDailyLossLimit: 1500,
      existingMaxDrawdown: 5000,
    })).toEqual({
      ok: true, dailyLossLimit: 1500, maxDrawdown: 5000, source: 'existing',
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

  test('logs unavailable telemetry, never measured risk, for absent or unparseable stops and floors', async () => {
    for (const { slTicks, floor, expectedStop, expectedFloor } of [
      { slTicks: undefined, floor: 5, expectedStop: null, expectedFloor: 5 },
      { slTicks: 'not-a-number', floor: 5, expectedStop: null, expectedFloor: 5 },
      { slTicks: Number.NaN, floor: 5, expectedStop: null, expectedFloor: 5 },
      { slTicks: 5, floor: null, expectedStop: 5, expectedFloor: null },
    ]) {
      const calls = await capturedErrors(() => warnStopFloorProxyRisk(diagnosticQuery({
        sim_account_id: 2, winner_id: 'winner-2', instrument_id: 'NQ.v.0', sl_ticks: slTicks, floor,
      }), 43, 'direct_enable'));
      expect(calls).toEqual([['seat_enable_stop_floor_proxy_telemetry_unavailable', expect.objectContaining({
        activation_path: 'direct_enable',
        sl_ticks: expectedStop,
        instrument_floor_ticks: expectedFloor,
        reason: 'stop_or_floor_unavailable',
      })]]);
      expect(calls.some(([event]) => event === '🚨 seat_enable_stop_floor_proxy_broker_rejection_risk')).toBe(false);
    }
    expect(stopFloorProxyRisk(5, 5)).toBe(false);
    const validCalls = await capturedErrors(() => warnStopFloorProxyRisk(diagnosticQuery({
      sim_account_id: 2, winner_id: 'winner-2', instrument_id: 'NQ.v.0', sl_ticks: 5, floor: 5,
    }), 43, 'direct_enable'));
    expect(validCalls).toHaveLength(0);
  });

  test('bounds a stuck floor query without cancelling it and absorbs a late rejection', async () => {
    let rejectLate!: (reason?: unknown) => void;
    const pending = new Promise<Record<string, unknown>[]>((_, reject) => { rejectLate = reject; }) as Promise<Record<string, unknown>[]> & { cancel: () => void };
    let cancelCalls = 0;
    pending.cancel = () => { cancelCalls += 1; };
    const q = ((strings: TemplateStringsArray, ...values: unknown[]) => {
      void strings;
      void values;
      return pending;
    }) as unknown as SQL;
    const unhandled: unknown[] = [];
    const onUnhandled = (reason: unknown) => { unhandled.push(reason); };
    process.on('unhandledRejection', onUnhandled);
    try {
      const startedAt = Date.now();
      const calls = await capturedErrors(() => warnStopFloorProxyRisk(q, 45, 'fast_activation', 20));
      expect(Date.now() - startedAt).toBeLessThan(250);
      expect(cancelCalls).toBe(0);
      expect(calls).toEqual([['seat_enable_stop_floor_proxy_telemetry_timeout', {
        live_strategy_id: 45,
        activation_path: 'fast_activation',
        deadline_ms: 20,
      }]]);
      rejectLate(new Error('late telemetry rejection'));
      await Bun.sleep(10);
      expect(unhandled).toEqual([]);
    } finally {
      process.off('unhandledRejection', onUnhandled);
    }
  });

  test('missing assignment telemetry logs unavailable without vetoing activation', async () => {
    const calls = await capturedErrors(() => warnStopFloorProxyRisk(diagnosticQuery(null), 46, 'assignment_activation'));
    expect(calls).toEqual([['seat_enable_stop_floor_proxy_telemetry_unavailable', {
      live_strategy_id: 46,
      activation_path: 'assignment_activation',
      reason: 'assignment_missing',
    }]]);
  });

  test('telemetry lookup failure logs an observability warning but does not reject activation', async () => {
    const calls = await capturedErrors(() => warnStopFloorProxyRisk(diagnosticQuery(null, true), 44, 'fast_activation'));
    expect(calls).toEqual([['seat_enable_stop_floor_proxy_telemetry_unavailable', {
      live_strategy_id: 44, activation_path: 'fast_activation',
    }]]);
  });
});
