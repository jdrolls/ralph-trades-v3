'use client';

import { useEffect, useState } from 'react';
import { api, Winner } from '@/lib/api';

function DownloadButton({ type, id, runId }: { type: string; id: string; runId?: string }) {
  const getUrl = () => {
    const base = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:4000';
    switch(type) {
      case 'csv': return `${base}/api/trades/${runId}`;
      case 'cs': return `${base}/api/export/ninjascript/${id}`;
      case 'md': return `${base}/api/export/report/${id}`;
      default: return '#';
    }
  }
  
  return (
    <a 
      href={getUrl()} 
      target="_blank" 
      rel="noopener noreferrer"
      className="text-[10px] px-2 py-1 bg-ralph-bg border border-ralph-border rounded hover:bg-ralph-accent/10 hover:border-ralph-accent hover:text-ralph-text text-ralph-muted transition-colors font-mono"
    >
      .{type.toUpperCase()}
    </a>
  );
}

function PhaseLeaderboard({ phase, winners, loading }: { phase: number; winners: Winner[]; loading: boolean }) {
  const [sortField, setSortField] = useState<keyof Winner>('apex_pass_rate');
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('desc');

  const phaseInfo = {
    1: { name: 'Phase 1: Evaluation', description: '$3K Target - Sprint Mode', color: 'text-blue-400' },
    2: { name: 'Phase 2: PA Builder', description: '$3K Buffer - Consistency Mode', color: 'text-purple-400' },
    3: { name: 'Phase 3: Income', description: 'Survival - Marathon Mode', color: 'text-green-400' },
  }[phase] || { name: `Phase ${phase}`, description: '', color: 'text-ralph-accent' };

  const handleSort = (field: keyof Winner) => {
    if (sortField === field) {
      setSortDir(sortDir === 'asc' ? 'desc' : 'asc');
    } else {
      setSortField(field);
      setSortDir('desc');
    }
  };

  const sortedWinners = [...winners].sort((a, b) => {
    const valA = a[sortField] ?? 0;
    const valB = b[sortField] ?? 0;
    if (valA === valB) return 0;
    return sortDir === 'asc' ? (valA > valB ? 1 : -1) : (valA < valB ? 1 : -1);
  });

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-6">
      <div className="flex items-center justify-between mb-4">
        <div>
          <h2 className={`text-xl font-bold ${phaseInfo.color}`}>{phaseInfo.name}</h2>
          <p className="text-ralph-muted text-sm mt-1">{phaseInfo.description}</p>
        </div>
        <div className="text-right">
          <div className="text-2xl font-bold text-ralph-text">{winners.length}</div>
          <div className="text-ralph-muted text-xs">Strategies</div>
        </div>
      </div>

      {loading ? (
        <div className="text-center py-8 text-ralph-muted">Loading...</div>
      ) : winners.length > 0 ? (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-xs text-ralph-muted border-b border-ralph-border">
                <th className="text-left pb-2 pl-2">Strategy</th>
                <th className="text-right pb-2 cursor-pointer hover:text-ralph-text" onClick={() => handleSort('apex_pass_rate')}>Pass Rate {sortField === 'apex_pass_rate' && (sortDir === 'asc' ? '↑' : '↓')}</th>
                <th className="text-right pb-2">30d / 90d / 365d</th>
                <th className="text-right pb-2 cursor-pointer hover:text-ralph-text" onClick={() => handleSort('sharpe_ratio')}>Sharpe {sortField === 'sharpe_ratio' && (sortDir === 'asc' ? '↑' : '↓')}</th>
                <th className="text-right pb-2 cursor-pointer hover:text-ralph-text" onClick={() => handleSort('apex_avg_days')}>Avg Days {sortField === 'apex_avg_days' && (sortDir === 'asc' ? '↑' : '↓')}</th>
                <th className="text-right pb-2 pr-2">Downloads</th>
              </tr>
            </thead>
            <tbody>
              {sortedWinners.slice(0, 10).map((winner) => {
                // Determine which phase metrics to show based on the leaderboard context or best phase
                // Actually, let's show the breakdown for the CURRENT phase being displayed
                const p = phase as 1 | 2 | 3;
                const pr30 = winner[`apex_phase${p}_pr30` as keyof Winner] as number | undefined;
                const pr90 = winner[`apex_phase${p}_pr90` as keyof Winner] as number | undefined;
                const pr365 = winner[`apex_phase${p}_pr365` as keyof Winner] as number | undefined;

                return (
                <tr key={winner.id} className="border-b border-ralph-border/50 hover:bg-ralph-bg/50 transition-colors">
                  <td className="py-3 pl-2">
                    <div className="font-medium text-ralph-text flex items-center">
                      {winner.name || 'Unknown Hero'}
                      <span className="ml-2 text-xs text-ralph-muted font-normal bg-ralph-bg px-1.5 rounded border border-ralph-border">
                        {winner.strategy_type_id}
                      </span>
                    </div>
                    <div className="text-xs text-ralph-muted">{winner.instrument_id.replace('.v.0', '')}</div>
                  </td>
                  <td className={`text-right py-3 font-mono font-bold ${phaseInfo.color}`}>
                    {(winner.apex_pass_rate! * 100).toFixed(1)}%
                  </td>
                  <td className="text-right py-3 font-mono text-xs text-ralph-muted">
                    <span className={pr30 && pr30 > 0.5 ? "text-ralph-success" : ""}>{pr30 ? (pr30 * 100).toFixed(0) : '-'}</span> / 
                    <span className={pr90 && pr90 > 0.5 ? "text-ralph-success" : ""}> {pr90 ? (pr90 * 100).toFixed(0) : '-'}</span> / 
                    <span className={pr365 && pr365 > 0.5 ? "text-ralph-success" : ""}> {pr365 ? (pr365 * 100).toFixed(0) : '-'}</span>
                  </td>
                  <td className="text-right py-3 font-mono text-ralph-text">
                    {winner.sharpe_ratio.toFixed(2)}
                  </td>
                  <td className="text-right py-3 font-mono text-ralph-muted">
                    {winner.apex_avg_days?.toFixed(0) || '-'}
                  </td>
                  <td className="text-right py-3 pr-2">
                    <div className="flex justify-end space-x-2">
                      <DownloadButton type="csv" id={winner.id} runId={winner.run_id} />
                      <DownloadButton type="cs" id={winner.id} />
                      <DownloadButton type="md" id={winner.id} />
                    </div>
                  </td>
                </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="text-center py-8 text-ralph-muted">
          No strategies passed Phase {phase} yet.
        </div>
      )}
    </div>
  );
}

export default function ApexPage() {
  const [phase1Winners, setPhase1Winners] = useState<Winner[]>([]);
  const [phase2Winners, setPhase2Winners] = useState<Winner[]>([]);
  const [phase3Winners, setPhase3Winners] = useState<Winner[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    async function loadData() {
      try {
        const [p1, p2, p3] = await Promise.all([
          api.apexPhase1(),
          api.apexPhase2(),
          api.apexPhase3(),
        ]);
        setPhase1Winners(p1);
        setPhase2Winners(p2);
        setPhase3Winners(p3);
      } catch (error) {
        console.error('Failed to load Apex data:', error);
      } finally {
        setLoading(false);
      }
    }
    loadData();
    const interval = setInterval(loadData, 30000);
    return () => clearInterval(interval);
  }, []);

  return (
    <div className="space-y-8">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-3xl font-bold text-ralph-text">Apex Leaderboards</h1>
          <p className="text-ralph-muted mt-2">
            Strategies optimized for specific funding phases.
          </p>
        </div>
      </div>

      {/* Leaderboards */}
      <div className="space-y-6">
        <PhaseLeaderboard phase={1} winners={phase1Winners} loading={loading} />
        <PhaseLeaderboard phase={2} winners={phase2Winners} loading={loading} />
        <PhaseLeaderboard phase={3} winners={phase3Winners} loading={loading} />
      </div>

      {/* Info Box */}
      <div className="bg-ralph-card border border-ralph-accent/30 rounded-lg p-6">
        <h3 className="text-lg font-semibold text-ralph-accent mb-3">About Apex Phases</h3>
        <div className="space-y-4 text-sm text-ralph-muted">
          <div>
            <strong className="text-ralph-text block mb-1">Phase 1: Evaluation (The Sprint)</strong>
            Goal: Hit $3,000 profit target. Max Drawdown $2,500. Optimized for speed and pass rate.
          </div>
          <div>
            <strong className="text-ralph-text block mb-1">Phase 2: PA Builder (The First Payout)</strong>
            Goal: Reach $3,000 profit buffer. 30% Consistency Rule applied. Min 8 trading days. Optimized for eligibility.
          </div>
          <div>
            <strong className="text-ralph-text block mb-1">Phase 3: Income (The Marathon)</strong>
            Goal: Long-term survival and steady income ("Base Hits"). Optimized for risk-adjusted returns and survival over 365 days.
          </div>
        </div>
      </div>
    </div>
  );
}
