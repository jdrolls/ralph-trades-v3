/**
 * Route tests for GET /api/home/today (#1703 efficiency pass). The database is
 * mocked — no connection, no writes. Covers: round-trip count (must be 2),
 * sargability + hygiene floor of the bounded scan, exact JSON shape/number
 * coercion parity with the pre-#1703 endpoint, and degraded empty-row behavior.
 */

import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import { resolve } from 'node:path';
import type { Hono } from 'hono';

type QueryLog = { text: string; values: unknown[] };
const queries: QueryLog[] = [];
let responses: unknown[][] = [];

// postgres.js query objects are both template fragments and awaitable. The stub
// preserves that shape so the route's awaited round trips are exercised in order.
type HomeSql = typeof import('../db')['sql'];
const sql = ((parts: TemplateStringsArray, ...values: unknown[]) => {
  queries.push({ text: parts.join('?'), values });
  return {
    then: (resolve: (rows: unknown[]) => unknown, reject?: (reason: unknown) => unknown) =>
      Promise.resolve(responses.shift() ?? []).then(resolve, reject),
  };
}) as unknown as HomeSql;

mock.module('../db', () => ({ sql }));
const db = resolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(db, () => ({ sql }));
mock.module(db.replace(/\.ts$/, ''), () => ({ sql }));

let router: Hono;
beforeAll(async () => {
  router = (await import('../home')).default;
});
beforeEach(() => {
  queries.length = 0;
  responses = [];
});

const allSql = () => queries.map((query) => query.text).join('\n');

// Mirrors the row shapes prod returns: numeric columns arrive as strings (postgres.js
// leaves DECIMAL/numeric unparsed), counts arrive as numbers, date/timestamptz as Date.
const tradeRow = {
  today_et: new Date('2026-09-09T00:00:00.000Z'),
  yesterday_et: new Date('2026-09-08T00:00:00.000Z'),
  yesterday_total_pnl: '-20443.5',
  yesterday_trade_count: 251,
  yesterday_wins: 39,
  yesterday_losses: 212,
  today_realized_pnl: '123.45',
  today_trade_count: 17,
  yesterday_per_account: [
    { account_name: 'SimRalph-8', pnl: 2500, trades: 1 },
    { account_name: 'SimRalph-33', pnl: 1650, trades: 7 },
    { account_name: 'SimCT-Bulenox-1', pnl: -49.5, trades: 2 },
  ],
};

const currentRow = {
  start_ts: new Date('2026-09-09T13:30:00.000Z'),
  end_ts: new Date('2026-09-09T20:00:00.000Z'),
  seconds_to_close: 19800,
  is_open: true,
  open_count: 3,
  notional: '123456.75',
  unrealized_pnl: '-87.25',
  active_strategies: 12,
  accounts_in_eval: 5,
  blown_24h: 1,
  near_blow_24h: 2,
};

describe('GET /api/home/today — round trips', () => {
  test('issues exactly two sequential SQL round trips', async () => {
    responses = [[tradeRow], [currentRow]];
    const response = await router.request('/api/home/today');
    expect(response.status).toBe(200);
    expect(queries.length).toBe(2);
  });

  test('bounded scan is sargable, carries the #24 hygiene floor, and has no ET-date WHERE predicate', async () => {
    responses = [[tradeRow], [currentRow]];
    await router.request('/api/home/today');

    const rollup = queries[0].text;
    expect(rollup).toContain("lp.opened_at >= '2026-03-25'");
    expect(rollup).toContain('lp.closed_at >= ?');
    expect(rollup).toContain('lp.closed_at < ?');
    // Non-sargable per-row ET-date equality in WHERE must be gone (FILTER on the
    // pre-computed closed_et column inside the bounded window is the sanctioned form).
    expect(allSql()).not.toContain("lp.closed_at AT TIME ZONE 'America/New_York')::date) =");
    // Both per-ET-day groupings still happen in SQL, verbatim.
    expect(rollup).toContain("((lp.closed_at AT TIME ZONE 'America/New_York')::date)");
    expect(rollup).toContain("((NOW() AT TIME ZONE 'America/New_York')::date)");
    // Session timestamps are computed in-database (round trip 2), not a third query.
    expect(queries[1].text).toContain("AT TIME ZONE 'America/New_York') AS start_ts");
    expect(queries[1].text).toContain('COALESCE');

    // Bounds bind as naive timestamp STRINGS (not Date → timestamptz OID 1184):
    // timestamp-vs-timestamp comparison stays sargable and session-TZ-independent.
    const [start, end] = queries[0].values as [string, string];
    expect(typeof start).toBe('string');
    expect(typeof end).toBe('string');
    expect(start).toMatch(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);
    expect(end).toMatch(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);
    const spanMs = Date.parse(`${end.replace(' ', 'T')}Z`) - Date.parse(`${start.replace(' ', 'T')}Z`);
    expect(spanMs).toBeGreaterThanOrEqual(5 * 86_400_000);
    expect(spanMs).toBeLessThanOrEqual(9 * 86_400_000);
    expect(Date.parse(`${start.replace(' ', 'T')}Z`)).toBeLessThan(Date.now());
    expect(Date.parse(`${end.replace(' ', 'T')}Z`)).toBeGreaterThan(Date.now());
  });
});

describe('GET /api/home/today — response shape parity', () => {
  test('preserves keys, nesting, and number coercion of the pre-#1703 response', async () => {
    responses = [[tradeRow], [currentRow]];
    const response = await router.request('/api/home/today');
    const body = await response.json();

    expect(body).toEqual({
      generated_at: expect.any(String),
      yesterday: {
        date: String(tradeRow.yesterday_et),
        total_pnl: -20443.5,
        trade_count: 251,
        wins: 39,
        losses: 212,
        per_account: [
          { account_name: 'SimRalph-8', pnl: 2500, trades: 1 },
          { account_name: 'SimRalph-33', pnl: 1650, trades: 7 },
          { account_name: 'SimCT-Bulenox-1', pnl: -49.5, trades: 2 },
        ],
      },
      open: { count: 3, notional: 123456.75, unrealized_pnl: -87.25 },
      today: {
        date: String(tradeRow.today_et),
        pnl: 123.45 + -87.25,
        realized_pnl: 123.45,
        unrealized_pnl: -87.25,
        trade_count: 17,
        active_strategies: 12,
      },
      session: {
        start: '2026-09-09T13:30:00.000Z',
        end: '2026-09-09T20:00:00.000Z',
        seconds_to_close: 19800,
        is_open: true,
        timezone: 'America/New_York',
        pre_market_check: {
          status: 'not_persisted',
          last_run_at: null,
          note: expect.any(String),
        },
      },
      alerts: {
        last_24h: 3,
        blown_accounts_24h: 1,
        near_blow_24h: 2,
        source: 'derived',
        note: expect.any(String),
      },
      tomorrow: { active_strategies: 12, accounts_in_eval: 5 },
    });
  });

  test('top-level and nested key order match the baseline JSON byte layout', async () => {
    responses = [[tradeRow], [currentRow]];
    const response = await router.request('/api/home/today');
    const body = await response.json();

    expect(Object.keys(body)).toEqual([
      'generated_at', 'yesterday', 'open', 'today', 'session', 'alerts', 'tomorrow',
    ]);
    expect(Object.keys(body.yesterday)).toEqual([
      'date', 'total_pnl', 'trade_count', 'wins', 'losses', 'per_account',
    ]);
    expect(Object.keys(body.yesterday.per_account[0])).toEqual(['account_name', 'pnl', 'trades']);
    expect(Object.keys(body.today)).toEqual([
      'date', 'pnl', 'realized_pnl', 'unrealized_pnl', 'trade_count', 'active_strategies',
    ]);
    expect(Object.keys(body.session)).toEqual([
      'start', 'end', 'seconds_to_close', 'is_open', 'timezone', 'pre_market_check',
    ]);
    expect(Object.keys(body.alerts)).toEqual([
      'last_24h', 'blown_accounts_24h', 'near_blow_24h', 'source', 'note',
    ]);
  });

  test('yesterday.date keeps the JS Date.toString serialization the dashboard parses (#1137)', async () => {
    responses = [[tradeRow], [currentRow]];
    const response = await router.request('/api/home/today');
    const body = await response.json();

    expect(body.yesterday.date).toBe(String(tradeRow.yesterday_et));
    expect(body.yesterday.date).toMatch(/^\w{3} \w{3} \d{2} \d{4} \d{2}:\d{2}:\d{2} GMT/);
  });
});

describe('GET /api/home/today — degraded inputs', () => {
  test('empty rows fall back to zeroed panels without throwing', async () => {
    responses = [[], []];
    const response = await router.request('/api/home/today');
    expect(response.status).toBe(200);

    const body = await response.json();
    expect(body.yesterday).toEqual({
      date: '', total_pnl: 0, trade_count: 0, wins: 0, losses: 0, per_account: [],
    });
    expect(body.open).toEqual({ count: 0, notional: 0, unrealized_pnl: 0 });
    expect(body.today).toEqual({
      date: '', pnl: 0, realized_pnl: 0, unrealized_pnl: 0, trade_count: 0, active_strategies: 0,
    });
    expect(body.session).toEqual({
      start: null, end: null, seconds_to_close: 0, is_open: false,
      timezone: 'America/New_York', pre_market_check: expect.any(Object),
    });
    expect(body.alerts.last_24h).toBe(0);
    expect(body.tomorrow).toEqual({ active_strategies: 0, accounts_in_eval: 0 });
  });

  test('missing per-account payload degrades to an empty array', async () => {
    responses = [[{ ...tradeRow, yesterday_per_account: null }], [currentRow]];
    const response = await router.request('/api/home/today');
    const body = await response.json();
    expect(body.yesterday.per_account).toEqual([]);
  });
});
