import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import { resolve } from 'node:path';

type QueryLog = { text: string; values: unknown[] };
const queries: QueryLog[] = [];
let responses: unknown[][] = [];

const sql: any = (parts: TemplateStringsArray, ...values: unknown[]) => {
  queries.push({ text: parts.join('?'), values });
  return {
    then: (resolveFn: (rows: unknown[]) => unknown, reject?: (reason: unknown) => unknown) =>
      Promise.resolve(responses.shift() ?? []).then(resolveFn, reject),
  };
};
sql.unsafe = (text: string, values: unknown[] = []) => {
  queries.push({ text, values });
  return Promise.resolve(responses.shift() ?? []);
};

mock.module('../db', () => ({ sql }));
const db = resolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(db, () => ({ sql }));
mock.module(db.replace(/\.ts$/, ''), () => ({ sql }));

let router: any;
beforeAll(async () => {
  router = (await import('../learning')).default;
});
beforeEach(() => {
  queries.length = 0;
  responses = [];
});

const allSql = () => queries.map((query) => query.text).join('\n');
const allValues = () => queries.flatMap((query) => query.values);

function distRows(overrides: Array<Record<string, unknown>> = []) {
  const rows = overrides.length
    ? overrides
    : [{ bucket: 0, count: 1, percentage: 100, total_count: 1, avg_score: 10, median_score: 10, metric_version: 'v1', metric_version_mixed: false, bin_width: 10 }];
  return rows.map((row) => ({
    bucket: 0,
    count: 1,
    percentage: 100,
    total_count: 1,
    avg_score: 10,
    median_score: 10,
    metric_version: 'v1',
    metric_version_mixed: false,
    bin_width: 10,
    ...row,
  }));
}

describe('#1698 score-distribution mode contract', () => {
  test('missing mode returns 400 and does not query', async () => {
    const response = await router.request('/api/learning/score-distribution?period=all');
    expect(response.status).toBe(400);
    expect(await response.json()).toEqual({ error: 'mode must be eval or pa' });
    expect(queries).toHaveLength(0);
  });

  test('invalid mode returns 400 without interpolating the raw string', async () => {
    for (const mode of ['all', 'EVAL', "eval' OR '1'='1"]) {
      queries.length = 0;
      const response = await router.request(
        `/api/learning/score-distribution?mode=${encodeURIComponent(mode)}`,
      );
      expect(response.status).toBe(400);
      expect(await response.json()).toEqual({ error: 'mode must be eval or pa' });
      expect(queries).toHaveLength(0);
      expect(allSql()).not.toContain(mode);
    }
  });

  test("mode=eval filters optimization_mode = 'eval' and not pa", async () => {
    responses = [distRows([{ bucket: 50, count: 4, percentage: 100, total_count: 4, bin_width: 10 }])];
    const response = await router.request('/api/learning/score-distribution?mode=eval&period=all');
    expect(response.status).toBe(200);
    expect(allSql()).toContain("optimization_mode = 'eval'");
    expect(allSql()).not.toContain("optimization_mode = 'pa'");
    expect(allSql()).not.toContain('LEAST(');
  });

  test("mode=pa filters optimization_mode = 'pa'", async () => {
    responses = [distRows([{ bucket: 5000, count: 2, total_count: 2, bin_width: 5000 }])];
    const response = await router.request('/api/learning/score-distribution?mode=pa&period=all');
    expect(response.status).toBe(200);
    expect(allSql()).toContain("optimization_mode = 'pa'");
    expect(allSql()).not.toContain('LEAST(');
  });

  test('metric_version requests are not cached (unbounded public key)', async () => {
    responses = [
      distRows([{ bucket: 10, count: 1, total_count: 1, metric_version: 'v-a' }]),
      distRows([{ bucket: 10, count: 2, total_count: 2, metric_version: 'v-b' }]),
    ];
    await router.request('/api/learning/score-distribution?mode=eval&period=all&metric_version=v-a');
    await router.request('/api/learning/score-distribution?mode=eval&period=all&metric_version=v-b');
    expect(queries.filter((q) => q.text.includes('filtered_runs')).length).toBe(2);
  });

  test('cache key isolates eval from pa', async () => {
    responses = [
      distRows([{ bucket: 10, count: 11, total_count: 11, bin_width: 10, metric_version: 'eval-cache' }]),
      distRows([{ bucket: 5000, count: 22, total_count: 22, bin_width: 5000, metric_version: 'pa-cache' }]),
    ];
    const evalRes = await router.request('/api/learning/score-distribution?mode=eval&period=7d');
    const paRes = await router.request('/api/learning/score-distribution?mode=pa&period=7d');
    expect(evalRes.status).toBe(200);
    expect(paRes.status).toBe(200);
    const evalBody = await evalRes.json();
    const paBody = await paRes.json();
    expect(evalBody.metadata.mode).toBe('eval');
    expect(evalBody.distribution[0].count).toBe(11);
    expect(paBody.metadata.mode).toBe('pa');
    expect(paBody.distribution[0].count).toBe(22);
    expect(paBody.metadata.score_units).toBe('pa_extraction_ev');
    expect(queries.filter((q) => q.text.includes('filtered_runs')).length).toBe(2);
  });

  test('metadata includes mode, units, metric version, and bin_width', async () => {
    responses = [distRows([{
      bucket: 40,
      count: 8,
      percentage: 100,
      total_count: 8,
      avg_score: 41.2,
      median_score: 40,
      metric_version: 'session-return-v1',
      metric_version_mixed: false,
      bin_width: 10,
    }])];
    const body = await (await router.request('/api/learning/score-distribution?mode=eval&period=30d')).json();
    expect(body.metadata).toMatchObject({
      mode: 'eval',
      score_units: 'eval_score',
      metric_version: 'session-return-v1',
      metric_version_mixed: false,
      bin_width: 10,
      period: '30d',
    });
    expect(body.metadata.max_bucket).toBe(40);
  });

  test('SUM(count) equals metadata.total_count including buckets above 100', async () => {
    responses = [distRows([
      { bucket: 0, count: 10, percentage: 10, total_count: 100, bin_width: 5000 },
      { bucket: 50, count: 20, percentage: 20, total_count: 100, bin_width: 5000 },
      { bucket: 500, count: 30, percentage: 30, total_count: 100, bin_width: 5000 },
      { bucket: 48000, count: 40, percentage: 40, total_count: 100, bin_width: 5000 },
    ])];
    const body = await (await router.request('/api/learning/score-distribution?mode=pa&period=90d')).json();
    const sum = body.distribution.reduce((acc: number, row: { count: number }) => acc + row.count, 0);
    expect(sum).toBe(100);
    expect(body.metadata.total_count).toBe(100);
    expect(sum).toBe(body.metadata.total_count);
    expect(body.distribution.map((row: { bucket: number }) => row.bucket)).toEqual([0, 50, 500, 48000]);
  });

  test('eval bin_width is 10; PA SQL uses nice-width and does not clip at 100', async () => {
    responses = [distRows([{ bucket: 20, count: 3, total_count: 3, bin_width: 10 }])];
    const evalBody = await (await router.request(
      '/api/learning/score-distribution?mode=eval&period=90d&metric_version=eval-bins',
    )).json();
    expect(evalBody.metadata.bin_width).toBe(10);
    expect(allSql()).toContain('floor(score / 10) * 10');
    expect(allSql()).not.toContain('LEAST(');

    queries.length = 0;
    responses = [distRows([{ bucket: 45000, count: 5, total_count: 5, bin_width: 5000, max_score: 48360 }])];
    const paBody = await (await router.request(
      '/api/learning/score-distribution?mode=pa&period=30d&metric_version=pa-bins',
    )).json();
    expect(paBody.metadata.bin_width).toBeGreaterThan(10);
    expect(allSql()).toContain('/ 15.0');
    expect(allSql()).toContain('(1),(2),(5),(10),(20),(50),(100),(200),(500),(1000),(2000),(5000),(10000),(20000),(50000)');
    expect(allSql()).not.toContain('LEAST(');
    expect(allSql()).not.toContain('LEAST(score, 100)');
  });

  test('metric_version is bound as $1 rather than interpolated', async () => {
    responses = [distRows()];
    const injected = "session-return-v1' OR '1'='1";
    await router.request(
      `/api/learning/score-distribution?mode=eval&period=all&metric_version=${encodeURIComponent(injected)}`,
    );
    expect(allSql()).toContain('metric_version = $1');
    expect(allSql()).not.toContain(injected);
    expect(allValues()).toContain(injected);
  });
});

describe('#1698 activity mode contract', () => {
  test('omitted mode still queries and selects optimization_mode', async () => {
    responses = [[{ run_id: '1', optimization_mode: 'eval' }]];
    const response = await router.request('/api/learning/activity?limit=1');
    expect(response.status).toBe(200);
    expect(allSql()).toContain('optimization_mode');
  });

  test('invalid mode returns 400', async () => {
    const response = await router.request('/api/learning/activity?mode=ALL');
    expect(response.status).toBe(400);
    expect(queries).toHaveLength(0);
  });
});

describe('#1698 regime-performance mode contract', () => {
  test('missing mode returns 400 and does not query', async () => {
    const response = await router.request('/api/learning/regime-performance');
    expect(response.status).toBe(400);
    expect(await response.json()).toEqual({ error: 'mode must be eval or pa' });
    expect(queries).toHaveLength(0);
  });

  test('with mode filters optimization_mode and wraps units', async () => {
    responses = [[{
      strategy_type_id: 'orb',
      regime_id: 1,
      regime_name: 'trending',
      total_runs: 4,
      wins: 2,
      avg_optimization_score: 12.5,
      win_rate: 50,
      metric_version: 'v1',
    }]];
    const response = await router.request('/api/learning/regime-performance?mode=pa');
    expect(response.status).toBe(200);
    expect(allSql()).toContain('optimization_mode');
    expect(allSql()).toContain('r.optimization_score IS NOT NULL');
    expect(allSql()).not.toContain('apex_potential_score');
    expect(allValues()).toContain('pa');
    const body = await response.json();
    expect(body.mode).toBe('pa');
    expect(body.score_units).toBe('pa_extraction_ev');
    expect(body.performance).toHaveLength(1);
    expect(body.performance[0].strategy_type_id).toBe('orb');
  });
});
