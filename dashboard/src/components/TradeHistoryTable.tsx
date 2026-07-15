'use client';

import { useEffect, useMemo, useState } from 'react';

export type TradeDirection = 'Long' | 'Short';

export interface TradeHistoryRow {
  id: number | string;
  timestamp: string;
  direction: TradeDirection;
  entry: number;
  exit: number;
  exitReason?: string | null;
  quantity?: number | string;
  pnl: number;
}

const DISPLAY_TIMEZONE = 'America/New_York';

function dayKey(timestamp: string): string {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: DISPLAY_TIMEZONE,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(new Date(timestamp));
  const value = (type: Intl.DateTimeFormatPartTypes) =>
    parts.find((part) => part.type === type)?.value ?? '';
  return `${value('year')}-${value('month')}-${value('day')}`;
}

function formatDay(timestamp: string): string {
  return new Intl.DateTimeFormat('en-US', {
    timeZone: DISPLAY_TIMEZONE,
    weekday: 'long',
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  }).format(new Date(timestamp));
}

function formatTime(timestamp: string): string {
  return new Intl.DateTimeFormat('en-US', {
    timeZone: DISPLAY_TIMEZONE,
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(new Date(timestamp));
}

function formatPnl(value: number): string {
  return `${value >= 0 ? '+' : ''}$${value.toFixed(2)}`;
}

function pnlColor(value: number): string {
  return value > 0 ? 'text-ralph-success' : value < 0 ? 'text-red-400' : 'text-ralph-muted';
}

export function TradeHistoryTable({
  title,
  trades,
  emptyMessage,
  headerNote,
  headerNoteColor,
  showQuantity = false,
  showFilters = true,
}: {
  title: string;
  trades: TradeHistoryRow[];
  emptyMessage: string;
  headerNote?: string;
  headerNoteColor?: string;
  showQuantity?: boolean;
  showFilters?: boolean;
}) {
  const [expandedDays, setExpandedDays] = useState<Set<string>>(new Set());
  const [initialized, setInitialized] = useState(false);
  const [resultFilter, setResultFilter] = useState<'all' | 'win' | 'loss'>('all');
  const [directionFilter, setDirectionFilter] = useState<'all' | TradeDirection>('all');
  const [reasonFilter, setReasonFilter] = useState('all');
  const filterIdBase = title.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/(^-|-$)/g, '');

  const sortedTrades = useMemo(
    () => [...trades].sort((a, b) => Date.parse(b.timestamp) - Date.parse(a.timestamp)),
    [trades],
  );
  const exitReasons = useMemo(
    () => Array.from(new Set(sortedTrades.map((trade) => trade.exitReason).filter(Boolean) as string[])).sort(),
    [sortedTrades],
  );

  const filtered = sortedTrades.filter((trade) => {
    if (resultFilter === 'win' && trade.pnl <= 0) return false;
    if (resultFilter === 'loss' && trade.pnl > 0) return false;
    if (directionFilter !== 'all' && trade.direction !== directionFilter) return false;
    if (reasonFilter !== 'all' && trade.exitReason !== reasonFilter) return false;
    return true;
  });

  const grouped = useMemo(() => {
    const groups = new Map<string, TradeHistoryRow[]>();
    for (const trade of filtered) {
      if (!trade.timestamp || Number.isNaN(Date.parse(trade.timestamp))) continue;
      const key = dayKey(trade.timestamp);
      groups.set(key, [...(groups.get(key) ?? []), trade]);
    }
    return groups;
  }, [filtered]);

  useEffect(() => {
    if (!initialized && sortedTrades.length > 0) {
      const days = Array.from(new Set(sortedTrades.map((trade) => dayKey(trade.timestamp))));
      setExpandedDays(new Set(days.slice(0, 3)));
      setInitialized(true);
    }
  }, [initialized, sortedTrades]);

  function toggleDay(day: string) {
    setExpandedDays((previous) => {
      const next = new Set(previous);
      next.has(day) ? next.delete(day) : next.add(day);
      return next;
    });
  }

  return (
    <section className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
      <div className="px-4 py-3 border-b border-ralph-border flex flex-col lg:flex-row lg:items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold text-ralph-text">{title}</h2>
          {headerNote && <p className={`text-xs mt-0.5 ${headerNoteColor || 'text-ralph-muted'}`}>{headerNote}</p>}
          <p className="text-[11px] text-ralph-muted mt-1">Times shown in {DISPLAY_TIMEZONE}</p>
        </div>
        {showFilters && (
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 shrink-0">
            <label className="sr-only" htmlFor={`${filterIdBase}-result-filter`}>Filter by result</label>
            <select id={`${filterIdBase}-result-filter`} value={resultFilter} onChange={(event) => setResultFilter(event.target.value as typeof resultFilter)} className="bg-ralph-bg border border-ralph-border rounded px-2 py-1 text-sm text-ralph-text">
              <option value="all">All results</option><option value="win">Wins</option><option value="loss">Losses</option>
            </select>
            <label className="sr-only" htmlFor={`${filterIdBase}-direction-filter`}>Filter by direction</label>
            <select id={`${filterIdBase}-direction-filter`} value={directionFilter} onChange={(event) => setDirectionFilter(event.target.value as typeof directionFilter)} className="bg-ralph-bg border border-ralph-border rounded px-2 py-1 text-sm text-ralph-text">
              <option value="all">All directions</option><option value="Long">Long</option><option value="Short">Short</option>
            </select>
            <label className="sr-only" htmlFor={`${filterIdBase}-reason-filter`}>Filter by exit reason</label>
            <select id={`${filterIdBase}-reason-filter`} value={reasonFilter} onChange={(event) => setReasonFilter(event.target.value)} className="bg-ralph-bg border border-ralph-border rounded px-2 py-1 text-sm text-ralph-text">
              <option value="all">All exit reasons</option>
              {exitReasons.map((reason) => <option key={reason} value={reason}>{reason}</option>)}
            </select>
          </div>
        )}
      </div>

      {grouped.size === 0 ? (
        <div className="p-8 text-center text-ralph-muted">{trades.length === 0 ? emptyMessage : 'No trades match the current filters.'}</div>
      ) : Array.from(grouped.entries()).map(([day, dayTrades]) => {
        const dayPnl = dayTrades.reduce((sum, trade) => sum + trade.pnl, 0);
        const wins = dayTrades.filter((trade) => trade.pnl > 0).length;
        const expanded = expandedDays.has(day);
        const panelId = `${title.replace(/[^a-z0-9]/gi, '-').toLowerCase()}-${day}`;
        return (
          <div key={day}>
            <button type="button" aria-expanded={expanded} aria-controls={panelId} onClick={() => toggleDay(day)} className="w-full px-4 py-2.5 flex items-center justify-between gap-3 bg-ralph-bg/50 border-b border-ralph-border/50 hover:bg-ralph-bg/80 text-left">
              <span className="flex items-center gap-2 min-w-0"><span aria-hidden="true" className="text-ralph-muted text-xs">{expanded ? '▼' : '▶'}</span><span className="text-ralph-text font-medium text-sm truncate">{formatDay(dayTrades[0].timestamp)}</span></span>
              <span className="flex items-center gap-3 text-xs sm:text-sm shrink-0"><span className="text-ralph-muted hidden sm:inline">{dayTrades.length} trades</span><span className="text-ralph-muted">{wins}W / {dayTrades.length - wins}L</span><span className={`font-mono ${pnlColor(dayPnl)}`}>{formatPnl(dayPnl)}</span></span>
            </button>
            {expanded && (
              <div id={panelId} className="overflow-x-auto">
                <table className="w-full min-w-[760px] text-sm">
                  <thead><tr className="text-left text-ralph-muted border-b border-ralph-border/30"><th className="sticky left-0 z-20 w-24 bg-ralph-card px-4 py-1.5 font-normal">Time</th><th className="sticky left-24 z-20 bg-ralph-card px-4 py-1.5 font-normal">Direction</th><th className="px-4 py-1.5 font-normal text-right">Entry</th><th className="px-4 py-1.5 font-normal text-right">Exit</th><th className="px-4 py-1.5 font-normal">Exit reason</th>{showQuantity && <th className="px-4 py-1.5 font-normal text-right">Qty</th>}<th className="px-4 py-1.5 font-normal text-right">P&amp;L</th><th className="px-4 py-1.5 font-normal text-center">Result</th></tr></thead>
                  <tbody>{dayTrades.map((trade) => <tr key={trade.id} className="border-b border-ralph-border/20 hover:bg-ralph-bg/30"><td className="sticky left-0 z-10 w-24 bg-ralph-card px-4 py-2 font-mono text-ralph-muted">{formatTime(trade.timestamp)}</td><td className={`sticky left-24 z-10 bg-ralph-card px-4 py-2 ${trade.direction === 'Long' ? 'text-ralph-success' : 'text-red-400'}`}>{trade.direction}</td><td className="px-4 py-2 text-right font-mono text-ralph-text">{trade.entry.toFixed(2)}</td><td className="px-4 py-2 text-right font-mono text-ralph-text">{trade.exit.toFixed(2)}</td><td className="px-4 py-2 text-ralph-muted">{trade.exitReason || '—'}</td>{showQuantity && <td className="px-4 py-2 text-right font-mono text-ralph-muted">{trade.quantity ?? '—'}</td>}<td className={`px-4 py-2 text-right font-mono ${pnlColor(trade.pnl)}`}>{formatPnl(trade.pnl)}</td><td className={`px-4 py-2 text-center text-xs font-semibold ${trade.pnl > 0 ? 'text-ralph-success' : 'text-red-400'}`}>{trade.pnl > 0 ? 'WIN' : 'LOSS'}</td></tr>)}</tbody>
                </table>
              </div>
            )}
          </div>
        );
      })}
      {trades.length > 0 && <div className="px-4 py-2 border-t border-ralph-border/50 text-ralph-muted text-xs">Showing {filtered.length} of {trades.length} trades across {grouped.size} trading days</div>}
    </section>
  );
}
