export type BacktestHistoryRow = {
  fresh_winner_id?: string | null;
  fresh_trades?: unknown;
  fresh_computed_at?: string | null;
  fresh_backtest_end?: string | null;
  discovery_trades?: unknown;
  discovery_backtest_end?: string | null;
};

/** Select the fresh winner revalidation when it exists, otherwise the discovery backtest. */
export function selectBacktestHistory(row: BacktestHistoryRow | undefined) {
  const isFresh = row?.fresh_winner_id != null;
  return {
    source: isFresh ? 'fresh' as const : 'discovery' as const,
    computed_at: isFresh ? row?.fresh_computed_at ?? null : null,
    backtest_end: isFresh ? row?.fresh_backtest_end ?? null : row?.discovery_backtest_end ?? null,
    trades: isFresh ? row?.fresh_trades : row?.discovery_trades,
  };
}
