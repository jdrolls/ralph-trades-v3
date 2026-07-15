/**
 * Route-owned branch coverage for GET /api/live/strategies/:id/stats fresh-vs-discovery
 * backtest history (#1014). The handler consumes this selection helper directly; no database
 * connection or writes occur.
 */

import { describe, expect, test } from 'bun:test';
import { filterBacktestWindow } from '../../lib/backtest-window';
import {
  buildWinnerBacktestHistory,
  calculateBacktestAggregates,
  selectBacktestHistory,
  toNewYorkIso,
} from '../live-backtest-history';

const freshTrades = [
  { EntryTime: '2026-07-08T14:00:00Z', ExitTime: '2026-07-08T15:00:00Z', Direction: 'Long', Profit: 25 },
];
const discoveryTrades = [
  { EntryTime: '2025-01-08T14:00:00Z', ExitTime: '2025-01-08T15:00:00Z', Direction: 'Short', Profit: 10 },
];

describe('GET /api/live/strategies/:id/stats — backtest history source', () => {
  test('uses the fresh winner row, its metadata, and 30-day scaled trades when present', () => {
    const selected = selectBacktestHistory({
      fresh_winner_id: 'winner-1',
      fresh_trades: freshTrades,
      fresh_computed_at: '2026-07-09T02:00:00Z',
      fresh_backtest_end: '2026-07-08T23:59:00Z',
      discovery_trades: discoveryTrades,
      discovery_backtest_end: '2025-01-08T23:59:00Z',
    });

    expect(selected).toMatchObject({
      source: 'fresh',
      computed_at: '2026-07-09T02:00:00Z',
      backtest_end: '2026-07-08T23:59:00Z',
    });
    const window = filterBacktestWindow(selected.trades, 30, 2);
    expect(window.trades).toHaveLength(1);
    expect(window.trades[0]).toMatchObject({ direction: 'Long', pnl: 50 });
  });

  test('keeps an authoritative fresh zero-trade window empty', () => {
    const selected = selectBacktestHistory({
      fresh_winner_id: 'winner-1',
      fresh_trades: [],
      fresh_computed_at: '2026-07-09T02:00:00Z',
      fresh_backtest_end: '2026-07-08T23:59:00Z',
      discovery_trades: discoveryTrades,
      discovery_backtest_end: '2025-01-08T23:59:00Z',
    });

    expect(selected).toMatchObject({
      source: 'fresh',
      computed_at: '2026-07-09T02:00:00Z',
      backtest_end: '2026-07-08T23:59:00Z',
    });
    const window = filterBacktestWindow(selected.trades, 30, 2);
    expect(window.trades).toHaveLength(0);
  });

  test('falls back to the original discovery run when no fresh winner row exists', () => {
    const selected = selectBacktestHistory({
      fresh_winner_id: null,
      discovery_trades: discoveryTrades,
      discovery_backtest_end: '2025-01-08T23:59:00Z',
    });

    expect(selected).toMatchObject({
      source: 'discovery',
      computed_at: null,
      backtest_end: '2025-01-08T23:59:00Z',
    });
    const window = filterBacktestWindow(selected.trades, 30, 2);
    expect(window.trades).toHaveLength(1);
    expect(window.trades[0]).toMatchObject({ direction: 'Short', pnl: 20 });
  });
});

describe('GET /api/winners/:id/backtest-history — synchronized Explorer evidence', () => {
  const scoreAt = '2026-07-15T11:00:47.825Z';
  const raw = [
    { EntryTime: '2026-06-15T08:47:00', ExitTime: '2026-06-15T09:00:00', Direction: 'Long', EntryPrice: 100, ExitPrice: 101, ExitReason: 'TP', Profit: 25 },
    { EntryTime: '2026-06-15T10:00:00', ExitTime: '2026-06-15T10:05:00', Direction: 'Short', EntryPrice: 101, ExitPrice: 102, ExitReason: 'SL', Profit: -10 },
  ];

  test('returns current synchronized per-contract trades and exact aggregates', () => {
    const result = buildWinnerBacktestHistory({
      fresh_winner_id: 'winner-1', fresh_score_at: scoreAt,
      fresh_computed_at: scoreAt, fresh_data_start: '2026-06-15T00:00:00Z',
      fresh_backtest_end: '2026-07-15T00:00:00Z', fresh_window_days: 30,
      fresh_trades: raw,
    }, 'winner-1');

    expect(result.synchronization.status).toBe('current');
    expect(result.scale).toEqual({ contracts: 1, label: 'Per 1 contract' });
    expect(result.timezone).toBe('America/New_York');
    expect(result.aggregates).toEqual({
      net_pnl: 15, profit_factor: 2.5, wins: 1, losses: 1,
      max_drawdown: 10, total_trades: 2,
    });
    expect(result.trades.map((t) => t.pnl)).toEqual([-10, 25]);
    expect(result.trades.every((t) => t.trading_day === '2026-06-15')).toBe(true);
  });

  test('empty synchronized fresh rows stay empty and never expose discovery trades', () => {
    const result = buildWinnerBacktestHistory({
      fresh_winner_id: 'winner-1', fresh_score_at: scoreAt,
      fresh_computed_at: scoreAt, fresh_trades: [], discovery_trades: discoveryTrades,
    }, 'winner-1');
    expect(result.synchronization.status).toBe('empty');
    expect(result.trades).toEqual([]);
    expect(result.aggregates.total_trades).toBe(0);
  });

  test('missing payload never falls back to discovery', () => {
    const result = buildWinnerBacktestHistory({
      fresh_winner_id: null, fresh_score_at: scoreAt, discovery_trades: discoveryTrades,
    }, 'winner-1');
    expect(result.synchronization.status).toBe('missing');
    expect(result.trades).toEqual([]);
  });

  test('timestamp mismatch suppresses stale trades beneath a newer score', () => {
    const result = buildWinnerBacktestHistory({
      fresh_winner_id: 'winner-1', fresh_score_at: scoreAt,
      fresh_computed_at: '2026-07-14T11:00:47.825Z', fresh_trades: raw,
    }, 'winner-1');
    expect(result.synchronization.status).toBe('mismatched');
    expect(result.trades).toEqual([]);
    expect(result.aggregates.total_trades).toBe(0);
  });

  test('malformed trades fail closed instead of fabricating a deployment sample', () => {
    const result = buildWinnerBacktestHistory({
      fresh_winner_id: 'winner-1', fresh_score_at: scoreAt,
      fresh_computed_at: scoreAt,
      fresh_trades: Array.from({ length: 10 }, () => ({
        EntryTime: null, ExitTime: null, Direction: null,
        EntryPrice: null, ExitPrice: null, Profit: null,
      })),
    }, 'winner-1');
    expect(result.synchronization.status).toBe('mismatched');
    expect(result.synchronization.reason).toContain('malformed');
    expect(result.trades).toEqual([]);
    expect(result.aggregates.total_trades).toBe(0);
  });

  test('naive producer timestamps are UTC instants converted to NY across DST', () => {
    expect(toNewYorkIso('2026-07-14T14:06:00')).toBe('2026-07-14T10:06:00-04:00');
    expect(toNewYorkIso('2026-01-15T14:06:00')).toBe('2026-01-15T09:06:00-05:00');
    expect(toNewYorkIso('2026-07-15T01:00:00')).toBe('2026-07-14T21:00:00-04:00');
    expect(toNewYorkIso('2026-07-15T01:00:00Z')).toBe('2026-07-14T21:00:00-04:00');
  });

  test('naive refresh/window metadata is normalized as UTC, independent of API host timezone', () => {
    const result = buildWinnerBacktestHistory({
      fresh_winner_id: 'winner-1',
      fresh_score_at: '2026-07-15 11:00:47.825833',
      fresh_computed_at: '2026-07-15 11:00:47.825833',
      fresh_data_start: '2026-06-15T00:00:00',
      fresh_backtest_end: '2026-07-15T00:00:00',
      fresh_trades: [],
    }, 'winner-1');
    expect(result.synchronization.score_computed_at).toBe('2026-07-15T11:00:47.825Z');
    expect(result.synchronization.payload_computed_at).toBe('2026-07-15T11:00:47.825Z');
    expect(result.window).toMatchObject({
      start: '2026-06-15T00:00:00.000Z',
      end: '2026-07-15T00:00:00.000Z',
      data_through: '2026-07-15T00:00:00.000Z',
    });
  });

  test('drawdown is calculated chronologically even when display rows are newest-first', () => {
    const result = buildWinnerBacktestHistory({
      fresh_winner_id: 'winner-1', fresh_score_at: scoreAt, fresh_computed_at: scoreAt,
      fresh_trades: [
        { EntryTime: '2026-07-03T09:59:00', ExitTime: '2026-07-03T10:00:00', Direction: 'Long', EntryPrice: 1, ExitPrice: 2, Profit: 20 },
        { EntryTime: '2026-07-01T09:59:00', ExitTime: '2026-07-01T10:00:00', Direction: 'Long', EntryPrice: 1, ExitPrice: 2, Profit: 100 },
        { EntryTime: '2026-07-02T09:59:00', ExitTime: '2026-07-02T10:00:00', Direction: 'Short', EntryPrice: 2, ExitPrice: 1, Profit: -60 },
      ],
    }, 'winner-1');
    expect(result.trades.map((t) => t.pnl)).toEqual([20, -60, 100]);
    expect(result.aggregates.max_drawdown).toBe(60);
    expect(calculateBacktestAggregates(result.trades).net_pnl).toBe(60);
  });
});
