import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import { resolve } from 'node:path';

type QueryLog = { text: string; values: unknown[] };
const queries: QueryLog[] = [];
let responses: unknown[][] = [];
let unsafeDelayMs = 0;
let unsafeShouldFail = false;

const sql: any = (parts: TemplateStringsArray, ...values: unknown[]) => {
  queries.push({ text: parts.join('?'), values });
  if (unsafeShouldFail) {
    return {
      then: (_resolve: (rows: unknown[]) => unknown, reject?: (reason: unknown) => unknown) =>
        Promise.reject(new Error('sql failed')).then(undefined, reject),
    };
  }
  return {
    then: (resolveFn: (rows: unknown[]) => unknown, reject?: (reason: unknown) => unknown) =>
      Promise.resolve(responses.shift() ?? []).then(resolveFn, reject),
  };
};
sql.unsafe = (text: string, values: unknown[] = []) => {
  queries.push({ text, values });
  if (unsafeShouldFail) return Promise.reject(new Error('sql failed'));
  const rows = responses.shift() ?? [];
  if (unsafeDelayMs > 0) {
    const delay = unsafeDelayMs;
    return new Promise((resolveFn) => setTimeout(() => resolveFn(rows), delay));
  }
  return Promise.resolve(rows);
};

mock.module('../db', () => ({ sql }));
const db = resolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(db, () => ({ sql }));
mock.module(db.replace(/\.ts$/, ''), () => ({ sql }));

let router: any;
let resetCache: () => void;
beforeAll(async () => {
  const mod = await import('../learning');
  router = mod.default;
  resetCache = () => mod._scoreDistributionCache.reset();
});
beforeEach(() => {
  queries.length = 0;
  responses = [];
  unsafeDelayMs = 0;
  unsafeShouldFail = false;
  resetCache();
});

const allSql = () => queries.map((query) => query.text).join('\n');

function distRows(overrides: Array<Record<string, unknown>> = []) {
  const rows = overrides.length
    ? overrides
    : [{ bucket: 10, count: 4, percentage: 100, total_count: 4, avg_score: 12, median_score: 10, metric_version: 'v1', metric_version_mixed: false, bin_width: 10 }];
  return rows.map((row) => ({
    bucket: 10,
    count: 4,
    percentage: 100,
    total_count: 4,
    avg_score: 12,
    median_score: 10,
    metric_version: 'v1',
    metric_version_mixed: false,
    bin_width: 10,
    ...row,
  }));
}

describe('#1702 period enum', () => {
  test('unknown period returns 400 and does not query', async () => {
    const response = await router.request('/api/learning/score-distribution?mode=eval&period=nope');
    expect(response.status).toBe(400);
    expect(await response.json()).toEqual({ error: 'period must be 7d, 30d, 90d, or all' });
    expect(queries).toHaveLength(0);
  });

  test('omitted period defaults to all (no interval clause)', async () => {
    responses = [distRows()];
    const response = await router.request('/api/learning/score-distribution?mode=eval');
    expect(response.status).toBe(200);
    const body = await response.json();
    expect(body.metadata.period).toBe('all');
    expect(allSql()).not.toContain("INTERVAL '7 days'");
    expect(allSql()).not.toContain("INTERVAL '30 days'");
    expect(allSql()).not.toContain("INTERVAL '90 days'");
  });

  test('period=7d includes the 7-day interval', async () => {
    responses = [distRows()];
    await router.request('/api/learning/score-distribution?mode=eval&period=7d');
    expect(allSql()).toContain("INTERVAL '7 days'");
    expect(allSql()).not.toContain("INTERVAL '30 days'");
  });
});

describe('#1702 cache coalescing and truthful failures', () => {
  test('eight concurrent identical misses issue one SQL query', async () => {
    responses = [distRows([{ bucket: 20, count: 8, total_count: 8 }])];
    unsafeDelayMs = 40;
    const pending = Array.from({ length: 8 }, () =>
      router.request('/api/learning/score-distribution?mode=eval&period=30d'),
    );
    const results = await Promise.all(pending);
    expect(results.every((res: Response) => res.status === 200)).toBe(true);
    const bodies = await Promise.all(results.map((res: Response) => res.json()));
    expect(bodies.every((body: { distribution: Array<{ count: number }> }) => body.distribution[0].count === 8)).toBe(true);
    expect(queries.filter((q) => q.text.includes('filtered_runs')).length).toBe(1);
  });

  test('SQL failure with empty cache is HTTP 500, not empty success', async () => {
    unsafeShouldFail = true;
    const response = await router.request('/api/learning/score-distribution?mode=eval&period=all');
    expect(response.status).toBe(500);
    const body = await response.json();
    expect(body.error).toBe('score distribution query failed');
    expect(body.distribution).toBeUndefined();
    expect(body.metadata).toBeUndefined();
  });

  test('SQL failure after a cached payload returns stale:true', async () => {
    responses = [distRows([{ bucket: 40, count: 3, total_count: 3 }])];
    const warm = await router.request('/api/learning/score-distribution?mode=pa&period=90d');
    expect(warm.status).toBe(200);
    const { _scoreDistributionCache } = await import('../learning');
    _scoreDistributionCache.expireAllForTests();
    unsafeShouldFail = true;
    const staleRes = await router.request('/api/learning/score-distribution?mode=pa&period=90d');
    expect(staleRes.status).toBe(200);
    const staleBody = await staleRes.json();
    expect(staleBody.metadata.stale).toBe(true);
    expect(staleBody.distribution[0].count).toBe(3);
    expect(staleBody.metadata.mode).toBe('pa');
  });

  test('failed inflight is removed so the next request retries', async () => {
    unsafeShouldFail = true;
    expect((await router.request('/api/learning/score-distribution?mode=eval&period=7d')).status).toBe(500);
    unsafeShouldFail = false;
    responses = [distRows([{ bucket: 10, count: 9, total_count: 9 }])];
    const retry = await router.request('/api/learning/score-distribution?mode=eval&period=7d');
    expect(retry.status).toBe(200);
    expect((await retry.json()).distribution[0].count).toBe(9);
    expect(queries.filter((q) => q.text.includes('filtered_runs')).length).toBe(2);
  });
});

describe('#1702 activity pagination and error contract', () => {
  test('limit=999999 is clamped to 100', async () => {
    responses = [[{ run_id: '1' }]];
    const response = await router.request('/api/learning/activity?limit=999999');
    expect(response.status).toBe(200);
    const boundValues = queries.flatMap((query) => query.values);
    expect(boundValues).toContain(100);
    expect(boundValues).not.toContain(999999);
  });

  test('limit=abc falls back to 20, not NaN', async () => {
    responses = [[{ run_id: '1' }]];
    const response = await router.request('/api/learning/activity?limit=abc');
    expect(response.status).toBe(200);
    const boundValues = queries.flatMap((query) => query.values);
    expect(boundValues).toContain(20);
    expect(boundValues.every((value) => typeof value !== 'number' || !Number.isNaN(value))).toBe(true);
  });

  test('activity SQL failure is HTTP 500, not []', async () => {
    unsafeShouldFail = true;
    const response = await router.request('/api/learning/activity');
    expect(response.status).toBe(500);
    expect(await response.json()).toEqual({ error: 'activity query failed' });
  });
});
