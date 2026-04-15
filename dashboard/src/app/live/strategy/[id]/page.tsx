'use client';

import { useEffect, useState, useCallback } from 'react';
import { useParams } from 'next/navigation';
import Link from 'next/link';
import { api, StrategyDetailResponse, StrategyTrade } from '@/lib/api';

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

function groupTradesByDay(trades: StrategyTrade[]): Map<string, StrategyTrade[]> {
  const groups = new Map<string, StrategyTrade[]>();
  for (const t of trades) {
    const day = new Date(t.opened_at).toISOString().split('T')[0];
    if (!groups.has(day)) groups.set(day, []);
    groups.get(day)!.push(t);
  }
  return groups;
}

function deriveAction(trade: StrategyTrade): 'Buy' | 'Sell' {
  // If entry > exit and pnl > 0, it was a short (Sell entry)
  // If entry < exit and pnl > 0, it was a long (Buy entry)
  if (trade.pnl > 0) {
    return trade.entry_price > trade.exit_price ? 'Sell' : 'Buy';
  } else {
    return trade.entry_price > trade.exit_price ? 'Buy' : 'Sell';
  }
}

export default function StrategyDetailPage() {
  const params = useParams();
  const id = Number(params.id);

  const [detail, setDetail] = useState<StrategyDetailResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [expandedDays, setExpandedDays] = useState<Set<string>>(new Set());
  const [resultFilter, setResultFilter] = useState<'all' | 'win' | 'loss'>('all');
  const [actionFilter, setActionFilter] = useState<'all' | 'Buy' | 'Sell'>('all');

  const fetchData = useCallback(async () => {
    try {
      const d = await api.liveStrategyDetail(id);
      setDetail(d);
      // Auto-expand latest 3 days on first load
      if (expandedDays.size === 0 && d.trades.length > 0) {
        const days = groupTradesByDay(d.trades);
        const first3 = Array.from(days.keys()).slice(0, 3);
        setExpandedDays(new Set(first3));
      }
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

  const toggleDay = (day: string) => {
    setExpandedDays(prev => {
      const next = new Set(prev);
      if (next.has(day)) next.delete(day);
      else next.add(day);
      return next;
    });
  };

  if (loading) return <div className="text-ralph-muted">Loading strategy details...</div>;
  if (error || !detail) return <div className="text-red-400">Failed to load strategy: {error}</div>;

  const { strategy, daily_breakdown } = detail;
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

  // Filter trades
  const filteredTrades = trades.filter(t => {
    const pnl = Number(t.pnl);
    if (resultFilter === 'win' && pnl <= 0) return false;
    if (resultFilter === 'loss' && pnl > 0) return false;
    if (actionFilter !== 'all' && deriveAction(t) !== actionFilter) return false;
    return true;
  });

  const groupedTrades = groupTradesByDay(filteredTrades);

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
          value={stats.total_trades > 0 ? (stats.profit_factor === Infinity ? '\u221e' : stats.profit_factor.toFixed(2)) : '--'}
        />
        <StatCard
          label="Expectancy"
          value={stats.total_trades > 0 ? `${formatPnl(stats.expectancy)}/trade` : '--'}
          subValue={maxWinStreak > 0 || maxLossStreak > 0 ? `streak: ${maxWinStreak}W / ${maxLossStreak}L` : undefined}
          color={stats.expectancy > 0 ? 'text-ralph-success' : stats.expectancy < 0 ? 'text-red-400' : undefined}
        />
      </div>

      {/* Trade History */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border flex items-center justify-between">
          <h2 className="text-lg font-semibold text-ralph-text">Trade History</h2>
          <div className="flex items-center gap-3">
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
        </div>

        {groupedTrades.size === 0 ? (
          <div className="p-8 text-center text-ralph-muted">
            {trades.length === 0 ? 'No trades recorded yet.' : 'No trades match the current filters.'}
          </div>
        ) : (
          <div>
            {Array.from(groupedTrades.entries()).map(([day, dayTrades]) => {
              const dayPnl = dayTrades.reduce((sum: number, t: StrategyTrade) => sum + Number(t.pnl), 0);
              const dayWins = dayTrades.filter((t: StrategyTrade) => Number(t.pnl) > 0).length;
              const dayLosses = dayTrades.filter((t: StrategyTrade) => Number(t.pnl) <= 0).length;
              const isExpanded = expandedDays.has(day);

              return (
                <div key={day}>
                  {/* Day Header */}
                  <button
                    onClick={() => toggleDay(day)}
                    className="w-full px-4 py-2.5 flex items-center justify-between bg-ralph-bg/50 border-b border-ralph-border/50 hover:bg-ralph-bg/80 transition-colors text-left"
                  >
                    <div className="flex items-center gap-2">
                      <span className="text-ralph-muted text-xs">{isExpanded ? '\u25BC' : '\u25B6'}</span>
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
                            const action = deriveAction(t);
                            const pnl = Number(t.pnl);
                            return (
                              <tr key={t.id} className="border-b border-ralph-border/20 hover:bg-ralph-bg/30">
                                <td className="px-4 py-2 font-mono text-ralph-muted">{formatTime(t.opened_at)}</td>
                                <td className="px-4 py-2">
                                  <span className={action === 'Buy' ? 'text-ralph-success' : 'text-red-400'}>
                                    {action}
                                  </span>
                                </td>
                                <td className="px-4 py-2 text-right font-mono text-ralph-text">
                                  {parseFloat(String(t.entry_price)).toFixed(2)}
                                </td>
                                <td className="px-4 py-2 text-right font-mono text-ralph-text">
                                  {parseFloat(String(t.exit_price)).toFixed(2)}
                                </td>
                                <td className="px-4 py-2 text-right font-mono text-ralph-muted">
                                  {t.quantity}
                                </td>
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
            Showing {filteredTrades.length} of {trades.length} trades across {groupedTrades.size} day{groupedTrades.size !== 1 ? 's' : ''}
          </div>
        )}
      </div>
    </div>
  );
}
