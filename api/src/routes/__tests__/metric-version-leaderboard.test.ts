import { describe, expect, test, mock, beforeAll, beforeEach } from 'bun:test';
import { resolve as pathResolve } from 'node:path';

const queries: string[] = [];
const fixture = [
  { id: 'w-1', winner_metric_version: 'session-return-v1', run_metric_version: 'session-return-v1' },
];

const unsafe = async (query: string) => {
  queries.push(query);
  return query.includes('COUNT(*)') ? [{ count: '1' }] : fixture;
};
const sqlMock: any = { unsafe };

mock.module('../db', () => ({ sql: sqlMock }));
const dbAbsPath = pathResolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(dbAbsPath, () => ({ sql: sqlMock }));
mock.module(dbAbsPath.replace(/\.ts$/, ''), () => ({ sql: sqlMock }));

let router: any;
beforeAll(async () => {
  router = (await import('../leaderboard')).default;
});
beforeEach(() => queries.length = 0);

describe('metric-version leaderboard boundary', () => {
  test('surfaces metric_version in returned rows and SELECT', async () => {
    const response = await router.request('/api/leaderboard?metric_version=session-return-v1');
    expect(response.status).toBe(200);
    const body = await response.json();
    expect(body.winners[0].winner_metric_version).toBe('session-return-v1');
    expect(body.winners[0].run_metric_version).toBe('session-return-v1');
    expect(queries[0]).toContain('w.metric_version AS winner_metric_version');
    expect(queries[0]).toContain('r.metric_version AS run_metric_version');
  });

  test('escapes and applies metric_version filter to both paginated queries', async () => {
    await router.request("/api/leaderboard?metric_version=session-return-v1%27%20OR%20%271%27=%271");
    expect(queries).toHaveLength(2);
    for (const query of queries) {
      expect(query).toContain("w.metric_version = 'session-return-v1'' OR ''1''=''1'");
    }
  });
});
