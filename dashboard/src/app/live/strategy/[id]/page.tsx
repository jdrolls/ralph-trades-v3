'use client';

import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useParams } from 'next/navigation';
import Link from 'next/link';
import {
  api,
  StrategyDetailResponse,
  StrategyHistoryResponse,
  StrategyTrade,
  BacktestTrade,
  AccountHistoryEntry,
} from '@/lib/api';
import { POLL_POSITIONS_MS } from '@/lib/poll-policy';
import { queryKeys } from '@/lib/query-keys';
import {
  TradeHistoryTable as SharedTradeHistoryTable,
  TradeHistoryRow,
} from '@/components/TradeHistoryTable';

const HISTORY_PAGE_SIZE = 200;
/** #1703: history refresh cadence — slow; the 5s poll is the /stats fast path only. */
const HISTORY_POLL_MS = 60_000;

function StatCard({ label, value, subValue, color }: { label: string; value: string | number; subValue?: string; color?: string }) {
  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <div className="text-ralph-muted text-xs uppercase tracking-wide">{label}</div>
      <div className={`text-2xl font-bold mt-1 ${color || 'text-ralph-text'}`}>{value}</div>
      {subValue && <div className="text-ralph-muted text-sm mt-1">{subValue}</div>}
    </div>
  );
}

function PnlValue({ value }: { value: unknown }) {
  const n = typeof value === 'number' ? value : parseFloat(String(value ?? 0));
  const color = n > 0 ? 'text-ralph-success' : n < 0 ? 'text-red-400' : 'text-ralph-muted';
  const prefix = n > 0 ? '+' : '';
  return <span className={color}>{prefix}${n.toFixed(2)}</span>;
}

function formatPnl(value: number | string): string {
  const n = parseFloat(String(value));
  const prefix = n >= 0 ? '+' : '';
  return `${prefix}$${n.toFixed(2)}`;
}

function pnlColor(value: number): string {
  return value > 0 ? 'text-ralph-success' : value < 0 ? 'text-red-400' : 'text-ralph-muted';
}

function formatShortDate(dateStr: string | null): string {
  if (!dateStr) return '—';
  const d = new Date(dateStr);
  if (Number.isNaN(d.getTime())) return '—';
  return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
}

function deriveLiveAction(trade: StrategyTrade): 'Buy' | 'Sell' {
  // If entry > exit and pnl > 0, it was a short (Sell entry)
  // If entry < exit and pnl > 0, it was a long (Buy entry)
  if (trade.pnl > 0) {
    return trade.entry_price > trade.exit_price ? 'Sell' : 'Buy';
  } else {
    return trade.entry_price > trade.exit_price ? 'Buy' : 'Sell';
  }
}
function liveToSharedTrade(t: StrategyTrade): TradeHistoryRow {
  return {
    id: t.id,
    timestamp: t.opened_at,
    direction: deriveLiveAction(t) === 'Buy' ? 'Long' : 'Short',
    entry: Number(t.entry_price),
    exit: Number(t.exit_price),
    quantity: t.quantity,
    pnl: Number(t.pnl),
  };
}

function backtestToSharedTrade(t: BacktestTrade, contracts: number): TradeHistoryRow {
  return {
    id: `bt-${t.id}`,
    timestamp: t.exit_time || t.entry_time || '',
    direction: t.direction === 'Short' ? 'Short' : 'Long',
    entry: Number(t.entry_price),
    exit: Number(t.exit_price),
    exitReason: t.exit_reason,
    quantity: contracts,
    pnl: Number(t.pnl),
  };
}

// #656: prior + current strategies that have run on this seat (sim_account_id).
function AccountHistory({ entries, accountName }: { entries: AccountHistoryEntry[]; accountName: string }) {
  // Only meaningful as "provenance" when more than one strategy has occupied the seat.
  if (entries.length <= 1) return null;
  const priorPnl = entries
    .filter((e) => !e.is_current)
    .reduce((sum, e) => sum + Number(e.total_pnl), 0);

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
      <div className="px-4 py-3 border-b border-ralph-border">
        <h2 className="text-lg font-semibold text-ralph-text">Strategy History on {accountName}</h2>
        <div className="text-xs text-ralph-muted mt-0.5">
          {entries.length} strategies have traded this seat. The P&L above belongs only to the current strategy;
          {' '}<span className={pnlColor(priorPnl)}>{formatPnl(priorPnl)}</span> of this account&apos;s realized P&L came from replaced strategies.
        </div>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="text-left text-ralph-muted border-b border-ralph-border/30">
              <th className="px-4 py-1.5 font-normal">Strategy</th>
              <th className="px-4 py-1.5 font-normal">Deployed</th>
              <th className="px-4 py-1.5 font-normal">Traded</th>
              <th className="px-4 py-1.5 font-normal text-right">Trades</th>
              <th className="px-4 py-1.5 font-normal text-right">P&L</th>
              <th className="px-4 py-1.5 font-normal text-center">Status</th>
            </tr>
          </thead>
          <tbody>
            {entries.map((e) => (
              <tr
                key={e.live_strategy_id}
                className={`border-b border-ralph-border/20 ${e.is_current ? 'bg-blue-500/5' : 'hover:bg-ralph-bg/30'}`}
              >
                <td className="px-4 py-2">
                  {e.is_current ? (
                    <span className="text-ralph-text font-medium">
                      {e.winner_name}
                      <span className="ml-2 text-xs text-blue-400">current</span>
                    </span>
                  ) : (
                    <Link
                      href={`/live/strategy/${e.live_strategy_id}`}
                      className="text-blue-400 hover:text-blue-300 hover:underline"
                    >
                      {e.winner_name}
                    </Link>
                  )}
                  <div className="text-xs text-ralph-muted">
                    {e.strategy_type_id} &middot; {e.instrument_id}
                  </div>
                </td>
                <td className="px-4 py-2 text-ralph-muted font-mono text-xs">{formatShortDate(e.deployed_at)}</td>
                <td className="px-4 py-2 text-ralph-muted font-mono text-xs">
                  {e.trade_count > 0
                    ? `${formatShortDate(e.first_trade_at)} – ${formatShortDate(e.last_trade_at)}`
                    : '—'}
                </td>
                <td className="px-4 py-2 text-right font-mono text-ralph-muted">{e.trade_count}</td>
                <td className="px-4 py-2 text-right font-mono">
                  <PnlValue value={Number(e.total_pnl)} />
                </td>
                <td className="px-4 py-2 text-center">
                  <span
                    className={`inline-block w-2 h-2 rounded-full ${e.is_enabled ? 'bg-ralph-success' : 'bg-gray-500'}`}
                    title={e.is_enabled ? 'Enabled' : 'Disabled'}
                  />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export default function StrategyDetailPage() {
  const params = useParams();
  const id = Number(params.id);
  const idValid = Number.isFinite(id);

  const detailQuery = useQuery({
    queryKey: queryKeys.liveStrategyDetail(id),
    queryFn: ({ signal }) => api.liveStrategyDetail(id, { signal }),
    refetchInterval: POLL_POSITIONS_MS,
    refetchIntervalInBackground: false,
    enabled: idValid,
  });
  const detail: StrategyDetailResponse | undefined = detailQuery.data;
  const error = detailQuery.error ? String(detailQuery.error) : null;

  // #1703: slow historical payload — react-query with signal cancellation (#1822
  // pattern); fetched on mount / page change + a slow refetch cadence, never on
  // the 5s poll. keepPreviousData keeps the current page visible while paging.
  // Pagination cursor bound to the strategy id: navigating to a different
  // strategy always starts at offset 0 on the FIRST render (no post-paint
  // effect pass with a stale offset in the queryKey).
  const [historyCursor, setHistoryCursor] = useState({ id, offset: 0 });
  const historyOffset = historyCursor.id === id ? historyCursor.offset : 0;
  const historyQuery = useQuery({
    queryKey: queryKeys.liveStrategyHistory(id, historyOffset),
    queryFn: ({ signal }) =>
      api.liveStrategyHistory(id, { limit: HISTORY_PAGE_SIZE, offset: historyOffset }, { signal }),
    enabled: idValid,
    refetchInterval: HISTORY_POLL_MS,
    refetchIntervalInBackground: false,
    // keepPreviousData only WITHIN one strategy id — navigating to a different
    // strategy must never render the previous strategy's trades under its header.
    placeholderData: (previousData, previousQuery) =>
      previousQuery && previousQuery.queryKey[1] === id ? previousData : undefined,
  });
  const history: StrategyHistoryResponse | null = historyQuery.data ?? null;
  const historyError = historyQuery.error ? String(historyQuery.error) : null;
  const historyLoading = historyQuery.isFetching;

  if (!idValid) return <div className="text-red-400">Failed to load strategy: invalid id</div>;
  if (detailQuery.isPending && !detail) return <div className="text-ralph-muted">Loading strategy details...</div>;
  if (error && !detail) return <div className="text-red-400">Failed to load strategy: {error}</div>;
  if (!detail) return <div className="text-red-400">Failed to load strategy: {error}</div>;

  const { strategy } = detail;
  const backtest_meta = history?.backtest_meta ?? detail.backtest_meta;
  // Ensure all stats are numbers (PostgreSQL DECIMAL comes as strings)
  const toNum = (v: unknown) => parseFloat(String(v)) || 0;
  const stats = {
    ...detail.stats,
    total_trades: toNum(detail.stats.total_trades),
    wins: toNum(detail.stats.wins),
    losses: toNum(detail.stats.losses),
    win_rate: toNum(detail.stats.win_rate),
    total_pnl: toNum(detail.stats.total_pnl),
    daily_pnl: toNum(detail.stats.daily_pnl),
    avg_win: toNum(detail.stats.avg_win),
    avg_loss: toNum(detail.stats.avg_loss),
    profit_factor: toNum(detail.stats.profit_factor),
    best_trade: toNum(detail.stats.best_trade),
    worst_trade: toNum(detail.stats.worst_trade),
    expectancy: toNum(detail.stats.expectancy),
  };

  // #1703: live trades table is backed by the paginated /history response; while
  // history is loading (or failed) fall back to the windowed recent trades from
  // the fast /stats poll so current rendering never breaks.
  const historyTrades = history?.trades;
  const trades = historyTrades ?? detail.trades;
  const liveTrades = trades.map(liveToSharedTrade);
  const liveTableHeaderNote = historyError && !history
    ? 'Full trade history unavailable — showing recent trades'
    : `Deployed ${formatShortDate(strategy.created_at)} · showing only this strategy's trades on ${strategy.account_name}`;

  // Compute streaks (trades are most recent first → reverse for sequential analysis)
  const orderedTrades = [...trades].reverse();
  let maxWinStreak = 0, maxLossStreak = 0, currentStreak = 0, currentStreakType: 'win' | 'loss' | null = null;
  for (const o of orderedTrades) {
    const isWin = Number(o.pnl) > 0;
    if (currentStreakType === null) {
      currentStreakType = isWin ? 'win' : 'loss';
      currentStreak = 1;
    } else if ((isWin && currentStreakType === 'win') || (!isWin && currentStreakType === 'loss')) {
      currentStreak++;
    } else {
      if (currentStreakType === 'win') maxWinStreak = Math.max(maxWinStreak, currentStreak);
      else maxLossStreak = Math.max(maxLossStreak, currentStreak);
      currentStreakType = isWin ? 'win' : 'loss';
      currentStreak = 1;
    }
  }
  if (currentStreakType === 'win') maxWinStreak = Math.max(maxWinStreak, currentStreak);
  if (currentStreakType === 'loss') maxLossStreak = Math.max(maxLossStreak, currentStreak);

  // scaled_to_contracts is null when the seat's contract size is unavailable — the API then
  // scaled backtest pnl by 1, so the Qty column / label reflect 1 contract (not a fabricated size).
  const scaledTo = backtest_meta?.scaled_to_contracts ?? null;
  const displayContracts = scaledTo ?? 1;
  const backtestTrades = (history?.backtest_trades ?? (detail.backtest_trades || [])).map((t) => backtestToSharedTrade(t, displayContracts));

  // Label anchored to the latest backtest exit actually shown (latest_trade_at), NOT the
  // configured backtest_end — those differ when a strategy stopped trading before the window ended.
  const scaleNote = scaledTo != null
    ? `scaled to ${scaledTo} contract${scaledTo !== 1 ? 's' : ''}`
    : 'per 1 contract — live contract size unavailable';
  const latestTradeMs = backtest_meta?.latest_trade_at ? Date.parse(backtest_meta.latest_trade_at) : NaN;
  const latestTradeAt = Number.isFinite(latestTradeMs) ? backtest_meta?.latest_trade_at : null;
  const throughDate = latestTradeAt ? ` through ${formatShortDate(latestTradeAt)}` : '';
  const isStaleBacktest = Number.isFinite(latestTradeMs)
    && Date.now() - latestTradeMs > 4 * 24 * 60 * 60 * 1000;
  const backtestSourceNote = history?.backtest_source
    ? ` · source: ${history.backtest_source}`
    : '';
  const backtestNote = backtest_meta?.available
    ? backtest_meta.source === 'fresh'
      ? `Last ${backtest_meta.window_days} days of fresh backtest${throughDate} · refreshed nightly · ${scaleNote}${backtestSourceNote}`
      : `Last ${backtest_meta.window_days} days of backtest from original discovery run${throughDate} · ${scaleNote}${backtestSourceNote}`
    : undefined;
  const backtestNoteColor = backtest_meta?.available && (scaledTo == null || isStaleBacktest)
    ? 'text-yellow-400'
    : undefined;

  return (
    <div className="space-y-6">
      {/* Header */}
      <div>
        <Link href="/live" className="text-ralph-muted hover:text-ralph-text text-sm mb-2 inline-block">
          &larr; Back to Live
        </Link>
        <div className="flex items-center justify-between">
          <div>
            <h1 className="text-2xl font-bold text-ralph-text">{strategy.winner_name}</h1>
            <div className="text-ralph-muted text-sm mt-1">
              {strategy.strategy_type_id} &middot; {strategy.instrument_id} &middot; {strategy.account_name}
              {' '}&middot;{' '}
              <span className="text-ralph-text">
                {strategy.contract_size} contract{strategy.contract_size !== 1 ? 's' : ''}
              </span>
              {' '}&middot;{' '}
              <Link
                href={`/explorer/${strategy.winner_id}`}
                className="text-blue-400 hover:text-blue-300 hover:underline"
              >
                View Backtest &rarr;
              </Link>
            </div>
          </div>
          <div className="flex items-center gap-3">
            {historyError && (
              <span className="text-xs text-yellow-400" title={historyError}>
                history load failed
              </span>
            )}
            {/* #1703: manual refresh for the slow historical payload */}
            <button
              className="px-3 py-1.5 text-sm rounded border border-ralph-border hover:bg-ralph-bg disabled:opacity-40"
              disabled={historyLoading}
              onClick={() => {
                void historyQuery.refetch();
              }}
            >
              {historyLoading ? 'Refreshing…' : 'Refresh History'}
            </button>
            <span className={`inline-block w-2.5 h-2.5 rounded-full ${strategy.is_enabled ? 'bg-ralph-success' : 'bg-gray-500'}`} />
            <span className="text-sm text-ralph-muted">{strategy.is_enabled ? 'Enabled' : 'Disabled'}</span>
          </div>
        </div>
      </div>

      {/* KPI Stat Cards - Row 1 */}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
        <StatCard
          label="Total P&L"
          value={formatPnl(stats.total_pnl)}
          subValue={`${stats.total_trades} trade${stats.total_trades !== 1 ? 's' : ''}`}
          color={pnlColor(stats.total_pnl)}
        />
        <StatCard
          label="Daily P&L"
          value={formatPnl(stats.daily_pnl)}
          color={pnlColor(stats.daily_pnl)}
        />
        <StatCard
          label="Win Rate"
          value={stats.total_trades > 0 ? `${(stats.win_rate * 100).toFixed(1)}%` : '--'}
          subValue={stats.total_trades > 0 ? `${stats.wins}W / ${stats.losses}L` : 'No trades'}
        />
        <StatCard
          label="W:L Ratio"
          value={stats.total_trades > 0 ? stats.wl_ratio : '--'}
        />
      </div>

      {/* KPI Stat Cards - Row 2 */}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
        <StatCard
          label="Avg Win"
          value={stats.wins > 0 ? formatPnl(stats.avg_win) : '--'}
          subValue={stats.wins > 0 ? `best: ${formatPnl(stats.best_trade)}` : undefined}
          color={stats.wins > 0 ? 'text-ralph-success' : undefined}
        />
        <StatCard
          label="Avg Loss"
          value={stats.losses > 0 ? formatPnl(stats.avg_loss) : '--'}
          subValue={stats.losses > 0 ? `worst: ${formatPnl(stats.worst_trade)}` : undefined}
          color={stats.losses > 0 ? 'text-red-400' : undefined}
        />
        <StatCard
          label="Profit Factor"
          value={stats.total_trades > 0 ? (stats.profit_factor === Infinity ? '∞' : stats.profit_factor.toFixed(2)) : '--'}
        />
        <StatCard
          label="Expectancy"
          value={stats.total_trades > 0 ? `${formatPnl(stats.expectancy)}/trade` : '--'}
          subValue={maxWinStreak > 0 || maxLossStreak > 0 ? `streak: ${maxWinStreak}W / ${maxLossStreak}L` : undefined}
          color={stats.expectancy > 0 ? 'text-ralph-success' : stats.expectancy < 0 ? 'text-red-400' : undefined}
        />
      </div>

      {/* #656: strategy-replacement provenance — history-backed with stats fallback */}
      {(history?.account_history ?? detail.account_history) && (
        <AccountHistory
          entries={history?.account_history ?? (detail.account_history || [])}
          accountName={strategy.account_name}
        />
      )}

      {/* Live Trade History — #1703: paginated from /history (full history), 5s poll stays fast */}
      <SharedTradeHistoryTable
        title="Trade History (Live)"
        trades={liveTrades}
        showFilters
        showQuantity
        emptyMessage={
          historyLoading && !history
            ? 'Loading full trade history…'
            : 'No trades recorded yet.'
        }
        headerNote={liveTableHeaderNote}
        headerNoteColor={historyError && !history ? 'text-yellow-400' : 'text-blue-300'}
      />
      {history && (
        <div className="bg-ralph-card border border-ralph-border rounded-lg px-4 py-2 flex items-center justify-between text-xs text-ralph-muted">
          <span>
            {historyLoading
              ? 'Loading…'
              : `Showing ${history.pagination.total === 0 ? 0 : history.pagination.offset + 1}–${Math.min(history.pagination.offset + history.pagination.limit, history.pagination.total)} of ${history.pagination.total} trades`}
          </span>
          <div className="flex items-center gap-2">
            <button
              className="px-2 py-1 rounded border border-ralph-border hover:bg-ralph-bg disabled:opacity-40 disabled:cursor-not-allowed"
              disabled={historyLoading || history.pagination.offset === 0}
              onClick={() => {
                setHistoryCursor({ id, offset: Math.max(0, history.pagination.offset - history.pagination.limit) });
              }}
            >
              &larr; Prev
            </button>
            <button
              className="px-2 py-1 rounded border border-ralph-border hover:bg-ralph-bg disabled:opacity-40 disabled:cursor-not-allowed"
              disabled={historyLoading || !history.pagination.has_more}
              onClick={() => {
                setHistoryCursor({ id, offset: history.pagination.offset + history.pagination.limit });
              }}
            >
              Next &rarr;
            </button>
          </div>
        </div>
      )}

      {/* #656/#1703: backtest trade history — full payload from /history, stacked below live for comparison */}
      <SharedTradeHistoryTable
        title="Trade History (Backtest)"
        trades={backtestTrades}
        showQuantity
        emptyMessage={
          historyLoading && !history
            ? 'Loading backtest trade history…'
            : backtest_meta?.available
              ? `No backtest trades in the last ${backtest_meta.window_days} days of the backtest window.`
              : 'Backtest trade data is not stored for this strategy.'
        }
        headerNote={backtestNote}
        headerNoteColor={backtestNoteColor}
      />
    </div>
  );
}
