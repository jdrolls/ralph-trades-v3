/**
 * Route test for GET /api/leaderboard/candidates (#772, wave 2/5 of #769).
 *
 * Mocks `../db` with a tagged-template stub that (a) records every SQL fragment
 * the route composes so per-gate filters can be asserted, and (b) returns
 * fixture candidate rows / a count so the response envelope can be checked.
 * Does NOT require a live database. Does NOT mutate state.
 *
 * Run: `bun test api/src/routes/__tests__/candidate-leaderboard.test.ts`
 */

import { describe, expect, test, mock, beforeAll, beforeEach } from 'bun:test';
import { resolve as pathResolve } from 'node:path';

type LogEntry = { q: string; vals: unknown[] };
const queryLog: LogEntry[] = [];
const identifierLog: string[] = [];
let legacyCandidateView = false;

const fixtureRow = {
  winner_id: 'w-1',
  firm: 'bulenox',
  winner_name: 'Alpha Monk-1ebd',
  strategy_type_id: 'donchian_long',
  instrument_id: 'CL.v.0',
  winner_mode: 'pa',
  sl_floor_status: 'pass',
  edge_status: 'edge_validated',
  profit_factor: '1.85',
  max_drawdown: '-1200.5',
  best_session: 'RTH',
  session_verdict_kind: 'discovered',
  session_grid_version: 3,
  session_oos_pvalue: '0.012',
  oos_trade_count: '142',
  trades_per_tradeable_day: '2.4',
  news_safe: true,
  news_pct_pnl: '0.03',
  contract_compatible: true,
  eval_score: '88.5',
  pa_score: '91.2',
  account_size: 50000,
  eval_pass_rate: '0.92',
  pa_survival_rate: '0.83',
  eval_avg_days: '4.1',
  pa_avg_cycles: '2.6',
  scored_at: '2026-06-23T14:05:00Z',
  data_end_timestamp: '2026-06-22T00:00:00Z',
  economic_publication_epoch_key: 'firm-score-corrected-economics-v2',
  ft_graduated_eval_at: '2026-05-22T00:00:00Z',
  ft_graduated_pa_at: null,
  ft_forward_score_eval: '0.74',
  ft_forward_score_pa: null,
  ft_sim_trade_count: '40',
  ft_status: 'graduated',
  live_seat_count: 2,
  current_grid_version: 3,
  stale_session: false,
  gate_session: 'passed',
  gate_daily: 'passed',
  gate_forward_test: 'passed',
  gate_execution_verified: 'passed',
  gate_news_safe: 'passed',
  gate_contract_compatible: 'passed',
};

// Tagged-template stub. Distinguishes three call shapes:
//   - `sql(col)`        → identifier helper: arg is a plain string. Record + return marker.
//   - `sql`SELECT ...`` → real query (contains 'candidate_leaderboard'): return rows/count Promise.
//   - `sql`AND ...`` / `sql```    → filter fragment / sort keyword: record, return marker.
function makeSqlStub() {
  const stub = ((strings: TemplateStringsArray | string, ...vals: unknown[]) => {
    // Identifier helper: sql('pa_score')
    if (typeof strings === 'string') {
      identifierLog.push(strings);
      return { __identifier: strings };
    }
    const joined = Array.isArray(strings) ? strings.join('?') : String(strings);
    queryLog.push({ q: joined, vals });
    if (joined.includes('COUNT(*)')) {
      if (legacyCandidateView) return Promise.reject(new Error('column economic_publication_epoch_key does not exist'));
      return Promise.resolve([{ count: '57' }]);
    }
    if (joined.includes('SELECT * FROM candidate_leaderboard')) {
      if (legacyCandidateView) return Promise.reject(new Error('column economic_publication_epoch_key does not exist'));
      return Promise.resolve([fixtureRow]);
    }
    // Filter fragment / sort keyword — interpolated, never awaited.
    return { __fragment: joined, vals };
  }) as any;
  return stub;
}

mock.module('../db', () => ({ sql: makeSqlStub() }));
const dbAbsPath = pathResolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(dbAbsPath, () => ({ sql: makeSqlStub() }));
mock.module(dbAbsPath.replace(/\.ts$/, ''), () => ({ sql: makeSqlStub() }));

let router: any;
beforeAll(async () => {
  const mod = await import('../leaderboard');
  router = mod.default;
});

beforeEach(() => {
  queryLog.length = 0;
  identifierLog.length = 0;
  legacyCandidateView = false;
});

/** All recorded fragment/query text concatenated, for substring assertions. */
function allSql(): string {
  return queryLog.map((e) => e.q).join('\n');
}
function allVals(): unknown[] {
  return queryLog.flatMap((e) => e.vals);
}

describe('GET /api/leaderboard/candidates — envelope + source (ISC-1)', () => {
  test('reads candidate_leaderboard and returns {candidates, pagination}', async () => {
    const res = await router.request('/api/leaderboard/candidates');
    expect(res.status).toBe(200);
    const body = await res.json();
    expect(allSql()).toContain('candidate_leaderboard');
    expect(Array.isArray(body.candidates)).toBe(true);
    expect(body.candidates.length).toBe(1);
    expect(body.pagination.total).toBe(57);
    expect(allSql()).toContain('economic_publication_epoch_key IS NOT NULL');
  });

  test('each entry carries the structured gates object (ISC-2)', async () => {
    const res = await router.request('/api/leaderboard/candidates');
    const body = await res.json();
    const e = body.candidates[0];
    expect(e.gates.session.verdict).toBe('discovered');
    expect(e.gates.session.stale).toBe(false);
    expect(e.gates.daily.passes).toBe(true);
    expect(e.gates.forward_test.graduated_eval).toBe(true);
    expect(e.gates.forward_test.graduated_pa).toBe(false);
    expect(e.gates.execution_verified).toBe(true);
    expect(e.gates.news_safe).toBe(true);
    expect(e.gates.contract_compatible).toBe(true);
    // numeric/timestamp coercion through the route
    expect(e.pa_score).toBe(91.2);
    expect(e.data_end_timestamp).toBe('2026-06-22T00:00:00.000Z');
  });

  test('an existing pre-#1899 view fails closed instead of serving legacy rows', async () => {
    legacyCandidateView = true;
    const originalError = console.error;
    console.error = () => {};
    try {
      const res = await router.request('/api/leaderboard/candidates');
      expect(res.status).toBe(503);
      const body = await res.json();
      expect(body.candidates).toEqual([]);
      expect(body.error).toContain('migrate_2026-09-14_1899_z_candidate_publication.sql');
    } finally {
      console.error = originalError;
    }
  });
});

describe('GET /api/leaderboard/candidates — per-gate filters (ISC-3)', () => {
  test('ny_validated_only adds discovered + RTH + NOT-stale predicate', async () => {
    await router.request('/api/leaderboard/candidates?ny_validated_only=true');
    expect(allSql()).toContain("session_verdict_kind = 'discovered'");
    expect(allSql()).toContain("best_session = 'RTH'");
    // load-bearing: must NOT be laxer than FindStrategy's current-grid gate
    expect(allSql()).toContain('stale_session IS FALSE');
  });

  test('contract_compatible_only filters contract_compatible IS TRUE', async () => {
    await router.request('/api/leaderboard/candidates?contract_compatible_only=true');
    expect(allSql()).toContain('contract_compatible IS TRUE');
  });

  test('execution_verified_only filters gate_execution_verified', async () => {
    await router.request('/api/leaderboard/candidates?execution_verified_only=true');
    expect(allSql()).toContain("gate_execution_verified = 'passed'");
  });

  test('graduated_only filters gate_forward_test', async () => {
    await router.request('/api/leaderboard/candidates?graduated_only=true');
    expect(allSql()).toContain("gate_forward_test = 'passed'");
  });

  test('news_safe_only filters news_safe IS TRUE', async () => {
    await router.request('/api/leaderboard/candidates?news_safe_only=true');
    expect(allSql()).toContain('news_safe IS TRUE');
  });

  test('min_tpd binds a parameterized threshold', async () => {
    await router.request('/api/leaderboard/candidates?min_tpd=1.5');
    expect(allSql()).toContain('trades_per_tradeable_day >=');
    expect(allVals()).toContain(1.5);
  });

  test('no filters → no gate predicates leak into the query', async () => {
    await router.request('/api/leaderboard/candidates');
    expect(allSql()).not.toContain("gate_execution_verified = 'passed'");
    expect(allSql()).not.toContain('news_safe IS TRUE');
  });

  test('account_size defaults to 50000 (one row per winner+firm grain)', async () => {
    await router.request('/api/leaderboard/candidates');
    expect(allSql()).toContain('account_size =');
    expect(allVals()).toContain(50000);
  });

  test('account_size=all disables the size filter', async () => {
    await router.request('/api/leaderboard/candidates?account_size=all');
    expect(allSql()).not.toContain('account_size =');
  });

  test('explicit account_size overrides the default', async () => {
    await router.request('/api/leaderboard/candidates?account_size=100000');
    expect(allVals()).toContain(100000);
    expect(allVals()).not.toContain(50000);
  });

  test('garbage / non-integer account_size rejects to the 50000 default', async () => {
    for (const bad of ['abc', '50000x', '0', '-5', '50000.5']) {
      queryLog.length = 0;
      await router.request(`/api/leaderboard/candidates?account_size=${bad}`);
      expect(allVals()).toContain(50000);
    }
  });

  test('identity filters parameterize their values (no interpolation)', async () => {
    await router.request('/api/leaderboard/candidates?firm=bulenox&strategy=orb&instrument=YM.v.0&mode=pa');
    expect(allVals()).toContain('bulenox');
    expect(allVals()).toContain('orb');
    expect(allVals()).toContain('YM.v.0');
    expect(allVals()).toContain('pa');
  });
});

describe('GET /api/leaderboard/candidates — gate-aware sort whitelist', () => {
  test('valid sort resolves to its column identifier', async () => {
    await router.request('/api/leaderboard/candidates?sort=eval_score');
    expect(identifierLog).toContain('eval_score');
  });

  test('unknown sort falls back to default pa_score (no injection)', async () => {
    await router.request("/api/leaderboard/candidates?sort=pa_score;DROP TABLE winners");
    expect(identifierLog).toContain('pa_score');
    expect(identifierLog).not.toContain('pa_score;DROP TABLE winners');
  });

  test('eval mode defaults to eval_score when sort is omitted', async () => {
    await router.request('/api/leaderboard/candidates?mode=eval');
    expect(identifierLog).toContain('eval_score');
  });

  test('invalid mode returns 400 without querying', async () => {
    queryLog.length = 0;
    const res = await router.request('/api/leaderboard/candidates?mode=ALL');
    expect(res.status).toBe(400);
    expect(await res.json()).toEqual({ error: 'mode must be eval or pa' });
    expect(queryLog).toHaveLength(0);
  });

  test('limit=999999 is clamped to 200', async () => {
    const res = await router.request('/api/leaderboard/candidates?limit=999999');
    expect(res.status).toBe(200);
    expect(allVals()).toContain(200);
    expect(allVals()).not.toContain(999999);
  });

  test('prototype keys do not bypass the whitelist (hasOwnProperty guard)', async () => {
    for (const proto of ['constructor', '__proto__', 'toString', 'hasOwnProperty']) {
      identifierLog.length = 0;
      const res = await router.request(`/api/leaderboard/candidates?sort=${proto}`);
      expect(res.status).toBe(200);
      // resolves to the default column identifier, never an inherited function
      expect(identifierLog).toContain('pa_score');
      for (const id of identifierLog) expect(typeof id).toBe('string');
    }
  });

  test('order direction fragment flips ASC/DESC', async () => {
    // the sort-direction fragment is its own stub call (q exactly 'ASC'/'DESC'),
    // distinct from the always-present `winner_id ASC` tiebreak in the main query.
    await router.request('/api/leaderboard/candidates?order=asc');
    expect(queryLog.some((e) => e.q === 'ASC')).toBe(true);
    queryLog.length = 0;
    await router.request('/api/leaderboard/candidates'); // default desc
    expect(queryLog.some((e) => e.q === 'DESC')).toBe(true);
    expect(queryLog.some((e) => e.q === 'ASC')).toBe(false);
  });
});
