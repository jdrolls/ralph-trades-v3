/**
 * Fixture test for /api/forward-test/bench/provisional response shape (issue #353).
 *
 * Strategy: mock the `postgres` module via Bun.plugin-style import override so
 * the route handler runs against a known fixture row set, then assert the
 * decorated response shape matches the PRD §7.6 contract.
 *
 * Run: `bun test api/src/routes/__tests__/forward-test-provisional.test.ts`
 *      (from repo root, OR `bun test` inside api/)
 *
 * Does NOT require a live database. Does NOT mutate state.
 */

import { describe, expect, test, mock, beforeAll } from 'bun:test';

// ─── Mock the db module BEFORE importing the route ─────────────────────────
// `forward-test.ts` does `import { sql } from '../db'`. We replace that with
// a tagged-template stub that returns canned rows for the queries we expect.
//
// The tagged-template signature: sql`...` returns a Promise<rows[]>.
// Nested sql`...` interpolations (like the `firmFilter`) just return passthrough
// objects — the stub ignores them and matches by overall query content.

type FixtureRow = Record<string, unknown>;

let lastQueryHadFirmFilter = false;
let provisionalQueryError: Error | null = null;

const fixtureProvisionalRows: FixtureRow[] = [
  {
    bench_row_id: 1001,
    winner_id: '21aa8527-093c-457a-8bbc-4e817467afd0',
    firm: 'bulenox',
    sim_account_id: 7,
    sim_trade_count: 8,
    sim_session_count: 5,
    sim_eligible_session_count: 5,
    forward_score_pa: 27.247,
    forward_score_eval: 27.247,
    forward_score_phase: 27.247,
    enrolled_at: '2026-05-22T00:00:38.588Z',
    days_on_bench: 1,
    trades_to_graduation: 12,
    winner_name: 'Alpha Monk-1ebd',
    instrument_id: 'CL.v.0',
    strategy_type_id: 'donchian_long',
    sim_account_name: 'SimRalph-7',
  },
  {
    bench_row_id: 1002,
    winner_id: '515e015d-cf05-440c-81b9-26f3588febfb',
    firm: 'bulenox',
    sim_account_id: 8,
    sim_trade_count: 25,
    sim_session_count: 12,
    sim_eligible_session_count: 12,
    forward_score_pa: 15.5,
    forward_score_eval: 15.5,
    forward_score_phase: 15.5,
    enrolled_at: '2026-05-08T00:00:00.000Z',
    days_on_bench: 15,
    trades_to_graduation: 0,
    winner_name: 'Phantom Storm-ff2b',
    instrument_id: 'YM.v.0',
    strategy_type_id: 'orb',
    sim_account_name: 'SimRalph-8',
  },
];

// Tagged-template stub. Hono's sql`...` calls land here.
function makeSqlStub() {
  const stub = ((strings: TemplateStringsArray, ...vals: unknown[]) => {
    const joined = strings.join(' ');
    // Detect "AND b.firm = " interpolation pattern → firmFilter passed in.
    // The route builds firmFilter as `sql`AND b.firm = ${firm}`` which expands
    // into the outer query's strings array; presence of "firm" in args is the
    // signal we want to assert against.
    const flat = JSON.stringify(vals);
    if (flat.includes('bulenox') || flat.includes('apex') || flat.includes('goat') || flat.includes('mffu') || flat.includes('tradeify') || flat.includes('lucid')) {
      lastQueryHadFirmFilter = true;
    }
    if (joined.includes('latest_snapshot') || joined.includes('bench_row_id')) {
      if (provisionalQueryError) return Promise.reject(provisionalQueryError);
      return Promise.resolve(fixtureProvisionalRows);
    }
    // Default: empty array (matches /summary, /bench original).
    return Promise.resolve([]);
  }) as any;
  return stub;
}

// Mock both the relative path the route uses AND the absolute resolved path.
// Bun matches by import specifier; the route does `from '../db'`, which
// resolves to api/src/db when forward-test.ts is loaded.
mock.module('../db', () => ({ sql: makeSqlStub() }));

// Resolve the absolute path to db.ts so we can mock the exact module spec the
// loader uses.
import { resolve as pathResolve } from 'node:path';
const dbAbsPath = pathResolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(dbAbsPath, () => ({ sql: makeSqlStub() }));
mock.module(dbAbsPath.replace(/\.ts$/, ''), () => ({ sql: makeSqlStub() }));

// Now import the route AFTER the mock is registered.
let router: any;
beforeAll(async () => {
  const mod = await import('../forward-test');
  router = mod.default;
});

// ─── Tests ─────────────────────────────────────────────────────────────────

describe('GET /api/forward-test/bench/provisional', () => {
  test('returns tier=provisional with non-calendar graduation evidence', async () => {
    const res = await router.request('/api/forward-test/bench/provisional?firm=bulenox');
    expect(res.status).toBe(200);
    const body = await res.json();
    expect(body.tier).toBe('provisional');
    expect(body.requires_bypass_bench_to_deploy).toBe(true);
    expect(body.thresholds.trades).toBe(20);
    expect(body.thresholds.forward_score).toBeCloseTo(0.7, 5);
    expect(body.thresholds).not.toHaveProperty('days');
    expect(Array.isArray(body.rows)).toBe(true);
    expect(body.rows.length).toBe(2);
  });

  test('each row retains diagnostic age but exposes no calendar graduation gate', async () => {
    const res = await router.request('/api/forward-test/bench/provisional?firm=bulenox');
    const body = await res.json();
    for (const row of body.rows) {
      expect(row.tier).toBe('provisional');
      expect(row.requires_bypass_bench).toBe(true);
      expect(row.graduation_distance).toBeDefined();
      expect(typeof row.graduation_distance.trades).toBe('string');
      expect(row.graduation_distance.score_threshold).toBeCloseTo(0.7, 5);
      expect(row.graduation_distance).not.toHaveProperty('days');
      expect(row).not.toHaveProperty('days_to_graduation');
      expect(typeof row.enrolled_at).toBe('string');
      expect(typeof row.days_on_bench).toBe('number');
    }
  });

  test('trade graduation distance strings match X/20 format', async () => {
    const res = await router.request('/api/forward-test/bench/provisional?firm=bulenox');
    const body = await res.json();
    const alphaMonk = body.rows.find((r: any) => r.winner_name === 'Alpha Monk-1ebd');
    expect(alphaMonk).toBeDefined();
    expect(alphaMonk.graduation_distance.trades).toBe('8/20');
    expect(alphaMonk.enrolled_at).toBe('2026-05-22T00:00:38.588Z');
    expect(alphaMonk.days_on_bench).toBe(1);

    const phantom = body.rows.find((r: any) => r.winner_name === 'Phantom Storm-ff2b');
    expect(phantom).toBeDefined();
    expect(phantom.graduation_distance.trades).toBe('25/20'); // over-threshold; arithmetic is honest
    expect(phantom.enrolled_at).toBe('2026-05-08T00:00:00.000Z');
    expect(phantom.days_on_bench).toBe(15);
  });

  test('phase=pa selects forward_score_pa explicitly', async () => {
    const res = await router.request('/api/forward-test/bench/provisional?firm=bulenox&phase=pa');
    const body = await res.json();
    expect(body.phase).toBe('pa');
    for (const row of body.rows) {
      expect(row.graduation_distance.score_phase).toBe('pa');
    }
  });

  test('error response also omits retired calendar-gate fields', async () => {
    provisionalQueryError = new Error('fixture query failure');
    try {
      const res = await router.request('/api/forward-test/bench/provisional?firm=bulenox');
      expect(res.status).toBe(200);
      const body = await res.json();
      expect(body.rows).toEqual([]);
      expect(body.error).toContain('fixture query failure');
      expect(body.thresholds).not.toHaveProperty('days');
      expect(body).not.toHaveProperty('days_to_graduation');
      expect(body).not.toHaveProperty('graduation_distance');
    } finally {
      provisionalQueryError = null;
    }
  });

  test('phase defaults to eval when unspecified or unknown', async () => {
    const res1 = await router.request('/api/forward-test/bench/provisional?firm=bulenox');
    expect((await res1.json()).phase).toBe('eval');
    const res2 = await router.request('/api/forward-test/bench/provisional?firm=bulenox&phase=garbage');
    expect((await res2.json()).phase).toBe('eval');
  });
});
