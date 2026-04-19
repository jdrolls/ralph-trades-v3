'use client';

import { useEffect, useState, useCallback, useMemo } from 'react';
import Link from 'next/link';
import { api, AvailableWinner, SimAccountEntry, LiveStrategyEntry, EnableStrategyConfig } from '@/lib/api';
import EnableLiveModal from '@/components/EnableLiveModal';

export default function StrategyManagement() {
  const [winners, setWinners] = useState<AvailableWinner[]>([]);
  const [liveStrategies, setLiveStrategies] = useState<LiveStrategyEntry[]>([]);
  const [accounts, setAccounts] = useState<SimAccountEntry[]>([]);
  const [enableWinner, setEnableWinner] = useState<AvailableWinner | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(1);
  const PAGE_SIZE = 25;

  const fetchData = useCallback(async () => {
    try {
      const [w, ls, a] = await Promise.all([
        api.liveWinnersAvailable(),
        api.liveStrategies(),
        api.liveAccounts(),
      ]);
      setWinners(w);
      setLiveStrategies(ls);
      setAccounts(a);
    } catch (err) {
      setError('Failed to load data');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { fetchData(); }, [fetchData]);

  const filteredWinners = useMemo(() => {
    if (!search.trim()) return winners;
    const q = search.toLowerCase();
    return winners.filter(w =>
      (w.name ?? '').toLowerCase().includes(q) ||
      (w.strategy_type_id ?? '').toLowerCase().includes(q) ||
      (w.instrument_id ?? '').toLowerCase().includes(q)
    );
  }, [winners, search]);

  const totalPages = Math.ceil(filteredWinners.length / PAGE_SIZE);
  const paginatedWinners = filteredWinners.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);

  // Reset page when search changes
  useEffect(() => { setPage(1); }, [search]);

  const handleEnable = async (winnerId: string, config: EnableStrategyConfig) => {
    try {
      await api.liveEnableStrategy(winnerId, config);
      setEnableWinner(null);
      await fetchData();
    } catch (err: any) {
      setError(err.message || 'Failed to enable strategy');
    }
  };

  const handleDisable = async (id: number) => {
    try {
      await api.liveDisableStrategy(id);
      await fetchData();
    } catch (err) {
      setError('Failed to disable strategy');
    }
  };

  if (loading) return <div className="text-ralph-muted">Loading...</div>;

  return (
    <div className="space-y-6">
      <div>
        <Link href="/live" className="text-sm text-ralph-muted hover:text-ralph-accent mb-1 inline-block">&larr; Back to Live</Link>
        <h1 className="text-2xl font-bold text-ralph-text">Strategy Management</h1>
      </div>

      {error && (
        <div className="bg-red-900/20 border border-red-500 rounded-lg p-3 text-red-400 text-sm">
          {error}
          <button onClick={() => setError(null)} className="ml-2 underline">dismiss</button>
        </div>
      )}

      {/* Currently Live Strategies — split by category */}
      {(() => {
        const enabled = liveStrategies.filter((s) => s.is_enabled);
        const copyTrade = enabled.filter((s) => s.account_name?.startsWith('SimCT-'));
        const forward = enabled.filter((s) => !s.account_name?.startsWith('SimCT-'));

        const renderRows = (rows: typeof enabled) => (
          <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-ralph-muted border-b border-ralph-border">
                <th className="px-3 py-2">Strategy</th>
                <th className="px-3 py-2">Instrument</th>
                <th className="px-3 py-2">Account</th>
                <th className="px-3 py-2 text-right" title="Discovery score (apex_potential_score)">Orig</th>
                <th className="px-3 py-2 text-right" title="Score on all data as of last refresh">Fresh</th>
                <th className="px-3 py-2 text-right" title="Score on data from discovery date forward (out-of-sample)">Fwd</th>
                <th className="px-3 py-2 text-right" title="Score on last 30 days only (regime sensitivity)">30d</th>
                <th className="px-3 py-2 text-right" title="Total P&L from live trading">P&L</th>
                <th className="px-3 py-2 text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((s) => {
                const orig = s.apex_potential_score ?? 0;
                const fresh = s.fresh_score;
                const forwardScore = s.forward_score;
                const recent = s.recent_score;

                // Color based on fresh/orig ratio
                const scoreColor = (score: number | null): string => {
                  if (score === null) return 'text-ralph-muted';
                  if (orig === 0) return 'text-ralph-text';
                  const ratio = score / orig;
                  if (ratio >= 0.8) return 'text-green-400';
                  if (ratio >= 0.5) return 'text-yellow-400';
                  return 'text-red-400';
                };

                const fmt = (n: number | null) => n === null ? '—' : n.toFixed(0);

                return (
                  <tr key={s.id} className="border-b border-ralph-border/50">
                    <td className="px-3 py-2 font-medium text-ralph-text">
                      <Link href={`/live/strategy/${s.id}`} className="hover:text-ralph-accent">
                        {s.winner_name}
                      </Link>
                    </td>
                    <td className="px-3 py-2 text-ralph-muted">{s.instrument_id}</td>
                    <td className="px-3 py-2 text-ralph-muted">{s.account_name}</td>
                    <td className="px-3 py-2 text-right font-mono text-ralph-text">{orig.toFixed(0)}</td>
                    <td className={`px-3 py-2 text-right font-mono ${scoreColor(fresh)}`}>{fmt(fresh)}</td>
                    <td className={`px-3 py-2 text-right font-mono ${scoreColor(forwardScore)}`}>{fmt(forwardScore)}</td>
                    <td className={`px-3 py-2 text-right font-mono ${scoreColor(recent)}`}>{fmt(recent)}</td>
                    <td className="px-3 py-2 text-right font-mono">
                      <span className={Number(s.total_pnl) >= 0 ? 'text-ralph-success' : 'text-red-400'}>
                        ${Number(s.total_pnl).toFixed(0)}
                      </span>
                    </td>
                    <td className="px-3 py-2 text-right">
                      <button
                        onClick={() => handleDisable(s.id)}
                        className="px-2 py-1 text-xs text-red-400 border border-red-400/30 rounded hover:bg-red-400/10"
                      >
                        Disable
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          </div>
        );

        if (enabled.length === 0) {
          return (
            <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
              <div className="px-4 py-3 border-b border-ralph-border">
                <h2 className="text-lg font-semibold text-ralph-text">Live Strategies (0)</h2>
                <p className="text-xs text-ralph-muted mt-1">
                  Scores refreshed weekly (Mon 11:00 UTC). Color: <span className="text-green-400">held</span> / <span className="text-yellow-400">degraded</span> / <span className="text-red-400">stale</span>
                </p>
              </div>
              <div className="p-6 text-center text-ralph-muted">No strategies are currently live.</div>
            </div>
          );
        }

        return (
          <>
            <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
              <div className="px-4 py-3 border-b border-ralph-border flex items-center justify-between">
                <div>
                  <h2 className="text-lg font-semibold text-ralph-text">Copy Trade ({copyTrade.length})</h2>
                  <p className="text-xs text-ralph-muted mt-1">Live to prop firm PA accounts via SimCT-* sims.</p>
                </div>
                <span className="text-xs text-ralph-muted">
                  Color: <span className="text-green-400">held</span> / <span className="text-yellow-400">degraded</span> / <span className="text-red-400">stale</span>
                </span>
              </div>
              {copyTrade.length === 0 ? (
                <div className="p-6 text-center text-ralph-muted text-sm">No copy-trade strategies enabled.</div>
              ) : (
                renderRows(copyTrade)
              )}
            </div>

            <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
              <div className="px-4 py-3 border-b border-ralph-border">
                <h2 className="text-lg font-semibold text-ralph-text">Forward Testing ({forward.length})</h2>
                <p className="text-xs text-ralph-muted mt-1">Warm-up phase. Best 1–2 candidates per prop firm before promoting to a real PA account.</p>
              </div>
              {forward.length === 0 ? (
                <div className="p-6 text-center text-ralph-muted text-sm">No forward-testing strategies enabled.</div>
              ) : (
                renderRows(forward)
              )}
            </div>
          </>
        );
      })()}

      {/* Available Winners */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border flex items-center justify-between gap-4">
          <h2 className="text-lg font-semibold text-ralph-text whitespace-nowrap">
            Available Winners ({filteredWinners.length.toLocaleString()})
          </h2>
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search by name, strategy, or instrument..."
            className="flex-1 max-w-md bg-ralph-bg border border-ralph-border rounded px-3 py-1.5 text-sm text-ralph-text placeholder:text-ralph-muted/50"
          />
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-ralph-muted border-b border-ralph-border">
                <th className="px-4 py-2">Name</th>
                <th className="px-4 py-2">Strategy</th>
                <th className="px-4 py-2">Instrument</th>
                <th className="px-4 py-2 text-right">Score</th>
                <th className="px-4 py-2 text-right">Sharpe</th>
                <th className="px-4 py-2 text-center">Status</th>
                <th className="px-4 py-2 text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {paginatedWinners.map((w) => (
                <tr key={w.id} className="border-b border-ralph-border/50 hover:bg-ralph-bg/50">
                  <td className="px-4 py-2 font-medium text-ralph-text">{w.name}</td>
                  <td className="px-4 py-2 text-ralph-muted">{w.strategy_type_id}</td>
                  <td className="px-4 py-2 text-ralph-muted">{w.instrument_id}</td>
                  <td className="px-4 py-2 text-right font-mono">{(w.apex_potential_score ?? w.optimization_score)?.toFixed(1)}</td>
                  <td className="px-4 py-2 text-right font-mono">{w.sharpe_ratio?.toFixed(2)}</td>
                  <td className="px-4 py-2 text-center">
                    {w.is_live ? (
                      <span className="text-xs text-ralph-success">LIVE</span>
                    ) : (
                      <span className="text-xs text-ralph-muted">Available</span>
                    )}
                  </td>
                  <td className="px-4 py-2 text-right">
                    {!w.is_live && accounts.length > 0 && (
                      <button
                        onClick={() => setEnableWinner(w)}
                        className="px-2 py-1 text-xs text-ralph-accent border border-ralph-accent/30 rounded hover:bg-ralph-accent/10"
                      >
                        Trade
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {/* Pagination */}
        {totalPages > 1 && (
          <div className="px-4 py-3 border-t border-ralph-border flex items-center justify-between text-sm">
            <span className="text-ralph-muted">
              Page {page} of {totalPages} ({filteredWinners.length.toLocaleString()} winners)
            </span>
            <div className="flex gap-2">
              <button
                onClick={() => setPage(p => Math.max(1, p - 1))}
                disabled={page === 1}
                className="px-3 py-1 rounded border border-ralph-border text-ralph-text disabled:opacity-30 hover:bg-ralph-bg"
              >
                Prev
              </button>
              <button
                onClick={() => setPage(p => Math.min(totalPages, p + 1))}
                disabled={page === totalPages}
                className="px-3 py-1 rounded border border-ralph-border text-ralph-text disabled:opacity-30 hover:bg-ralph-bg"
              >
                Next
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Enable Modal */}
      {enableWinner && (
        <EnableLiveModal
          winner={enableWinner}
          accounts={accounts}
          onClose={() => setEnableWinner(null)}
          onEnable={handleEnable}
        />
      )}
    </div>
  );
}
