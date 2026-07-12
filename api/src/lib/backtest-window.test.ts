/**
 * Tests for backtest-window.ts (#656).
 *
 * Run with `bun test` from the api/ directory. Pure-function tests; no database.
 * Covers the window anchor, contract scaling, Long/Short normalization, the
 * ExitTime→CloseTime→EntryTime fallback, and the all-unparseable-dates branch.
 */

import { describe, expect, test } from 'bun:test';
import { filterBacktestWindow, type RawBacktestTrade } from './backtest-window';

const day = (n: number) => `2026-06-${String(n).padStart(2, '0')}T15:00:00Z`;

describe('filterBacktestWindow', () => {
  test('empty / non-array input yields an empty result', () => {
    for (const bad of [[], null, undefined, {}, 'nope', 42]) {
      const r = filterBacktestWindow(bad as unknown, 14, 1);
      expect(r.trades).toEqual([]);
      expect(r.latest_trade_at).toBeNull();
      expect(r.total_backtest_trades).toBe(0);
    }
  });

  test('keeps only trades within windowDays of the latest exit, sorted descending', () => {
    const raw: RawBacktestTrade[] = [
      { ExitTime: day(1), Direction: 'Long', EntryPrice: 100, ExitPrice: 101, Profit: 10 }, // 19 days before latest → dropped
      { ExitTime: day(15), Direction: 'Long', EntryPrice: 100, ExitPrice: 102, Profit: 20 }, // within 14d of day(20)
      { ExitTime: day(20), Direction: 'Short', EntryPrice: 100, ExitPrice: 98, Profit: 30 }, // latest
    ];
    const r = filterBacktestWindow(raw, 14, 1);
    expect(r.total_backtest_trades).toBe(3);
    expect(r.trades.map((t) => t.pnl)).toEqual([30, 20]); // day(20) first, day(1) dropped
    expect(r.latest_trade_at).toBe(new Date(Date.parse(day(20))).toISOString());
  });

  test('scales per-1-contract Profit by the contract multiplier', () => {
    const raw: RawBacktestTrade[] = [
      { ExitTime: day(20), Direction: 'Long', EntryPrice: 100, ExitPrice: 105, Profit: 50 },
    ];
    expect(filterBacktestWindow(raw, 14, 3).trades[0].pnl).toBe(150);
    expect(filterBacktestWindow(raw, 14, 1).trades[0].pnl).toBe(50);
  });

  test('a non-positive / NaN multiplier defaults to 1 (never zero/NaN the pnl)', () => {
    const raw: RawBacktestTrade[] = [
      { ExitTime: day(20), Direction: 'Long', EntryPrice: 1, ExitPrice: 2, Profit: 50 },
    ];
    expect(filterBacktestWindow(raw, 14, 0).trades[0].pnl).toBe(50);
    expect(filterBacktestWindow(raw, 14, NaN).trades[0].pnl).toBe(50);
    expect(filterBacktestWindow(raw, 14, -2).trades[0].pnl).toBe(50);
  });

  test('Direction normalization: only exact "Short" maps to Short, everything else Long', () => {
    const raw: RawBacktestTrade[] = [
      { ExitTime: day(20), Direction: 'Short', Profit: 1 },
      { ExitTime: day(20), Direction: 'Long', Profit: 1 },
      { ExitTime: day(20), Direction: 'short', Profit: 1 }, // casing variant → Long (documented caveat)
      { ExitTime: day(20), Profit: 1 }, // missing → Long
    ];
    const dirs = filterBacktestWindow(raw, 14, 1).trades.map((t) => t.direction);
    expect(dirs).toEqual(['Short', 'Long', 'Long', 'Long']);
  });

  test('ExitTime → CloseTime → EntryTime fallback for the window anchor', () => {
    const raw: RawBacktestTrade[] = [
      { CloseTime: day(20), Direction: 'Long', Profit: 5 }, // no ExitTime → uses CloseTime
      { EntryTime: day(19), Direction: 'Long', Profit: 5 }, // no Exit/Close → uses EntryTime
    ];
    const r = filterBacktestWindow(raw, 14, 1);
    expect(r.latest_trade_at).toBe(new Date(Date.parse(day(20))).toISOString());
    expect(r.trades.length).toBe(2);
    expect(r.trades[0].exit_time).toBe(day(20)); // CloseTime surfaced as exit_time
  });

  test('all-unparseable dates → no anchor, keep all rows, latest_trade_at null', () => {
    const raw: RawBacktestTrade[] = [
      { Direction: 'Long', Profit: 5 },
      { ExitTime: 'not-a-date', Direction: 'Short', Profit: 7 },
    ];
    const r = filterBacktestWindow(raw, 14, 2);
    expect(r.trades.length).toBe(2);
    expect(r.latest_trade_at).toBeNull();
    expect(r.trades.map((t) => t.pnl).sort()).toEqual([10, 14]);
  });

  test('missing prices normalize to 0 without dropping the row', () => {
    const raw: RawBacktestTrade[] = [
      { ExitTime: day(20), Direction: 'Long', Profit: 12 },
    ];
    const t = filterBacktestWindow(raw, 14, 1).trades[0];
    expect(t.entry_price).toBe(0);
    expect(t.exit_price).toBe(0);
    expect(t.pnl).toBe(12);
  });

  test('consumes the fresh-trades producer wire shape with windowing and contract scaling', () => {
    const raw: RawBacktestTrade[] = [
      {
        EntryTime: '2026-01-01T14:30:00Z', ExitTime: '2026-01-02T15:00:00Z',
        CloseTime: '2026-01-02T15:00:00Z', Direction: 'Long', EntryPrice: 100,
        ExitPrice: 101, ExitReason: 'TP', Profit: 10,
      },
      {
        EntryTime: '2026-02-10T14:30:00Z', ExitTime: '2026-02-11T15:00:00Z',
        CloseTime: '2026-02-11T15:00:00Z', Direction: 'Short', EntryPrice: 200,
        ExitPrice: 198, ExitReason: 'SL', Profit: 25,
      },
      {
        EntryTime: '2026-03-10T14:30:00Z', ExitTime: '2026-03-12T15:00:00Z',
        CloseTime: '2026-03-12T15:00:00Z', Direction: 'Long', EntryPrice: 300,
        ExitPrice: 303, ExitReason: 'TP', Profit: 30,
      },
    ];

    const result = filterBacktestWindow(raw, 30, 2);

    expect(result.trades).toHaveLength(2);
    expect(result.trades.map((trade) => trade.direction)).toEqual(['Long', 'Short']);
    expect(result.trades.map((trade) => trade.pnl)).toEqual([60, 50]);
    for (const trade of result.trades) {
      expect(trade).toEqual(expect.objectContaining({
        id: expect.any(Number),
        direction: expect.any(String),
        entry_price: expect.any(Number),
        exit_price: expect.any(Number),
        pnl: expect.any(Number),
        exit_reason: expect.any(String),
        entry_time: expect.any(String),
        exit_time: expect.any(String),
      }));
    }
  });
});
