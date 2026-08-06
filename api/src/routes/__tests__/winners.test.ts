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
