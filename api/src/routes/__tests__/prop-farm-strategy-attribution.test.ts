import { afterAll, beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import { resolve } from 'node:path';

process.env.RALPH_API_INTERNAL_SECRET = 'prop-farm-attribution-test-secret-32!';
let responses: any[][] = [];
const queries: string[] = [];
const queryValues: unknown[][] = [];
const sql = ((parts: TemplateStringsArray, ...values: unknown[]) => {
  queries.push(parts.join('?'));
  queryValues.push(values);
  return Promise.resolve(responses.shift() ?? []);
}) as any;
mock.module('../db', () => ({ sql }));
const db = resolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(db, () => ({ sql }));
mock.module(db.replace(/\.ts$/, ''), () => ({ sql }));

// This focused route test needs only Hono's GET registration and middleware chain.
// Mocking that small surface keeps the existing SQL-mock pattern self-contained
// when dependencies are not installed in the checkout.
function matchRoute(pattern: string, pathname: string): Record<string, string> | null {
  const patternParts = pattern.split('/').filter(Boolean);
  const pathParts = pathname.split('/').filter(Boolean);
  if (patternParts.length !== pathParts.length) return null;
  const params: Record<string, string> = {};
  for (let i = 0; i < patternParts.length; i += 1) {
    const part = patternParts[i];
    if (part.startsWith(':')) params[part.slice(1)] = pathParts[i];
    else if (part !== pathParts[i]) return null;
  }
  return params;
}

class TestHono {
  private middleware: Array<(c: any, next: () => Promise<Response>) => Promise<Response>> = [];
  private routes = new Map<string, (c: any) => Promise<Response>>();

  use(_path: string, handler: (c: any, next: () => Promise<Response>) => Promise<Response>) {
    this.middleware.push(handler);
  }

  get(path: string, handler: (c: any) => Promise<Response>) {
    this.routes.set(path, handler);
  }

  post(_path: string, _handler: (c: any) => Promise<Response>) {}
  put(_path: string, _handler: (c: any) => Promise<Response>) {}
  patch(path: string, handler: (c: any) => Promise<Response>) { this.routes.set(path, handler); }

  async request(path: string, options: { headers?: Record<string, string>; method?: string; body?: unknown } = {}) {
    const url = new URL(path, 'http://test');
    let params: Record<string, string> = {};
    let handler = this.routes.get(url.pathname);
    if (!handler) {
      for (const [pattern, candidate] of this.routes) {
        const matched = matchRoute(pattern, url.pathname);
        if (matched) {
          handler = candidate;
          params = matched;
          break;
        }
      }
    }
    if (!handler) return new Response('not found', { status: 404 });
    const headers = new Headers(options.headers);
    const c = {
      req: {
        method: options.method ?? 'GET',
        url: url.toString(),
        param: (key: string) => params[key],
        query: (key: string) => url.searchParams.get(key) ?? undefined,
        header: (key: string) => headers.get(key) ?? undefined,
        json: async () => options.body,
      },
      json: (body: unknown, status = 200) => Response.json(body, { status }),
    };
    const dispatch = async (index: number): Promise<Response> => {
      if (index === this.middleware.length) return handler(c);
      return this.middleware[index](c, () => dispatch(index + 1));
    };
    return dispatch(0);
  }
}
mock.module('hono', () => ({ Hono: TestHono }));

let router: any;
const auth = { authorization: `Bearer ${process.env.RALPH_API_INTERNAL_SECRET}` };

const liveAttributedAccount = {
  id: 33,
  firm: 'tradeify',
  status: 'pa_active',
  sim_account_id: 25,
  account_size: 50000,
  current_balance: 49000,
  // The STORED prop_farm_accounts columns, carrying the real 2026-07-31 pfa 33 drift:
  // the row says orb / MNQ.v.0 while the seat actually runs trend_crossover / GC.
  winner_id: 117,
  strategy_type: 'orb',
  instrument: 'MNQ.v.0',
  winner_name: 'Stale ORB MNQ',
  // The DERIVED columns from the enabled live_strategies row on sim_account_id 25.
  derived_winner_id: 902,
  derived_strategy_type: 'trend_crossover',
  derived_instrument: 'GC.v.0',
  derived_winner_name: 'Trend Crossover GC',
  strategy_attribution_derived: true,
  sim_account_name: 'SimCT-Tradeify-2',
};

const historicalAccount = {
  id: 34,
  firm: 'bulenox',
  status: 'blown',
  sim_account_id: 26,
  account_size: 50000,
  current_balance: 47000,
  winner_id: 117,
  strategy_type: 'orb',
  instrument: 'MNQ.v.0',
  winner_name: 'Historical ORB MNQ',
  // No enabled live_strategies row: the lateral contributes NULLs.
  derived_winner_id: null,
  derived_strategy_type: null,
  derived_instrument: null,
  derived_winner_name: null,
  strategy_attribution_derived: false,
  sim_account_name: 'SimCT-Bulenox-1',
};

beforeAll(async () => {
  router = (await import('../prop-farm')).default;
});

beforeEach(() => {
  responses = [];
  queries.length = 0;
  queryValues.length = 0;
});

afterAll(() => mock.restore());

describe('prop-farm account strategy attribution', () => {
  test('uses enabled live-strategy values rather than pfa 33-style stale attribution', async () => {
    responses = [[liveAttributedAccount]];

    const response = await router.request('/api/prop-farm/accounts', { headers: auth });
    expect(response.status).toBe(200);
    const [account] = await response.json();

    expect(account.winner_id).toBe(902);
    expect(account.strategy_type).toBe('trend_crossover');
    expect(account.instrument).toBe('GC.v.0');
    expect(account.winner_name).toBe('Trend Crossover GC');
    expect(account.strategy_attribution_derived).toBe(true);
    expect(account.strategy_type).not.toBe('orb');
    expect(account.instrument).not.toBe('MNQ.v.0');
    expect(account.winner_name).not.toBe('Stale ORB MNQ');
    expect(account.drawdown_remaining).toBe(1000);
    // The derived_* scratch columns are an internal transport, not part of the
    // response contract the dashboard consumes.
    expect(account).not.toHaveProperty('derived_winner_id');
    expect(account).not.toHaveProperty('derived_strategy_type');
    expect(account).not.toHaveProperty('derived_instrument');
    expect(account).not.toHaveProperty('derived_winner_name');
  });

  test('retains stored historical attribution when a blown seat has no enabled strategy', async () => {
    responses = [[historicalAccount]];

    const response = await router.request('/api/prop-farm/accounts?status=blown', { headers: auth });
    expect(response.status).toBe(200);
    const [account] = await response.json();

    expect(account.winner_id).toBe(117);
    expect(account.strategy_type).toBe('orb');
    expect(account.instrument).toBe('MNQ.v.0');
    expect(account.winner_name).toBe('Historical ORB MNQ');
    expect(account.strategy_attribution_derived).toBe(false);
    expect(account.drawdown_remaining).toBe(-500);
  });

  test('keeps the deterministic enabled-live-strategy lateral in every filter branch', async () => {
    const paths = [
      '/api/prop-farm/accounts?status=pa_active&firm=bulenox',
      '/api/prop-farm/accounts?status=pa_active',
      '/api/prop-farm/accounts?firm=bulenox',
      '/api/prop-farm/accounts',
    ];
    responses = paths.map(() => [liveAttributedAccount]);

    for (const path of paths) {
      const response = await router.request(path, { headers: auth });
      expect(response.status).toBe(200);
    }

    expect(queries).toHaveLength(4);
    expect(queryValues[0]).toEqual(['pa_active', 'bulenox']);
    expect(queryValues[1]).toEqual(['pa_active']);
    expect(queryValues[2]).toEqual(['bulenox']);
    expect(queryValues[3]).toEqual([]);
    for (const query of queries) {
      expect(query).toContain('ls.winner_id AS derived_winner_id');
      expect(query).toContain('ls.strategy_type_id AS derived_strategy_type');
      expect(query).toContain('ls.instrument_id AS derived_instrument');
      expect(query).toContain('(ls.id IS NOT NULL) AS strategy_attribution_derived');
      expect(query).toContain('LEFT JOIN LATERAL');
      expect(query).toContain('FROM live_strategies ls');
      expect(query).toContain('LEFT JOIN winners w2 ON w2.id = ls.winner_id');
      expect(query).toContain('ls.sim_account_id = pfa.sim_account_id AND ls.is_enabled = TRUE');
      // A dead account must not inherit the CURRENT occupant of a reused seat
      // (sim 32 has carried pfa 16/32/39/41). Verified against prod rows: without
      // this guard closed pfa 39 rendered as orb/MYM.v.0 instead of stoch_pop/SI.v.0.
      expect(query).toContain("AND pfa.status NOT IN ('blown', 'closed')");
      expect(query).toContain('ORDER BY ls.id');
      expect(query).toContain('LIMIT 1');
      expect(query).toContain('SELECT pfa.*');
      // Regression guard: never re-introduce a second column literally named
      // winner_id/strategy_type/instrument next to pfa.* — that would hand
      // correctness back to the driver's duplicate-column mapping order.
      expect(query).not.toContain('AS winner_id');
      expect(query).not.toContain('AS strategy_type');
      expect(query).not.toContain('AS instrument');
    }
  });
});

describe('Apex intraday balance snapshots', () => {
  test('persists cash as current_balance and historical NT equity peak as HWM', async () => {
    const observedAt = new Date().toISOString();
    responses = [
      [{ account_name: 'APEX55', firm: ' Apex ', status: ' EVAL ', apex_trail_type: ' INTRADAY ', account_size: 50000, created_at: '2026-01-01T00:00:00Z' }],
      [{ cash_value: '49532.30', net_liquidation: '49735.84', observed_at: observedAt }],
      [{ historical_net_liquidation_peak: '51985.84' }],
      [{ id: 55, firm: 'Apex', account_size: 50000, current_balance: '49532.30', high_water_mark: '51985.84' }],
    ];

    const response = await router.request('/api/prop-farm/accounts/55/balance', {
      method: 'PATCH', headers: auth, body: { from_snapshot: true },
    });
    expect(response.status).toBe(200);
    expect(queries).toHaveLength(4);
    expect(queries[2]).toContain('MAX(net_liquidation)');
    expect(queryValues[2]).toEqual(['APEX55', '2026-01-01T00:00:00Z']);
    expect(queryValues[3]).toEqual(['49532.30', 51985.84, 55]);
  });

  test('refuses a null latest equity sample without writing balance or HWM', async () => {
    responses = [
      [{ account_name: 'APEX55', firm: 'Apex', status: 'eval', apex_trail_type: 'intraday', account_size: 50000 }],
      [{ cash_value: '49532.30', net_liquidation: null, observed_at: new Date().toISOString() }],
    ];
    const response = await router.request('/api/prop-farm/accounts/55/balance', {
      method: 'PATCH', headers: auth, body: { from_snapshot: true },
    });
    expect(response.status).toBe(409);
    expect(queries).toHaveLength(2);
  });

  test('refuses a null latest cash sample without writing balance or HWM', async () => {
    responses = [
      [{ account_name: 'APEX55', firm: 'Apex', status: 'eval', apex_trail_type: 'intraday', account_size: 50000 }],
      [{ cash_value: null, net_liquidation: '49735.84', observed_at: new Date().toISOString() }],
    ];
    const response = await router.request('/api/prop-farm/accounts/55/balance', {
      method: 'PATCH', headers: auth, body: { from_snapshot: true },
    });
    expect(response.status).toBe(409);
    expect(queries).toHaveLength(2);
  });

  test('manual intraday cash override cannot manufacture an equity HWM', async () => {
    responses = [
      [{ account_name: 'APEX55', firm: 'Apex', status: 'eval', apex_trail_type: 'intraday', account_size: 50000, created_at: '2026-01-01T00:00:00Z', high_water_mark: '50000' }],
      [{ historical_net_liquidation_peak: '52000' }],
      [{ id: 55, current_balance: '53000', high_water_mark: '52000' }],
    ];
    const response = await router.request('/api/prop-farm/accounts/55/balance', {
      method: 'PATCH', headers: auth, body: { current_balance: '53000' },
    });
    expect(response.status).toBe(200);
    expect(queryValues[2]).toEqual(['53000', 52000, 55]);
  });

  test('refuses an implausible equity peak before writing an eval HWM', async () => {
    responses = [
      [{ account_name: 'APEX55', firm: 'apex', status: 'eval', apex_trail_type: 'intraday', account_size: 50000, created_at: '2026-01-01T00:00:00Z', high_water_mark: '50000' }],
      [{ cash_value: '49532.30', net_liquidation: '49735.84', observed_at: new Date().toISOString() }],
      [{ historical_net_liquidation_peak: '65000' }],
    ];
    const response = await router.request('/api/prop-farm/accounts/55/balance', {
      method: 'PATCH', headers: auth, body: { from_snapshot: true },
    });
    expect(response.status).toBe(409);
    expect(queries).toHaveLength(3);
  });

  test('allows a 150K eval peak above the old fixed cap and seeds a zero HWM', async () => {
    responses = [
      [{ account_name: 'APEX150', firm: 'apex', status: 'eval', apex_trail_type: 'intraday', account_size: 150000, created_at: '2026-01-01T00:00:00Z', high_water_mark: '0' }],
      [{ cash_value: '160500', net_liquidation: '161000', observed_at: new Date().toISOString() }],
      [{ historical_net_liquidation_peak: '161000' }],
      [{ id: 150, current_balance: '160500', high_water_mark: '161000' }],
    ];
    const response = await router.request('/api/prop-farm/accounts/150/balance', {
      method: 'PATCH', headers: auth, body: { from_snapshot: true },
    });
    expect(response.status).toBe(200);
    expect(queryValues[3]).toEqual(['160500', 161000, 150]);
  });

  test('rejects a 50K peak beyond its target-scaled sanity bound', async () => {
    responses = [
      [{ account_name: 'APEX55', firm: 'apex', status: 'eval', apex_trail_type: 'intraday', account_size: 50000, created_at: '2026-01-01T00:00:00Z', high_water_mark: '50000' }],
      [{ cash_value: '50000', net_liquidation: '50000', observed_at: new Date().toISOString() }],
      [{ historical_net_liquidation_peak: '57000' }],
    ];
    const response = await router.request('/api/prop-farm/accounts/55/balance', {
      method: 'PATCH', headers: auth, body: { from_snapshot: true },
    });
    expect(response.status).toBe(409);
    expect(queries).toHaveLength(3);
  });

  test('rejects a 150K downward outlier before changing balance or HWM', async () => {
    responses = [
      [{ account_name: 'APEX150', firm: 'apex', status: 'eval', apex_trail_type: 'intraday', account_size: 150000, created_at: '2026-01-01T00:00:00Z', high_water_mark: '150000' }],
      [{ cash_value: '139000', net_liquidation: '139000', observed_at: new Date().toISOString() }],
      [{ historical_net_liquidation_peak: '150000' }],
    ];
    const response = await router.request('/api/prop-farm/accounts/150/balance', {
      method: 'PATCH', headers: auth, body: { from_snapshot: true },
    });
    expect(response.status).toBe(409);
    expect(queries).toHaveLength(3);
  });

  test('rejects non-finite manual Apex intraday balance before any write', async () => {
    responses = [[{ account_name: 'APEX55', firm: 'Apex', status: 'eval', apex_trail_type: 'intraday', account_size: 50000, created_at: '2026-01-01T00:00:00Z', high_water_mark: '50000' }]];
    const response = await router.request('/api/prop-farm/accounts/55/balance', {
      method: 'PATCH', headers: auth, body: { current_balance: 'NaN' },
    });
    expect(response.status).toBe(400);
    expect(queries).toHaveLength(1);
  });

  test('Apex intraday PA does not use eval-only equity HWM math', async () => {
    responses = [
      [{ account_name: 'APEX-PA', firm: 'apex', status: 'pa_active', apex_trail_type: 'intraday' }],
      [{ cash_value: '53000', net_liquidation: '53000', observed_at: new Date().toISOString() }],
      [{ id: 77, current_balance: '53000' }],
    ];
    const response = await router.request('/api/prop-farm/accounts/77/balance', {
      method: 'PATCH', headers: auth, body: { from_snapshot: true },
    });
    expect(response.status).toBe(200);
    expect(queries).toHaveLength(3);
    expect(queryValues[2]).toEqual(['53000', '53000', 77]);
  });
});
