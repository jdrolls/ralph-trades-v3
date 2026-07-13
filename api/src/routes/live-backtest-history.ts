export type BacktestHistoryRow = {
  fresh_winner_id?: string | null;
  fresh_trades?: unknown;
  fresh_computed_at?: string | null;
  fresh_backtest_end?: string | null;
  discovery_trades?: unknown;
  discovery_backtest_end?: string | null;
};

/**
 * Select the fresh winner revalidation when it has usable trades, otherwise the
 * discovery backtest.
 *
 * A fresh row can exist with a legitimately EMPTY trades array — `[]` is the
 * documented producer output for a live winner whose trailing 30-day window had
 * zero trades (refresh_winner_scores.build_fresh_trades_payload). Treating that
 * as "fresh" would render an empty "not stored" table while the discovery run's
 * real trades sit in the same query row — a regression and a misleading message
 * on a money-adjacent view. So fall back to discovery when the fresh row is
 * absent OR its window is empty; both mean "no usable fresh trades to show".
 */
export function selectBacktestHistory(row: BacktestHistoryRow | undefined) {
  const freshTrades = row?.fresh_trades;
  const useFresh =
    row?.fresh_winner_id != null && Array.isArray(freshTrades) && freshTrades.length > 0;
  return {
    source: useFresh ? 'fresh' as const : 'discovery' as const,
    computed_at: useFresh ? row?.fresh_computed_at ?? null : null,
    backtest_end: useFresh ? row?.fresh_backtest_end ?? null : row?.discovery_backtest_end ?? null,
    trades: useFresh ? freshTrades : row?.discovery_trades,
  };
}
