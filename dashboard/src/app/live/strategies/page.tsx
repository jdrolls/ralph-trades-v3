'use client';

import { useEffect, useState, useCallback, useMemo } from 'react';
import Link from 'next/link';
import { api, AvailableWinner, SimAccountEntry, LiveStrategyEntry } from '@/lib/api';

function EnableModal({
  winner,
  accounts,
  onClose,
  onEnable,
}: {
  winner: AvailableWinner;
  accounts: SimAccountEntry[];
  onClose: () => void;
  onEnable: (winnerId: string, config: { sim_account_id: number; contract_size: number; max_positions: number; daily_loss_limit: number; max_drawdown: number }) => void;
}) {
  const [accountId, setAccountId] = useState(accounts[0]?.id || 0);
  const [contractSize, setContractSize] = useState(winner.contract_size || 1);
  const [maxPositions, setMaxPositions] = useState(1);
  const [dailyLossLimit, setDailyLossLimit] = useState(500);
  const [maxDrawdown, setMaxDrawdown] = useState(2000);

  return (
    <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-6 max-w-md w-full mx-4">
        <h3 className="text-lg font-semibold text-ralph-text mb-4">
          Enable &quot;{winner.name}&quot; for Live Trading
        </h3>

        <div className="space-y-4">
          <div>
            <label className="block text-sm text-ralph-muted mb-1">Sim Account</label>
            <select
              value={accountId}
              onChange={(e) => setAccountId(Number(e.target.value))}
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
            >
              {accounts.map((a) => (
                <option key={a.id} value={a.id}>{a.name} ({a.environment})</option>
              ))}
            </select>
          </div>

          <div>
            <label className="block text-sm text-ralph-muted mb-1">Contract Size</label>
            <input
              type="number"
              value={contractSize}
              onChange={(e) => setContractSize(Number(e.target.value))}
              min={0.1}
              step={0.1}
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
            />
            <div className="text-xs text-ralph-muted mt-1">From backtest: {winner.contract_size}</div>
          </div>

          <div className="grid grid-cols-2 gap-4">
            <div>
              <label className="block text-sm text-ralph-muted mb-1">Max Positions</label>
              <input
                type="number"
                value={maxPositions}
                onChange={(e) => setMaxPositions(Number(e.target.value))}
                min={1}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
              />
            </div>
            <div>
              <label className="block text-sm text-ralph-muted mb-1">Daily Loss Limit</label>
              <input
                type="number"
                value={dailyLossLimit}
                onChange={(e) => setDailyLossLimit(Number(e.target.value))}
                min={100}
                step={100}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
              />
            </div>
          </div>

          <div>
            <label className="block text-sm text-ralph-muted mb-1">Max Drawdown (emergency shutoff)</label>
            <input
              type="number"
              value={maxDrawdown}
              onChange={(e) => setMaxDrawdown(Number(e.target.value))}
              min={500}
              step={500}
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
            />
          </div>

          <div className="text-xs text-ralph-muted bg-ralph-bg rounded p-3">
            <strong>Session:</strong> Uses strategy&apos;s backtest session (RTH)
            <br />
            <strong>TP/SL:</strong> Uses strategy&apos;s parameters (no override)
          </div>
        </div>

        <div className="flex justify-end gap-3 mt-6">
          <button onClick={onClose} className="px-4 py-2 text-sm text-ralph-muted hover:text-ralph-text">
            Cancel
          </button>
          <button
            onClick={() => onEnable(winner.id, {
              sim_account_id: accountId,
              contract_size: contractSize,
              max_positions: maxPositions,
              daily_loss_limit: dailyLossLimit,
              max_drawdown: maxDrawdown,
            })}
            className="px-4 py-2 text-sm bg-ralph-accent text-white rounded hover:bg-ralph-accent/80"
          >
            Enable Trading
          </button>
        </div>
      </div>
    </div>
  );
}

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
      w.name.toLowerCase().includes(q) ||
      w.strategy_type_id.toLowerCase().includes(q) ||
      w.instrument_id.toLowerCase().includes(q)
    );
  }, [winners, search]);

  const totalPages = Math.ceil(filteredWinners.length / PAGE_SIZE);
  const paginatedWinners = filteredWinners.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);

  // Reset page when search changes
  useEffect(() => { setPage(1); }, [search]);

  const handleEnable = async (winnerId: string, config: { sim_account_id: number; contract_size: number; max_positions: number; daily_loss_limit: number; max_drawdown: number }) => {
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

      {/* Currently Live Strategies */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border">
          <h2 className="text-lg font-semibold text-ralph-text">Live Strategies ({liveStrategies.filter(s => s.is_enabled).length})</h2>
        </div>
        {liveStrategies.filter(s => s.is_enabled).length === 0 ? (
          <div className="p-6 text-center text-ralph-muted">No strategies are currently live.</div>
        ) : (
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-ralph-muted border-b border-ralph-border">
                <th className="px-4 py-2">Strategy</th>
                <th className="px-4 py-2">Instrument</th>
                <th className="px-4 py-2">Account</th>
                <th className="px-4 py-2 text-right">P&L</th>
                <th className="px-4 py-2 text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {liveStrategies.filter(s => s.is_enabled).map((s) => (
                <tr key={s.id} className="border-b border-ralph-border/50">
                  <td className="px-4 py-2 font-medium text-ralph-text">{s.winner_name}</td>
                  <td className="px-4 py-2 text-ralph-muted">{s.instrument_id}</td>
                  <td className="px-4 py-2 text-ralph-muted">{s.account_name}</td>
                  <td className="px-4 py-2 text-right font-mono">
                    <span className={Number(s.total_pnl) >= 0 ? 'text-ralph-success' : 'text-red-400'}>
                      ${Number(s.total_pnl).toFixed(2)}
                    </span>
                  </td>
                  <td className="px-4 py-2 text-right">
                    <button
                      onClick={() => handleDisable(s.id)}
                      className="px-2 py-1 text-xs text-red-400 border border-red-400/30 rounded hover:bg-red-400/10"
                    >
                      Disable
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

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
                  <td className="px-4 py-2 text-right font-mono">{w.optimization_score?.toFixed(1)}</td>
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
        <EnableModal
          winner={enableWinner}
          accounts={accounts}
          onClose={() => setEnableWinner(null)}
          onEnable={handleEnable}
        />
      )}
    </div>
  );
}
