/** Read-only contract tests for issue #1090. No database is opened or mutated. */
import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import { resolve as pathResolve } from 'node:path';

type Query = { text: string; values: unknown[] };
const queries: Query[] = [];
let queryError = false;

const fixtureBaseline = {
  strategy_type_id: 'orb',
  instrument_id: 'NQ.v.0',
  timeframe: '1m',
  category_key: 'orb:NQ.v.0:1m',
  firm: 'apex',
  phase: 'eval',
  variant_count: 3,
  compatible_count: 3,
  best_winner_id: 'winner-2',
  best_winner_name: 'Honest current winner',
  best_winner_params: {},
  display_score: 100,
  recent_score: 12.5,
  recent_score_at: '2099-07-14T00:00:00Z',
  forward_score: 61.2,
  forward_score_at: '2099-07-14T00:00:00Z',
  ranking_score: 2.75,
  discovery_score: 99.33,
  ranking_provenance: 'fresh_net_profit / abs(fresh_max_drawdown)',
  display_score_provenance: 'fresh_score (capped display metric)',
  pass_rate: 80,
  duration: 4.2,
  duration_label: 'Average eval days to pass',
  duration_unit: 'days',
  rescored_at: '2099-07-14T00:00:00Z',
  fresh_data_end: '2099-07-13T00:00:00Z',
  eligibility_status: 'Eligible',
  status_reason: 'Current causal evidence is eligible',
  edge_status: 'edge_validated',
  validated_count: 2,
  discovered_count: 1,
  rejected_count: 0,
};
let fixture = { ...fixtureBaseline };

function sqlStub(strings: TemplateStringsArray | string, ...values: unknown[]) {
  if (typeof strings === 'string') return { identifier: strings };
  let text = '';
  const bound: unknown[] = [];
  strings.forEach((part, index) => {
    text += part;
    if (index >= values.length) return;
    const value = values[index] as Query | { identifier: string } | unknown;
    if (value && typeof value === 'object' && 'text' in value && 'values' in value) {
      text += value.text;
      bound.push(...value.values);
    } else if (value && typeof value === 'object' && 'identifier' in value) {
      text += value.identifier;
    } else {
      text += '?';
      bound.push(value);
    }
  });
  const query = { text, values: bound };
  if (text.includes('SELECT COUNT(*) AS count FROM normalized')) {
    queries.push(query);
    return Promise.resolve([{ count: '1' }]);
  }
  if (text.includes('SELECT * FROM normalized')) {
    queries.push(query);
    if (queryError) return Promise.reject(new Error('fixture query failure'));
    return Promise.resolve([{ ...fixture }]);
  }
  return query;
}

mock.module('../db', () => ({ sql: sqlStub }));
const dbPath = pathResolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(dbPath, () => ({ sql: sqlStub }));
mock.module(dbPath.replace(/\.ts$/, ''), () => ({ sql: sqlStub }));

let router: any;
beforeAll(async () => { router = (await import('../leaderboard')).default; });
beforeEach(() => {
  queries.length = 0;
  queryError = false;
  fixture = { ...fixtureBaseline };
});

const allSql = () => queries.map((query) => query.text).join('\n');
const allValues = () => queries.flatMap((query) => query.values);

describe('GET /api/categories/firm/:firm normalized contract', () => {
  test('Apex uses uncapped causal rank evidence, honest representative, and deterministic ties', async () => {
    const response = await router.request('/api/categories/firm/apex');
    expect(response.status).toBe(200);
    const body = await response.json();
    expect(body.categories[0]).toMatchObject({
      category_key: 'orb:NQ.v.0:1m',
      display_score: 100,
      recent_score: 12.5,
      forward_score: 61.2,
      ranking_score: 2.75,
      eligibility_status: 'Eligible',
      stale: false,
    });
    expect(body.semantics.ranking_score).toContain('Uncapped');
    expect(allSql()).toContain('w.fresh_net_profit / NULLIF(ABS(w.fresh_max_drawdown), 0)');
    expect(allSql()).toContain('COALESCE(fresh_data_end > NOW()');
    expect(allSql()).toContain('r.optimization_mode =');
    expect(allSql()).toContain('apex_pass_rate * 100.0 AS pass_rate');
    expect(allSql()).not.toContain('ORDER BY\n            fresh_score DESC');
    expect(allSql()).toContain('loser_tier ASC');
    expect(allSql()).toContain('fresh_profit_factor DESC NULLS LAST');
    expect(allSql()).toContain("CASE eligibility_status WHEN 'Eligible' THEN 0");
    expect(allSql()).toContain('discovery_score DESC NULLS LAST');
    expect(allSql()).toContain('id DESC');
    expect(allSql()).toContain('category_key ASC');
  });

  test('non-Apex uses a LEFT JOIN fixed universe and representative semantics', async () => {
    const response = await router.request('/api/categories/firm/tradeify?phase=pa');
    expect(response.status).toBe(200);
    const body = await response.json();
    expect(body.semantics.universe).toContain('All active winner categories');
    expect(body.semantics.pass_rate).toContain('Representative winner');
    expect(body.semantics.duration).toContain('PA cycles');
    expect(allSql()).toContain('LEFT JOIN winner_firm_scores_current');
    expect(allSql()).toContain('firm_data_end AS fresh_data_end');
    expect(allSql()).not.toContain('COALESCE(firm_data_end, fresh_data_end)');
    expect(allSql()).not.toContain('COALESCE(wfs.data_end_timestamp');
    expect(allSql()).toContain('w.winner_mode =');
    expect(allSql()).toContain('r.optimization_mode =');
    expect(allSql()).toContain("WHEN NOT has_firm_score_row THEN 'Pending'");
    expect(allSql()).toContain("WHEN contract_compatible IS FALSE THEN 'Ineligible'");
    expect(allSql()).toContain("THEN 'Unscored'");
  });

  test('only persisted floor passes can contribute variants, representatives, or Eligible status', async () => {
    await router.request('/api/categories/firm/apex');
    expect(allSql()).toContain("w.sl_floor_status = 'pass'");
    queries.length = 0;
    await router.request('/api/categories/firm/tradeify');
    expect(allSql()).toContain("w.sl_floor_status = 'pass'");
  });

  test('unknown firm and phase fail visibly', async () => {
    expect((await router.request('/api/categories/firm/not-a-firm')).status).toBe(400);
    expect((await router.request('/api/categories/firm/apex?phase=bogus')).status).toBe(400);
  });

  test('query failure is non-2xx so the dashboard cannot render an empty success', async () => {
    queryError = true;
    const response = await router.request('/api/categories/firm/apex');
    expect(response.status).toBe(500);
    expect((await response.json()).error).toContain('unavailable');
  });

  test('strategy, instrument, stale, and eligibility filters are server-side', async () => {
    await router.request('/api/categories/firm/mffu?strategy=orb&instrument=YM.v.0&hide_stale=true&eligible_only=true');
    expect(allValues()).toContain('orb');
    expect(allValues()).toContain('YM.v.0');
    expect(allSql()).toContain('fresh_data_end > NOW()');
    expect(allSql()).toContain("eligibility_status = 'Eligible'");
  });

  test('unknown freshness fails safe to Stale when rows are not hidden', async () => {
    fixture.fresh_data_end = null as unknown as string;
    const body = await (await router.request('/api/categories/firm/apex')).json();
    expect(body.categories[0].stale).toBe(true);
    expect(body.categories[0].eligibility_status).toBe('Stale');
    expect(body.categories[0].status_reason).toContain('unknown');
  });

  test('dated freshness is visibly Stale and preserves age evidence', async () => {
    fixture.fresh_data_end = '2000-01-01T00:00:00Z';
    const body = await (await router.request('/api/categories/firm/tradeify')).json();
    expect(body.categories[0].stale).toBe(true);
    expect(body.categories[0].eligibility_status).toBe('Stale');
    expect(body.categories[0].staleness_days).toBeGreaterThan(5);
  });

  test('explicit non-eligible status is retained with its reason', async () => {
    fixture.eligibility_status = 'Ineligible';
    fixture.status_reason = 'Representative contract is incompatible with firm rules';
    const body = await (await router.request('/api/categories/firm/bulenox')).json();
    expect(body.categories[0].eligibility_status).toBe('Ineligible');
    expect(body.categories[0].status_reason).toContain('incompatible');
  });

  test('recent and forward score sorts use their normalized columns', async () => {
    await router.request('/api/categories/firm/apex?sort=recent');
    expect(allSql()).toContain('recent_score DESC NULLS LAST');

    queries.length = 0;
    await router.request('/api/categories/firm/tradeify?sort=forward');
    expect(allSql()).toContain('forward_score DESC NULLS LAST');
  });

  test('sort keys are whitelisted and retain deterministic secondary keys', async () => {
    await router.request('/api/categories/firm/apex?sort=score;DROP%20TABLE%20winners');
    expect(allValues()).not.toContain('score;DROP TABLE winners');
    expect(allSql()).toContain('ranking_score DESC NULLS LAST');
    expect(allSql()).toContain('category_key ASC');
  });

  // ── #1489: verdict-aware tabs — edge_status + verdict filter ──────────────

  test('apex branch exposes edge_status + verdict counts in the normalized SELECT', async () => {
    await router.request('/api/categories/firm/apex');
    expect(allSql()).toContain('edge_status');
    expect(allSql()).toContain('AS validated_count');
    expect(allSql()).toContain('AS discovered_count');
    expect(allSql()).toContain('AS rejected_count');
    // tiebreaker present in ranked ORDER BY
    expect(allSql()).toContain("(edge_status IN ('edge_rejected', 'edge_rejected_final')) ASC");
  });

  test('non-apex branch exposes edge_status + verdict counts in the normalized SELECT', async () => {
    await router.request('/api/categories/firm/tradeify?phase=pa');
    expect(allSql()).toContain('w.edge_status');
    expect(allSql()).toContain('AS validated_count');
    expect(allSql()).toContain('AS discovered_count');
    expect(allSql()).toContain('AS rejected_count');
    expect(allSql()).toContain("(edge_status IN ('edge_rejected', 'edge_rejected_final')) ASC");
  });

  test("verdict=validated_only produces AND edge_status = 'edge_validated'", async () => {
    await router.request('/api/categories/firm/apex?verdict=validated_only');
    expect(allSql()).toContain("edge_status = 'edge_validated'");
  });

  test("verdict=exclude_rejected (default) produces IS DISTINCT FROM 'edge_rejected'", async () => {
    await router.request('/api/categories/firm/apex');
    expect(allSql()).toContain("edge_status IS DISTINCT FROM 'edge_rejected'");
    expect(allSql()).toContain("edge_status IS DISTINCT FROM 'edge_rejected_final'");
  });

  test('verdict=all does NOT include the edge_status filter', async () => {
    await router.request('/api/categories/firm/apex?verdict=all');
    // The WHERE-clause filter fragments must be absent. The COUNT(*) FILTER
    // expressions always mention edge_status, so check for the AND-prefixed
    // filter form that only appears in the normalized WHERE clause.
    expect(allSql()).not.toContain("AND edge_status = 'edge_validated'");
    expect(allSql()).not.toContain("AND edge_status IS DISTINCT FROM 'edge_rejected'");
  });

  test('an invalid verdict value falls back to exclude_rejected', async () => {
    await router.request('/api/categories/firm/apex?verdict=bogus');
    expect(allSql()).toContain("AND edge_status IS DISTINCT FROM 'edge_rejected'");
    // The validated_only WHERE filter must be absent (counts always mention it).
    expect(allSql()).not.toContain("AND edge_status = 'edge_validated'");
  });

  test('fixture row carries edge_status and verdict counts', async () => {
    const body = await (await router.request('/api/categories/firm/apex')).json();
    expect(body.categories[0]).toMatchObject({
      edge_status: 'edge_validated',
      validated_count: 2,
      discovered_count: 1,
      rejected_count: 0,
    });
  });
});
