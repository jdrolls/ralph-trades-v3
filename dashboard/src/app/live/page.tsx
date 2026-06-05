'use client';

import { useEffect, useState, useCallback } from 'react';
import Link from 'next/link';
import { api, LiveStatus } from '@/lib/api';
import { AccountHealthCell } from '@/components/AccountHealthCell';

function StatCard({ label, value, subValue, color }: { label: string; value: string | number; subValue?: string; color?: string }) {
  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <div className="text-ralph-muted text-xs uppercase tracking-wide">{label}</div>
      <div className={`text-2xl font-bold mt-1 ${color || 'text-ralph-text'}`}>{value}</div>
      {subValue && <div className="text-ralph-muted text-sm mt-1">{subValue}</div>}
    </div>
  );
}

function PnlValue({ value }: { value: number }) {
  const color = value > 0 ? 'text-ralph-success' : value < 0 ? 'text-red-400' : 'text-ralph-muted';
  const prefix = value > 0 ? '+' : '';
  return <span className={color}>{prefix}${value.toFixed(2)}</span>;
}

// Color the % to TP value:
//   >80  → green (almost at TP)
//   50–80 → yellow (in good shape)
//   <0    → muted gray (moving toward SL)
//   0–50  → default text
function pctToTpColor(pct: number): string {
  if (pct > 80) return 'text-ralph-success';
  if (pct > 50) return 'text-yellow-400';
  if (pct <= 0) return 'text-ralph-muted';
  return 'text-ralph-text';
}

export default function LiveOverview() {
  const [status, setStatus] = useState<LiveStatus | null>(null);
  const [loading, setLoading] = useState(true);

  const fetchStatus = useCallback(async () => {
    try {
      const data = await api.liveStatus();
      setStatus(data);
    } catch (error) {
      console.error('Failed to fetch live status:', error);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchStatus();
    const interval = setInterval(fetchStatus, 5000); // Poll every 5s
    return () => clearInterval(interval);
  }, [fetchStatus]);

  if (loading) {
    return <div className="text-ralph-muted">Loading live trading status...</div>;
  }

  if (!status) {
    return <div className="text-red-400">Failed to load live trading status</div>;
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
        <h1 className="text-2xl font-bold text-ralph-text">Live Trading</h1>
        <div className="flex flex-wrap gap-2">
          <Link href="/live/strategies" className="px-3 py-1.5 text-sm bg-ralph-accent text-white rounded hover:bg-ralph-accent/80">
            Manage Strategies
          </Link>
          <Link href="/live/accounts" className="px-3 py-1.5 text-sm bg-ralph-card border border-ralph-border text-ralph-text rounded hover:bg-ralph-bg">
            Accounts
          </Link>
        </div>
      </div>

      {/* Stats Cards + tables — split by category. Copy-trade stats sit on top
          (they matter most: real prop-firm PA accounts), forward-testing stats
          repeat below for the warm-up bench. Each group's stats are aggregated
          from its own rows rather than the global LiveStatus totals. */}
      {(() => {
        const copyTrade = status.strategies.filter((s) => s.account?.startsWith('SimCT-'));
        const forward = status.strategies.filter((s) => !s.account?.startsWith('SimCT-'));

        // Aggregate the four headline metrics over an arbitrary strategy group.
        const aggregate = (rows: typeof status.strategies) => ({
          activeStrategies: rows.length,
          openPositions: rows.filter((s) => s.current_position !== 0).length,
          dailyPnl: rows.reduce((sum, s) => sum + (s.daily_pnl || 0), 0),
          totalPnl: rows.reduce((sum, s) => sum + (s.total_pnl || 0), 0),
        });

        const StatsGrid = ({ rows }: { rows: typeof status.strategies }) => {
          const a = aggregate(rows);
          return (
            <div className="grid grid-cols-2 md:grid-cols-4 gap-4 mb-4">
              <StatCard label="Active Strategies" value={a.activeStrategies} />
              <StatCard label="Open Positions" value={a.openPositions} />
              <StatCard
                label="Daily P&L"
                value={`${a.dailyPnl >= 0 ? '+' : ''}$${a.dailyPnl.toFixed(2)}`}
                color={a.dailyPnl >= 0 ? 'text-ralph-success' : 'text-red-400'}
              />
              <StatCard
                label="Total P&L"
                value={`${a.totalPnl >= 0 ? '+' : ''}$${a.totalPnl.toFixed(2)}`}
                color={a.totalPnl >= 0 ? 'text-ralph-success' : 'text-red-400'}
              />
            </div>
          );
        };

        const renderPosition = (cp: number) => {
          if (cp === 0) return <span className="text-ralph-muted">Flat</span>;
          if (cp > 0) return <span className="text-ralph-success">&uarr; +{cp} Long</span>;
          return <span className="text-red-400">&darr; {cp} Short</span>;
        };

        const renderTable = (rows: typeof status.strategies, showHealth: boolean) => (
          <>
            {/* Desktop table — unchanged from prior behavior, hidden below lg.
                Copy Trade pages add an Account Health column (issue #240A);
                Forward Testing omits it because those rows have no PA-account
                binding (health is always null). */}
            <div className="hidden lg:block overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="text-left text-ralph-muted border-b border-ralph-border">
                    <th className="px-4 py-2">Strategy</th>
                    <th className="px-4 py-2">Instrument</th>
                    <th className="px-4 py-2">Account</th>
                    {showHealth && (
                      <th className="px-4 py-2 text-right">Account Health</th>
                    )}
                    <th className="px-4 py-2 text-right">Position</th>
                    <th className="px-4 py-2 text-right">Unreal. P&L</th>
                    <th className="px-4 py-2 text-right">TP &middot; SL</th>
                    <th className="px-4 py-2 text-right">% to TP</th>
                    <th className="px-4 py-2 text-right">Daily P&L</th>
                    <th className="px-4 py-2 text-right">Total P&L</th>
                    <th className="px-4 py-2 text-center">Status</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map((s) => {
                    const pc = s.position_context;
                    return (
                      <tr key={s.id} className="border-b border-ralph-border/50 hover:bg-ralph-bg/50">
                        <td className="px-4 py-2 font-medium">
                          <Link href={`/live/strategy/${s.id}`} className="text-ralph-accent hover:underline">
                            {s.winner_name}
                          </Link>
                        </td>
                        <td className="px-4 py-2 text-ralph-muted">{s.instrument}</td>
                        <td className="px-4 py-2 text-ralph-muted">{s.account}</td>
                        {showHealth && (
                          <td className="px-4 py-2 text-right">
                            <AccountHealthCell health={s.account_health} variant="desktop" />
                          </td>
                        )}
                        <td className="px-4 py-2 text-right font-mono">{renderPosition(s.current_position)}</td>
                        <td className="px-4 py-2 text-right font-mono">
                          {pc ? (
                            <PnlValue value={pc.unrealized_pnl} />
                          ) : (
                            <span className="text-ralph-muted">&mdash;</span>
                          )}
                        </td>
                        <td className="px-4 py-2 text-right font-mono text-ralph-muted text-xs">
                          {pc ? (
                            <>TP ${pc.tp_dollars.toFixed(0)} &middot; SL ${pc.sl_dollars.toFixed(0)}</>
                          ) : (
                            <span className="text-ralph-muted">&mdash;</span>
                          )}
                        </td>
                        <td className="px-4 py-2 text-right font-mono">
                          {pc ? (
                            <span className={pctToTpColor(pc.pct_to_tp)}>
                              {pc.pct_to_tp > 0 ? '+' : ''}{pc.pct_to_tp.toFixed(1)}%
                            </span>
                          ) : (
                            <span className="text-ralph-muted">&mdash;</span>
                          )}
                        </td>
                        <td className="px-4 py-2 text-right font-mono">
                          <PnlValue value={s.daily_pnl} />
                        </td>
                        <td className="px-4 py-2 text-right font-mono">
                          <PnlValue value={s.total_pnl} />
                        </td>
                        <td className="px-4 py-2 text-center">
                          <span className={`inline-block w-2 h-2 rounded-full ${s.is_enabled ? 'bg-ralph-success' : 'bg-gray-500'}`} />
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>

            {/* Mobile cards — one card per strategy, every desktop column present
                as a labeled row. Strategy name is the only Link so a tap on the
                rest of the card does not navigate. */}
            <div className="lg:hidden divide-y divide-ralph-border">
              {rows.map((s) => {
                const pc = s.position_context;
                return (
                  <div key={s.id} className="p-4 space-y-3">
                    {/* Header: strategy name link */}
                    <div className="flex items-start justify-between gap-3">
                      <Link
                        href={`/live/strategy/${s.id}`}
                        className="text-base font-semibold text-ralph-accent hover:underline break-words min-w-0"
                      >
                        {s.winner_name}
                      </Link>
                      <span
                        className={`inline-block w-2 h-2 rounded-full mt-2 shrink-0 ${
                          s.is_enabled ? 'bg-ralph-success' : 'bg-gray-500'
                        }`}
                        aria-label={s.is_enabled ? 'Enabled' : 'Disabled'}
                      />
                    </div>

                    {/* Sub-header: instrument + account, muted */}
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-ralph-muted">
                      <span>
                        <span className="uppercase tracking-wider">Instrument</span>{' '}
                        <span className="text-ralph-text font-mono">{s.instrument}</span>
                      </span>
                      <span>
                        <span className="uppercase tracking-wider">Account</span>{' '}
                        <span className="text-ralph-text font-mono">{s.account}</span>
                      </span>
                    </div>

                    {/* Financial data: label-on-left, value-on-right rows */}
                    <div className="space-y-2 pt-1">
                      {showHealth && (
                        <div className="flex items-start justify-between gap-3">
                          <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">
                            Account Health
                          </div>
                          <div className="text-sm text-right">
                            <AccountHealthCell health={s.account_health} variant="mobile" />
                          </div>
                        </div>
                      )}
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">
                          Position
                        </div>
                        <div className="text-sm text-right font-mono">
                          {renderPosition(s.current_position)}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">
                          Unreal. P&L
                        </div>
                        <div className="text-sm text-right font-mono">
                          {pc ? (
                            <PnlValue value={pc.unrealized_pnl} />
                          ) : (
                            <span className="text-ralph-muted">&mdash;</span>
                          )}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">
                          TP &middot; SL
                        </div>
                        <div className="text-sm text-right font-mono text-ralph-muted">
                          {pc ? (
                            <>TP ${pc.tp_dollars.toFixed(0)} &middot; SL ${pc.sl_dollars.toFixed(0)}</>
                          ) : (
                            <span>&mdash;</span>
                          )}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">
                          % to TP
                        </div>
                        <div className="text-sm text-right font-mono">
                          {pc ? (
                            <span className={pctToTpColor(pc.pct_to_tp)}>
                              {pc.pct_to_tp > 0 ? '+' : ''}
                              {pc.pct_to_tp.toFixed(1)}%
                            </span>
                          ) : (
                            <span className="text-ralph-muted">&mdash;</span>
                          )}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">
                          Daily P&L
                        </div>
                        <div className="text-sm text-right font-mono">
                          <PnlValue value={s.daily_pnl} />
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">
                          Total P&L
                        </div>
                        <div className="text-sm text-right font-mono">
                          <PnlValue value={s.total_pnl} />
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">
                          Status
                        </div>
                        <div className="text-sm text-right">
                          <span
                            className={
                              s.is_enabled ? 'text-ralph-success' : 'text-ralph-muted'
                            }
                          >
                            {s.is_enabled ? 'Enabled' : 'Disabled'}
                          </span>
                        </div>
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          </>
        );

        if (status.strategies.length === 0) {
          return (
            <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
              <div className="p-8 text-center text-ralph-muted">
                No strategies enabled for live trading.{' '}
                <Link href="/live/strategies" className="text-ralph-accent hover:underline">
                  Enable one from the leaderboard
                </Link>
              </div>
            </div>
          );
        }

        return (
          <>
            {/* Copy-trade group stats (top — these are the real PA accounts) */}
            <StatsGrid rows={copyTrade} />

            <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
              <div className="px-4 py-3 border-b border-ralph-border flex items-center justify-between">
                <h2 className="text-lg font-semibold text-ralph-text">Copy Trade ({copyTrade.length})</h2>
                <span className="text-xs text-ralph-muted">Live to prop firm PA accounts</span>
              </div>
              {copyTrade.length === 0 ? (
                <div className="p-6 text-center text-ralph-muted text-sm">No copy-trade strategies enabled.</div>
              ) : (
                renderTable(copyTrade, true)
              )}
            </div>

            {/* Forward-testing group stats (below copy-trade — the warm-up bench) */}
            <StatsGrid rows={forward} />

            <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
              <div className="px-4 py-3 border-b border-ralph-border flex items-center justify-between">
                <h2 className="text-lg font-semibold text-ralph-text">Forward Testing ({forward.length})</h2>
                <span className="text-xs text-ralph-muted">Warm-up phase before going to a PA account</span>
              </div>
              {forward.length === 0 ? (
                <div className="p-6 text-center text-ralph-muted text-sm">No forward-testing strategies enabled.</div>
              ) : (
                renderTable(forward, false)
              )}
            </div>
          </>
        );
      })()}

      {/* Quick Links */}
      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        <Link href="/live/positions" className="bg-ralph-card border border-ralph-border rounded-lg p-4 hover:border-ralph-accent transition-colors">
          <div className="text-ralph-text font-semibold">Positions</div>
          <div className="text-ralph-muted text-sm mt-1">View open positions and order history</div>
        </Link>
        <Link href="/live/strategies" className="bg-ralph-card border border-ralph-border rounded-lg p-4 hover:border-ralph-accent transition-colors">
          <div className="text-ralph-text font-semibold">Strategy Management</div>
          <div className="text-ralph-muted text-sm mt-1">Enable/disable strategies for live trading</div>
        </Link>
        <Link href="/live/accounts" className="bg-ralph-card border border-ralph-border rounded-lg p-4 hover:border-ralph-accent transition-colors">
          <div className="text-ralph-text font-semibold">Account Management</div>
          <div className="text-ralph-muted text-sm mt-1">Manage Tradovate SIM accounts</div>
        </Link>
      </div>
    </div>
  );
}
