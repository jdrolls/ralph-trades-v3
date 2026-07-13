/**
 * Route-owned branch coverage for GET /api/live/strategies/:id/stats fresh-vs-discovery
 * backtest history (#1014). The handler consumes this selection helper directly; no database
 * connection or writes occur.
 */

import { describe, expect, test } from 'bun:test';
import { filterBacktestWindow } from '../../lib/backtest-window';
import { selectBacktestHistory } from '../live-backtest-history';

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

  test('falls back to discovery when the fresh row exists but its trades window is empty', () => {
    // A live winner whose trailing 30-day window had 0 trades gets a fresh row
    // with trades=[] (build_fresh_trades_payload). Must NOT render an empty table
    // and hide the discovery trades that still exist in the same query row.
    const selected = selectBacktestHistory({
      fresh_winner_id: 'winner-1',
      fresh_trades: [],
      fresh_computed_at: '2026-07-09T02:00:00Z',
      fresh_backtest_end: '2026-07-08T23:59:00Z',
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
