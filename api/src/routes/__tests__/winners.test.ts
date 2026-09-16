import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import { resolve } from 'node:path';

type QueryLog = { text: string; values: unknown[] };
const queries: QueryLog[] = [];
let responses: unknown[][] = [];

// postgres.js query objects are both template fragments and awaitable. The stub
// preserves that shape so the route's incremental query composition is exercised.
const sql = ((parts: TemplateStringsArray, ...values: unknown[]) => {
  queries.push({ text: parts.join('?'), values });
  return {
    then: (resolve: (rows: unknown[]) => unknown, reject?: (reason: unknown) => unknown) =>
      Promise.resolve(responses.shift() ?? []).then(resolve, reject),
  };
}) as any;

mock.module('../db', () => ({ sql }));
const db = resolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(db, () => ({ sql }));
mock.module(db.replace(/\.ts$/, ''), () => ({ sql }));

let router: any;
beforeAll(async () => {
  router = (await import('../winners')).default;
});
beforeEach(() => {
  queries.length = 0;
  responses = [];
});

const allSql = () => queries.map((query) => query.text).join('\n');

describe('#1460 winner list sub-floor filter', () => {
  test('excludes non-pass floor outcomes by default', async () => {
    responses = [[{ id: 'pass-winner', sl_floor_status: 'pass' }]];

    const response = await router.request('/api/winners');

    expect(response.status).toBe(200);
    expect(await response.json()).toEqual([{ id: 'pass-winner', sl_floor_status: 'pass' }]);
    expect(allSql()).toContain("AND w.sl_floor_status = 'pass'");
  });

  test('includes sub-floor outcomes only when include_subfloor=true', async () => {
    responses = [[{ id: 'failed-winner', sl_floor_status: 'fail' }]];

    const response = await router.request('/api/winners?include_subfloor=true');

    expect(response.status).toBe(200);
    expect(await response.json()).toEqual([{ id: 'failed-winner', sl_floor_status: 'fail' }]);
    expect(allSql()).not.toContain("AND w.sl_floor_status = 'pass'");
  });
});

describe('#1946 full-population Explorer search', () => {
  test('finds an edge-rejected winner outside the default card population', async () => {
    responses = [[{
      id: '2510b94e-bad5-491d-824b-35c26e293638',
      name: 'Quantum Sentinel-03fb',
      strategy_type_id: 'bb_fade',
      instrument_id: 'NG.v.0',
      status: 'discovered',
      sl_floor_status: 'pass',
      edge_status: 'edge_rejected',
    }]];

    const response = await router.request('/api/winners/search?q=Quantum%20Sentinel-03fb');

    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ truncated: false, matches: [expect.objectContaining({
      id: '2510b94e-bad5-491d-824b-35c26e293638',
      exclusion_reasons: ['Out-of-sample edge validation rejected'],
    })] });
    expect(allSql()).toContain("COALESCE(w.name, '') ILIKE");
    expect(allSql()).toContain('w.strategy_type_id ILIKE');
    expect(allSql()).toContain('LIMIT 101');
    expect(allSql()).toContain("ESCAPE '!'");
    expect(allSql()).toContain('r.optimization_mode = w.winner_mode');
  });

  test('returns an eligible older strategy as a normal full-population search result', async () => {
    responses = [[{
      id: 'fc7a5340-f3a1-46dd-8cd5-f8194700e9ca',
      name: 'Shadow Samurai-58ba',
      strategy_type_id: 'stoch_pop',
      instrument_id: 'MGC.v.0',
      status: 'discovered',
      sl_floor_status: 'pass',
      edge_status: 'edge_validated',
    }]];

    const response = await router.request('/api/winners/search?q=Shadow%20Samurai-58ba');
    const body = await response.json();

    expect(response.status).toBe(200);
    expect(body.matches[0]).toMatchObject({
      id: 'fc7a5340-f3a1-46dd-8cd5-f8194700e9ca',
      name: 'Shadow Samurai-58ba',
      exclusion_reasons: [],
    });
  });

  test('uses the UUID primary key path case-insensitively without inventing an exclusion', async () => {
    responses = [[{
      id: 'fcf35a41-15f4-44b5-8d55-abd76bdd48f9',
      name: 'Prime Dragon-67ca',
      status: 'discovered',
      sl_floor_status: 'pass',
      edge_status: 'edge_validated',
    }]];

    const response = await router.request('/api/winners/search?q=FCF35A41-15F4-44B5-8D55-ABD76BDD48F9');
    const body = await response.json();

    expect(response.status).toBe(200);
    expect(body.matches[0].exclusion_reasons).toEqual([]);
    expect(allSql()).toContain('w.id = ?::uuid');
    expect(allSql()).not.toContain('w.id::text');
  });

  test('treats LIKE metacharacters literally and reports a truncated broad result', async () => {
    responses = [Array.from({ length: 101 }, (_, index) => ({
      id: `winner-${index}`,
      name: `Literal %_${index}`,
      status: 'discovered',
      sl_floor_status: 'pass',
      edge_status: 'edge_validated',
    }))];

    const response = await router.request('/api/winners/search?q=%25_');
    const body = await response.json();

    expect(response.status).toBe(200);
    expect(body.matches).toHaveLength(100);
    expect(body.truncated).toBe(true);
    expect(queries.flatMap((entry) => entry.values)).toContain('%!%!_%');
  });

  test('rejects an empty lookup instead of running an unbounded query', async () => {
    const response = await router.request('/api/winners/search?q=');
    expect(response.status).toBe(400);
    expect(queries).toHaveLength(0);
  });

  test('rejects an overlong query before touching the database', async () => {
    const response = await router.request(`/api/winners/search?q=${'x'.repeat(201)}`);
    expect(response.status).toBe(400);
    expect(await response.json()).toEqual({ error: 'q must be 200 characters or fewer' });
    expect(queries).toHaveLength(0);
  });
});

describe('#1460 winner detail stop-loss floor payload', () => {
  test('returns the persisted verdict and numeric stop-loss floor inputs', async () => {
    responses = [[{
      id: '11111111-1111-4111-8111-111111111111',
      raw_results: null,
      sl_floor_status: 'fail',
      sl_ticks: '2',
      min_sl_ticks: '14',
    }]];

    const response = await router.request('/api/winners/11111111-1111-4111-8111-111111111111');

    expect(response.status).toBe(200);
    expect((await response.json()).sl_floor).toEqual({ status: 'fail', sl_ticks: 2, min_sl_ticks: 14 });
    expect(allSql()).toContain("COALESCE(w.sl_floor_status, 'unknown') AS sl_floor_status");
    expect(allSql()).toContain("jsonb_typeof(r.parameters->'sl_ticks')");
    expect(allSql()).toContain('LEFT JOIN instrument_sl_floor slf ON slf.instrument_id = w.instrument_id');
  });
});
