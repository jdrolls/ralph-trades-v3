/**
 * #1703 route coverage: the slim /stats fast path (windowed trades, counts-only
 * backtest meta) and the new /history endpoint (full paginated trades +
 * fresh-preferred conditional backtest payload). The handlers consume the
 * exported helpers directly; the database is mocked — no connection or writes.
 */

import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import { createHash } from 'node:crypto';
import { gzipSync } from 'node:zlib';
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

// Import AFTER the db mock (bun matches the route's `from '../db'` specifier) —
// same ordering contract as winners.test.ts. Handlers are called directly with a
// stub context: sibling test files mock the 'hono' module with a double that
// cannot route :id param paths, so tests must not depend on router.request().
let mapLiveTradeRow: (typeof import('../live-strategy-history'))['mapLiveTradeRow'];
let strategyHistoryHandler: (typeof import('../live-strategy-history'))['strategyHistoryHandler'];
let liveStrategyStatsHandler: (typeof import('../live'))['liveStrategyStatsHandler'];
beforeAll(async () => {
  const mod = await import('../live-strategy-history');
  mapLiveTradeRow = mod.mapLiveTradeRow;
  strategyHistoryHandler = mod.strategyHistoryHandler;
  const liveMod = await import('../live');
  liveStrategyStatsHandler = liveMod.liveStrategyStatsHandler;
});

type RouteQuery = Record<string, string>;
// eslint-disable-next-line @typescript-eslint/no-explicit-any
const makeContext = (id: string, query: RouteQuery = {}): any => ({
  req: {
    param: (key: string) => (key === 'id' ? id : undefined),
    query: (key: string) => query[key],
  },
  json: (body: unknown, status = 200) => Response.json(body, { status }),
});
const requestHistory = (id: string, query: RouteQuery = {}) => strategyHistoryHandler(makeContext(id, query));
const requestStats = (id: string, query: RouteQuery = {}) => liveStrategyStatsHandler(makeContext(id, query));
beforeEach(() => {
  queries.length = 0;
  responses = [];
});

const allSql = () => queries.map((query) => query.text).join('\n');
const queryValuesFor = (fragment: string): unknown[] => {
  const query = queries.find((q) => q.text.includes(fragment));
  return query?.values ?? [];
};

const strategyRow = {
  id: 7,
  sim_account_id: 3,
  contract_size: 2,
  total_pnl: '1234.50',
  daily_pnl: '-25.00',
  is_enabled: true,
  created_at: '2026-07-01T14:00:00Z',
};

const statsAggRow = {
  total_trades: 250,
  wins: 150,
  losses: 100,
  total_pnl: '1234.50',
  avg_win: '25.00',
  avg_loss: '-10.00',
  gross_wins: '3750.00',
  gross_losses: '1000.00',
  best_trade: '100.00',
  worst_trade: '-50.00',
};

const tradeRows = [
  {
    id: 2,
    contract_symbol: 'NQ',
    quantity: 2,
    avg_entry_price: '23000.25',
    current_price: '23010.75',
    realized_pnl: '210.00',
    opened_at: '2026-07-08T14:00:00Z',
    closed_at: '2026-07-08T14:05:00Z',
  },
];

const dailyRow = { trade_date: '2026-07-08', trades: 3, pnl: '210.00', wins: 2, losses: 1 };

const accountHistoryRow = {
  id: 7,
  is_enabled: true,
  created_at: '2026-07-01T14:00:00Z',
  winner_name: 'orb_alpha',
  strategy_type_id: 'orb',
  instrument_id: 'NQ',
  trade_count: 250,
  realized_pnl: '1234.50',
  first_trade_at: '2026-07-01T14:30:00Z',
  last_trade_at: '2026-07-08T14:05:00Z',
};

const freshTrades = [
  {
    EntryTime: '2026-07-08T10:00:00',
    ExitTime: '2026-07-08T10:05:00',
    Direction: 'Long',
    EntryPrice: 100,
    ExitPrice: 101,
    ExitReason: 'TP',
    Profit: 25,
  },
];

const freshMetaRow = {
  fresh_winner_id: 'winner-1',
  fresh_trades_is_array: true,
  fresh_computed_at: '2026-07-09T02:00:00Z',
  fresh_backtest_end: '2026-07-08T23:59:00Z',
  has_artifact: false,
  artifact_trade_count: null,
  effective_total: 42,
  effective_backtest_end: '2026-07-08T23:59:00Z',
};

const absentFreshMetaRow = {
  fresh_winner_id: null,
  fresh_trades_is_array: false,
  fresh_computed_at: null,
  fresh_backtest_end: null,
  has_artifact: false,
  artifact_trade_count: null,
  effective_total: 7,
  effective_backtest_end: '2026-07-05T00:00:00Z',
};

const discoveryTrades = [
  {
    EntryTime: '2026-07-01T10:00:00',
    ExitTime: '2026-07-01T10:05:00',
    Direction: 'Short',
    EntryPrice: 100,
    ExitPrice: 99,
    ExitReason: 'TP',
    Profit: 10,
  },
];

// parseBoundedInt pagination clamps are covered by ../lib/query-params.test.ts (#1821).

describe('#1703 mapLiveTradeRow DECIMAL coercion (gotcha #24)', () => {
  test('coerces DECIMAL strings to numbers and preserves timestamps', () => {
    const mapped = mapLiveTradeRow(tradeRows[0]);
    expect(mapped).toEqual({
      id: 2,
      contract_symbol: 'NQ',
      quantity: 2,
      entry_price: 23000.25,
      exit_price: 23010.75,
      pnl: 210,
      opened_at: '2026-07-08T14:00:00Z',
      closed_at: '2026-07-08T14:05:00Z',
    });
  });
});

describe('GET /api/live/strategies/:id/history', () => {
  test('404s for an unknown strategy', async () => {
    responses = [[]];
    const response = await requestHistory('999');
    expect(response.status).toBe(404);
  });

  test('serves the paginated page with explicit source fields and totals', async () => {
    responses = [
      [strategyRow],
      [{ total: 450 }],
      tradeRows,
      [dailyRow],
      [accountHistoryRow],
      [{
        fresh_winner_id: 'winner-1',
        fresh_trades: freshTrades,
        fresh_computed_at: '2026-07-09T02:00:00Z',
        fresh_backtest_end: '2026-07-08T23:59:00Z',
      }],
    ];

    const response = await requestHistory('7', { limit: '50', offset: '200' });
    expect(response.status).toBe(200);
    const body = await response.json();

    // Explicit history source/version markers (issue #1703)
    expect(body.trade_source).toBe('live_positions');
    expect(body.trades_floor).toBe('2026-03-25');
    expect(Number.isFinite(Date.parse(body.generated_at))).toBe(true);
    expect(body.backtest_source).toBe('fresh');

    // Pagination contract
    expect(body.pagination).toEqual({ total: 450, limit: 50, offset: 200, has_more: true });
    expect(body.trades).toHaveLength(1);
    expect(body.trades[0].pnl).toBe(210);
    expect(body.backtest_meta).toMatchObject({
      available: true,
      source: 'fresh',
      shown_trades: 1,
      total_backtest_trades: 1,
      scaled_to_contracts: 2,
    });
    // fresh pnl scaled by contract_size 2
    expect(body.backtest_trades[0]).toMatchObject({ pnl: 50, direction: 'Long' });

    expect(body.daily_breakdown[0]).toMatchObject({ trade_date: '2026-07-08', trades: 3, pnl: 210 });
    expect(body.account_history[0]).toMatchObject({ live_strategy_id: 7, is_current: true, trade_count: 250 });
  });

  test('pushes LIMIT/OFFSET into the trades query and computes has_more=false on the last page', async () => {
    responses = [
      [strategyRow],
      [{ total: 1 }],
      tradeRows,
      [dailyRow],
      [accountHistoryRow],
      [{
        fresh_winner_id: 'winner-1',
        fresh_trades: [],
        fresh_computed_at: '2026-07-09T02:00:00Z',
        fresh_backtest_end: '2026-07-08T23:59:00Z',
      }],
    ];

    const response = await requestHistory('7', { limit: '250', offset: '0' });
    const body = await response.json();

    const values = queryValuesFor('ORDER BY opened_at DESC');
    expect(values).toContain(250); // limit
    expect(values).toContain(0); // offset
    expect(body.pagination).toMatchObject({ total: 1, limit: 250, offset: 0, has_more: false });
    // Present-but-empty fresh is authoritative — never falls back to discovery.
    expect(body.backtest_source).toBe('fresh');
    expect(body.backtest_trades).toEqual([]);
    expect(allSql()).not.toContain("raw_results->'trades' AS discovery_trades");
  });

  test('fetches the discovery blob ONLY when no usable fresh row exists', async () => {
    responses = [
      [strategyRow],
      [{ total: 1 }],
      tradeRows,
      [dailyRow],
      [accountHistoryRow],
      // Backtest query 1: fresh not usable; artifact absent; legacy blob required.
      [{ fresh_winner_id: null, fresh_trades: null, has_artifact: false, discovery_backtest_end: '2026-07-05T00:00:00Z' }],
      // Backtest query 2 (only because fresh is absent): artifact-aware payload row.
      [{
        artifact_payload: null,
        checksum_sha256: null,
        codec: null,
        schema_version: null,
        discovery_trades: discoveryTrades,
      }],
    ];

    const response = await requestHistory('7');
    const body = await response.json();

    expect(body.backtest_source).toBe('discovery');
    expect(body.backtest_trades[0]).toMatchObject({ pnl: 20, direction: 'Short' }); // 10 × contract_size 2
    expect(body.backtest_meta.source).toBe('discovery');
    expect(allSql()).toContain("r.raw_results->'trades' END AS discovery_trades");
  });

  test('prefers the gzip artifact over the legacy blob when fresh is absent (#1825)', async () => {
    // Real gzip artifact — proves the checksum-verified decode path end-to-end.
    const artifactTrades = [{
      EntryTime: '2026-07-01T10:00:00',
      ExitTime: '2026-07-01T10:05:00',
      Direction: 'Short',
      EntryPrice: 100,
      ExitPrice: 99,
      ExitReason: 'TP',
      Profit: 10,
    }];
    const payload = gzipSync(Buffer.from(JSON.stringify(artifactTrades)));
    const checksum = createHash('sha256').update(payload).digest('hex');
    responses = [
      [strategyRow],
      [{ total: 1 }],
      tradeRows,
      [dailyRow],
      [accountHistoryRow],
      [{ fresh_winner_id: null, fresh_trades: null, has_artifact: true, discovery_backtest_end: null }],
      [{
        artifact_payload: payload,
        checksum_sha256: checksum,
        codec: 'gzip-json',
        schema_version: 'run-trades/v1',
        discovery_trades: null, // artifact present → legacy blob not needed
      }],
    ];

    const response = await requestHistory('7');
    expect(response.status).toBe(200);
    const body = await response.json();
    expect(body.backtest_source).toBe('discovery');
    expect(body.backtest_trades[0]).toMatchObject({ pnl: 20, direction: 'Short' }); // 10 × contract_size 2
    // Query 2 selected the artifact column (aliased from the DB's `payload`).
    expect(allSql()).toContain('THEN rta.payload END AS artifact_payload');
  });

  test('clamps limit to 1000 and floors negative offsets at 0', async () => {
    responses = [
      [strategyRow],
      [{ total: 1 }],
      tradeRows,
      [dailyRow],
      [accountHistoryRow],
      [{ fresh_winner_id: null, fresh_trades: null }],
      [{ discovery_trades: [], discovery_backtest_end: null }],
    ];

    const response = await requestHistory('7', { limit: '99999', offset: '-50' });
    const body = await response.json();

    const values = queryValuesFor('ORDER BY opened_at DESC');
    expect(values).toContain(1000);
    expect(values).toContain(0);
    expect(body.pagination.limit).toBe(1000);
    expect(body.pagination.offset).toBe(0);
  });
});

describe('GET /api/live/strategies/:id/stats — #1703 fast path', () => {
  test('defaults trades_limit to 100 and windows the trades query', async () => {
    responses = [
      [strategyRow],
      [statsAggRow],
      [dailyRow],
      tradeRows,
      [freshMetaRow],
      [accountHistoryRow],
    ];

    const response = await requestStats('7');
    expect(response.status).toBe(200);
    const values = queryValuesFor('ORDER BY opened_at DESC');
    expect(values).toContain(100);
  });

  test('honors trades_limit and hard-caps it at 500', async () => {
    responses = [
      [strategyRow],
      [statsAggRow],
      [dailyRow],
      tradeRows,
      [freshMetaRow],
      [accountHistoryRow],
    ];

    await requestStats('7', { trades_limit: '25' });
    expect(queryValuesFor('ORDER BY opened_at DESC')).toContain(25);

    queries.length = 0;
    responses = [
      [strategyRow],
      [statsAggRow],
      [dailyRow],
      tradeRows,
      [freshMetaRow],
      [accountHistoryRow],
    ];

    await requestStats('7', { trades_limit: '99999' });
    expect(queryValuesFor('ORDER BY opened_at DESC')).toContain(500);
  });

  test('never selects either trades blob — meta is counts-only (fresh present)', async () => {
    responses = [
      [strategyRow],
      [statsAggRow],
      [dailyRow],
      tradeRows,
      [freshMetaRow],
      [accountHistoryRow],
    ];

    const response = await requestStats('7');
    const body = await response.json();

    // No blob is ever SELECTED as a payload column; counts come from the lazy
    // CASE (only the winning branch's blob is touched) — #1703 + #1825.
    expect(allSql()).not.toContain("raw_results->'trades' AS discovery_trades");
    expect(allSql()).not.toContain('wft.trades AS fresh_trades');
    expect(allSql()).toContain("jsonb_typeof(wft.trades) = 'array'");
    expect(allSql()).toContain('effective_total');

    // backtest_trades omitted from the fast poll; meta carries counts only.
    expect(body.backtest_trades).toBeUndefined();
    expect(body.backtest_meta).toMatchObject({
      available: true,
      source: 'fresh',
      total_backtest_trades: 42,
      shown_trades: null,
      latest_trade_at: null,
      scaled_to_contracts: 2,
    });

    // Required shape preserved (gotcha #24 coercion + provenance rollup).
    expect(body.trades[0]).toMatchObject({ pnl: 210, entry_price: 23000.25 });
    expect(body.account_history[0]).toMatchObject({ live_strategy_id: 7, is_current: true });
    expect(body.daily_breakdown[0]).toMatchObject({ pnl: 210, trades: 3 });
  });

  test('fetches only the discovery COUNT when fresh is absent — still no blob transport', async () => {
    responses = [
      [strategyRow],
      [statsAggRow],
      [dailyRow],
      tradeRows,
      [absentFreshMetaRow],
      [accountHistoryRow],
    ];

    const response = await requestStats('7');
    const body = await response.json();

    expect(body.backtest_meta).toMatchObject({
      available: true,
      source: 'discovery',
      total_backtest_trades: 7,
      backtest_end: '2026-07-05T00:00:00Z',
    });
    // No full-blob select anywhere on the fast path.
    expect(allSql()).not.toContain("raw_results->'trades' AS discovery_trades");
    expect(allSql()).not.toContain('wft.trades AS fresh_trades');
    expect(allSql()).toContain("jsonb_array_length(r.raw_results->'trades')");
  });

  test('keeps the 2026-03-25 floor on every live_positions query (gotcha #24)', async () => {
    responses = [
      [strategyRow],
      [statsAggRow],
      [dailyRow],
      tradeRows,
      [freshMetaRow],
      [accountHistoryRow],
    ];

    await requestStats('7');
    const floored = queries.filter((q) => q.text.includes('live_positions'));
    expect(floored.length).toBeGreaterThan(0);
    for (const q of floored) {
      expect(q.text).toContain("'2026-03-25'");
    }
  });
});
