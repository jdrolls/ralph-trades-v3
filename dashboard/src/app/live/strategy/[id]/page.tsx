'use client';

import { useEffect, useState, useCallback } from 'react';
import { useParams } from 'next/navigation';
import Link from 'next/link';
import {
  api,
  StrategyDetailResponse,
  StrategyTrade,
  BacktestTrade,
  AccountHistoryEntry,
} from '@/lib/api';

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

function formatTime(dateStr: string): string {
  const d = new Date(dateStr);
  return d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', hour12: false });
}

function formatDate(dateStr: string): string {
  const d = new Date(dateStr);
  return d.toLocaleDateString('en-US', { weekday: 'long', month: 'short', day: 'numeric', year: 'numeric' });
}

function formatShortDate(dateStr: string | null): string {
  if (!dateStr) return '—';
  const d = new Date(dateStr);
  if (Number.isNaN(d.getTime())) return '—';
  return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
}

// Normalized shape so the live and backtest tables share one renderer.
interface DisplayTrade {
  id: number | string;
  time: string; // ISO timestamp used for day-grouping + time column
  action: 'Buy' | 'Sell';
  entry: number;
  exit: number;
  qty: number | string;
  pnl: number;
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

function liveToDisplay(t: StrategyTrade): DisplayTrade {
  return {
    id: t.id,
    time: t.opened_at,
    action: deriveLiveAction(t),
    entry: Number(t.entry_price),
    exit: Number(t.exit_price),
    qty: t.quantity,
    pnl: Number(t.pnl),
  };
}

function backtestToDisplay(t: BacktestTrade, contracts: number): DisplayTrade {
  return {
    id: `bt-${t.id}`,
    time: t.exit_time || t.entry_time || '',
    action: t.direction === 'Short' ? 'Sell' : 'Buy',
    entry: Number(t.entry_price),
    exit: Number(t.exit_price),
    qty: contracts,
    pnl: Number(t.pnl),
  };
}

function groupTradesByDay(trades: DisplayTrade[]): Map<string, DisplayTrade[]> {
  const groups = new Map<string, DisplayTrade[]>();
  for (const t of trades) {
    if (!t.time) continue;
    const day = new Date(t.time).toISOString().split('T')[0];
    if (!groups.has(day)) groups.set(day, []);
    groups.get(day)!.push(t);
  }
  return groups;
}

// Shared, self-contained trade history table (day-grouped, expandable). Used by both the
// live table (with result/action filters) and the backtest table (#656).
function TradeHistoryTable({
  title,
  trades,
  showFilters = false,
  emptyMessage,
  headerNote,
  headerNoteColor,
}: {
  title: string;
  trades: DisplayTrade[];
  showFilters?: boolean;
  emptyMessage: string;
  headerNote?: string;
  headerNoteColor?: string;
}) {
  const [expandedDays, setExpandedDays] = useState<Set<string>>(new Set());
  const [initialized, setInitialized] = useState(false);
  const [resultFilter, setResultFilter] = useState<'all' | 'win' | 'loss'>('all');
  const [actionFilter, setActionFilter] = useState<'all' | 'Buy' | 'Sell'>('all');

  // Auto-expand the latest 3 days on first arrival of data.
  useEffect(() => {
    if (!initialized && trades.length > 0) {
      const days = groupTradesByDay(trades);
      setExpandedDays(new Set(Array.from(days.keys()).slice(0, 3)));
      setInitialized(true);
    }
  }, [trades, initialized]);

  const toggleDay = (day: string) => {
    setExpandedDays((prev) => {
      const next = new Set(prev);
      if (next.has(day)) next.delete(day);
      else next.add(day);
      return next;
    });
  };

  const filtered = trades.filter((t) => {
    if (resultFilter === 'win' && t.pnl <= 0) return false;
    if (resultFilter === 'loss' && t.pnl > 0) return false;
    if (actionFilter !== 'all' && t.action !== actionFilter) return false;
    return true;
  });
  const grouped = groupTradesByDay(filtered);

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
      <div className="px-4 py-3 border-b border-ralph-border flex items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold text-ralph-text">{title}</h2>
          {headerNote && (
            <div className={`text-xs mt-0.5 ${headerNoteColor || 'text-ralph-muted'}`}>{headerNote}</div>
          )}
        </div>
        {showFilters && (
          <div className="flex items-center gap-3 shrink-0">
            <select
              value={resultFilter}
              onChange={(e) => setResultFilter(e.target.value as 'all' | 'win' | 'loss')}
              className="bg-ralph-bg border border-ralph-border rounded px-2 py-1 text-sm text-ralph-text"
            >
              <option value="all">All Results</option>
              <option value="win">Wins</option>
              <option value="loss">Losses</option>
            </select>
            <select
              value={actionFilter}
              onChange={(e) => setActionFilter(e.target.value as 'all' | 'Buy' | 'Sell')}
              className="bg-ralph-bg border border-ralph-border rounded px-2 py-1 text-sm text-ralph-text"
            >
              <option value="all">All Actions</option>
              <option value="Buy">Buy</option>
              <option value="Sell">Sell</option>
            </select>
          </div>
        )}
      </div>

      {grouped.size === 0 ? (
        <div className="p-8 text-center text-ralph-muted">
          {trades.length === 0 ? emptyMessage : 'No trades match the current filters.'}
        </div>
      ) : (
        <div>
          {Array.from(grouped.entries()).map(([day, dayTrades]) => {
            const dayPnl = dayTrades.reduce((sum, t) => sum + Number(t.pnl), 0);
            const dayWins = dayTrades.filter((t) => Number(t.pnl) > 0).length;
            const dayLosses = dayTrades.filter((t) => Number(t.pnl) <= 0).length;
            const isExpanded = expandedDays.has(day);

            return (
              <div key={day}>
                {/* Day Header */}
                <button
                  onClick={() => toggleDay(day)}
                  className="w-full px-4 py-2.5 flex items-center justify-between bg-ralph-bg/50 border-b border-ralph-border/50 hover:bg-ralph-bg/80 transition-colors text-left"
                >
                  <div className="flex items-center gap-2">
                    <span className="text-ralph-muted text-xs">{isExpanded ? '▼' : '▶'}</span>
                    <span className="text-ralph-text font-medium text-sm">{formatDate(day + 'T12:00:00')}</span>
                  </div>
                  <div className="flex items-center gap-4 text-sm">
                    <span className="text-ralph-muted">{dayTrades.length} trade{dayTrades.length !== 1 ? 's' : ''}</span>
                    <span className="text-ralph-muted">{dayWins}W / {dayLosses}L</span>
                    <span className={`font-mono ${pnlColor(dayPnl)}`}>{formatPnl(dayPnl)}</span>
                  </div>
                </button>

                {/* Day Trades */}
                {isExpanded && (
                  <div className="overflow-x-auto">
                    <table className="w-full text-sm">
                      <thead>
                        <tr className="text-left text-ralph-muted border-b border-ralph-border/30">
                          <th className="px-4 py-1.5 font-normal">Time</th>
                          <th className="px-4 py-1.5 font-normal">Action</th>
                          <th className="px-4 py-1.5 font-normal text-right">Entry</th>
                          <th className="px-4 py-1.5 font-normal text-right">Exit</th>
                          <th className="px-4 py-1.5 font-normal text-right">Qty</th>
                          <th className="px-4 py-1.5 font-normal text-right">P&L</th>
                          <th className="px-4 py-1.5 font-normal text-center">Result</th>
                        </tr>
                      </thead>
                      <tbody>
                        {dayTrades.map((t) => {
                          const pnl = Number(t.pnl);
                          return (
                            <tr key={t.id} className="border-b border-ralph-border/20 hover:bg-ralph-bg/30">
                              <td className="px-4 py-2 font-mono text-ralph-muted">{t.time ? formatTime(t.time) : '--'}</td>
                              <td className="px-4 py-2">
                                <span className={t.action === 'Buy' ? 'text-ralph-success' : 'text-red-400'}>
                                  {t.action}
                                </span>
                              </td>
                              <td className="px-4 py-2 text-right font-mono text-ralph-text">{t.entry.toFixed(2)}</td>
                              <td className="px-4 py-2 text-right font-mono text-ralph-text">{t.exit.toFixed(2)}</td>
                              <td className="px-4 py-2 text-right font-mono text-ralph-muted">{t.qty}</td>
                              <td className="px-4 py-2 text-right font-mono">
                                <PnlValue value={pnl} />
                              </td>
                              <td className="px-4 py-2 text-center">
                                {pnl > 0 ? (
                                  <span className="text-ralph-success text-xs font-semibold">WIN</span>
                                ) : (
                                  <span className="text-red-400 text-xs font-semibold">LOSS</span>
                                )}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* Footer */}
      {trades.length > 0 && (
        <div className="px-4 py-2 border-t border-ralph-border/50 text-ralph-muted text-xs">
          Showing {filtered.length} of {trades.length} trade{trades.length !== 1 ? 's' : ''} across {grouped.size} day{grouped.size !== 1 ? 's' : ''}
        </div>
      )}
    </div>
  );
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

  const [detail, setDetail] = useState<StrategyDetailResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const fetchData = useCallback(async () => {
    try {
      const d = await api.liveStrategyDetail(id);
      setDetail(d);
    } catch (err) {
      setError(String(err));
    } finally {
      setLoading(false);
    }
  }, [id]);

  useEffect(() => {
    fetchData();
    const interval = setInterval(fetchData, 5000);
    return () => clearInterval(interval);
  }, [fetchData]);

  if (loading) return <div className="text-ralph-muted">Loading strategy details...</div>;
  if (error || !detail) return <div className="text-red-400">Failed to load strategy: {error}</div>;

  const { strategy, backtest_meta, account_history } = detail;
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

  const trades = detail.trades;
  const liveTrades = trades.map(liveToDisplay);
  // scaled_to_contracts is null when the seat's contract size is unavailable — the API then
  // scaled backtest pnl by 1, so the Qty column / label reflect 1 contract (not a fabricated size).
  const scaledTo = backtest_meta?.scaled_to_contracts ?? null;
  const displayContracts = scaledTo ?? 1;
  const backtestTrades = (detail.backtest_trades || []).map((t) => backtestToDisplay(t, displayContracts));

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

  const deployedNote = `Deployed ${formatShortDate(strategy.created_at)} · showing only this strategy's trades on ${strategy.account_name}`;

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
  const backtestNote = backtest_meta?.available
    ? backtest_meta.source === 'fresh'
      ? `Last ${backtest_meta.window_days} days of fresh backtest${throughDate} · refreshed nightly · ${scaleNote}`
      : `Last ${backtest_meta.window_days} days of backtest from original discovery run${throughDate} · ${scaleNote}`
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
          <div className="flex items-center gap-2">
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

      {/* #656: strategy-replacement provenance — only renders when >1 strategy ran on the seat */}
      <AccountHistory entries={account_history || []} accountName={strategy.account_name} />

      {/* Live Trade History — with deployment-boundary marker (#656) */}
      <TradeHistoryTable
        title="Trade History (Live)"
        trades={liveTrades}
        showFilters
        emptyMessage="No trades recorded yet."
        headerNote={deployedNote}
        headerNoteColor="text-blue-300"
      />

      {/* #656: Recent backtest trade history — same format, stacked below live for comparison */}
      <TradeHistoryTable
        title="Trade History (Backtest)"
        trades={backtestTrades}
        emptyMessage={
          backtest_meta?.available
            ? `No backtest trades in the last ${backtest_meta.window_days} days of the backtest window.`
            : 'Backtest trade data is not stored for this strategy.'
        }
        headerNote={backtestNote}
        headerNoteColor={backtestNoteColor}
      />
    </div>
  );
}
