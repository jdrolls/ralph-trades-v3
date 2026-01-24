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
      className="text-[10px] px-2 py-1 bg-ralph-bg border border-ralph-border rounded hover:bg-ralph-accent/10 hover:border-ralph-accent hover:text-ralph-text text-ralph-muted transition-colors font-mono uppercase"
    >
      .{type}
    </a>
  );
}

function RefineButton({ id, status, onRefine }: { id: string; status?: string; onRefine: (id: string) => void }) {
  const isDisabled = status === 'in_progress' || status === 'completed';
  
  const getStatusColor = () => {
    switch(status) {
      case 'completed': return 'bg-green-900/30 text-green-400 border-green-700';
      case 'in_progress': return 'bg-yellow-900/30 text-yellow-400 border-yellow-700';
      case 'pending': return 'bg-blue-900/30 text-blue-400 border-blue-700';
      default: return 'bg-ralph-bg text-ralph-muted border-ralph-border hover:bg-ralph-accent/10 hover:border-ralph-accent hover:text-ralph-text';
    }
  };
  
  const getLabel = () => {
    switch(status) {
      case 'completed': return 'Refined';
      case 'in_progress': return 'Refining...';
      case 'pending': return 'Queued';
      default: return 'Refine';
    }
  };
  
  return (
    <button
      onClick={() => !isDisabled && onRefine(id)}
      disabled={isDisabled}
      className={`text-[10px] px-2 py-1 border rounded transition-colors font-mono uppercase ${getStatusColor()} ${isDisabled ? 'cursor-not-allowed opacity-60' : 'cursor-pointer'}`}
    >
      {getLabel()}
    </button>
  );
}

export default function WinnersPage() {
  const [winners, setWinners] = useState<Winner[]>([]);
  const [loading, setLoading] = useState(true);

  const handleRefine = async (id: string) => {
    try {
      const base = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:4000';
      const response = await fetch(`${base}/api/winners/${id}/refine`, {
        method: 'POST',
      });
      if (response.ok) {
        // Update local state to show pending status
        setWinners(prev => prev.map(w => 
          w.id === id ? { ...w, refinement_status: 'pending' } as Winner : w
        ));
      }
    } catch (error) {
      console.error('Failed to queue refinement:', error);
    }
  };

  useEffect(() => {
    async function loadWinners() {
      try {
        const data = await api.winners();
        setWinners(data);
      } catch (error) {
        console.error('Failed to load winners:', error);
      } finally {
        setLoading(false);
      }
    }
    loadWinners();
    const interval = setInterval(loadWinners, 30000);
    return () => clearInterval(interval);
  }, []);

  if (loading) return <div className="text-ralph-muted">Loading winners...</div>;

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-ralph-text">Winners Leaderboard</h1>
        <p className="text-ralph-muted mt-1">Strategies that passed Deflated Sharpe Ratio validation</p>
      </div>

      <div className="bg-ralph-card border border-ralph-border rounded-lg p-6 overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="text-xs text-ralph-muted border-b border-ralph-border">
              <th className="text-left py-3 px-4">Strategy</th>
              <th className="text-right py-3 px-4">Profit</th>
              <th className="text-right py-3 px-4">Sharpe</th>
              <th className="text-right py-3 px-4">Passed Phases</th>
              <th className="text-right py-3 px-4">30d / 90d / 365d</th>
              <th className="text-right py-3 px-4">Robustness</th>
              <th className="text-right py-3 px-4">Created</th>
              <th className="text-right py-3 px-4">Actions</th>
            </tr>
          </thead>
          <tbody>
            {winners.length > 0 ? (
              winners.map((winner) => {
                // For general winners table, show best phase breakdown
                const p = (winner.apex_phase || 1) as 1 | 2 | 3;
                // Since we don't have types for these optional props in api.ts yet, cast
                const pr30 = winner[`apex_phase${p}_pr30` as keyof Winner] as number | undefined;
                const pr90 = winner[`apex_phase${p}_pr90` as keyof Winner] as number | undefined;
                const pr365 = winner[`apex_phase${p}_pr365` as keyof Winner] as number | undefined;

                return (
                  <tr key={winner.id} className="border-b border-ralph-border/50 hover:bg-ralph-bg/50 transition-colors">
                    <td className="py-3 px-4">
                      <div className="font-medium text-ralph-text flex items-center">
                        {winner.id.substring(0,8)} {/* Use ID prefix if name missing for now, or fallback */}
                        {/* Assuming winner.name added in API update, if not it will be undefined */}
                        {(winner as any).name || 'Unknown Hero'}
                        <span className="ml-2 text-xs text-ralph-muted bg-ralph-bg px-1.5 rounded border border-ralph-border">
                            {winner.strategy_type_id}
                        </span>
                      </div>
                      <div className="text-xs text-ralph-muted">{winner.instrument_id.replace('.v.0', '')}</div>
                    </td>
                    <td className="text-right py-3 px-4 text-ralph-success font-mono">
                      ${winner.net_profit.toLocaleString()}
                    </td>
                    <td className="text-right py-3 px-4 text-ralph-text font-mono">
                      {winner.sharpe_ratio.toFixed(2)}
                    </td>
                    <td className="text-right py-3 px-4">
                      <div className="flex justify-end gap-1 flex-wrap">
                        {/* Check Phase 3 (Survival) */}
                        {(winner.apex_phase3_pr365 ?? 0) >= 0.50 && (
                          <span className="inline-block px-2 py-1 rounded text-xs font-bold bg-purple-900/30 text-purple-400">
                            P3
                          </span>
                        )}
                        {/* Check Phase 2 (PA) */}
                        {(winner.apex_phase2_pr90 ?? 0) >= 0.50 && (
                          <span className="inline-block px-2 py-1 rounded text-xs font-bold bg-green-900/30 text-green-400">
                            P2
                          </span>
                        )}
                        {/* Check Phase 1 (Sprint) */}
                        {(winner.apex_phase1_pr90 ?? 0) >= 0.50 && (
                          <span className="inline-block px-2 py-1 rounded text-xs font-bold bg-blue-900/30 text-blue-400">
                            P1
                          </span>
                        )}
                        {/* Fallback using legacy field if specific metrics missing */}
                        {!(winner.apex_phase3_pr365 || winner.apex_phase2_pr90 || winner.apex_phase1_pr90) && winner.apex_phase && (
                           <span className={`inline-block px-2 py-1 rounded text-xs font-bold ${
                            winner.apex_phase === 1 ? 'bg-blue-900/30 text-blue-400' :
                            winner.apex_phase === 2 ? 'bg-green-900/30 text-green-400' :
                            'bg-purple-900/30 text-purple-400'
                          }`}>
                            Phase {winner.apex_phase}
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="text-right py-3 px-4 font-mono text-xs text-ralph-muted">
                        <span className={pr30 && pr30 > 0.5 ? "text-ralph-success" : ""}>{pr30 ? (pr30 * 100).toFixed(0) : '-'}</span> / 
                        <span className={pr90 && pr90 > 0.5 ? "text-ralph-success" : ""}> {pr90 ? (pr90 * 100).toFixed(0) : '-'}</span> / 
                        <span className={pr365 && pr365 > 0.5 ? "text-ralph-success" : ""}> {pr365 ? (pr365 * 100).toFixed(0) : '-'}</span>
                    </td>
                    <td className="text-right py-3 px-4">
                      {(winner as any).robustness_score != null ? (
                        <span className={`font-mono text-xs ${
                          (winner as any).robustness_score >= 0.7 ? 'text-green-400' :
                          (winner as any).robustness_score >= 0.4 ? 'text-yellow-400' :
                          'text-red-400'
                        }`}>
                          {((winner as any).robustness_score * 100).toFixed(0)}%
                        </span>
                      ) : (
                        <span className="text-ralph-muted text-xs">-</span>
                      )}
                    </td>
                    <td className="text-right py-3 px-4 text-ralph-muted text-xs">
                      {new Date(winner.created_at).toLocaleDateString()}
                    </td>
                    <td className="text-right py-3 px-4">
                      <div className="flex justify-end space-x-2">
                        <RefineButton 
                          id={winner.id} 
                          status={(winner as any).refinement_status}
                          onRefine={handleRefine}
                        />
                        <DownloadButton type="csv" id={winner.id} runId={winner.run_id} />
                        <DownloadButton type="cs" id={winner.id} />
                        <DownloadButton type="md" id={winner.id} />
                      </div>
                    </td>
                  </tr>
                );
              })
            ) : (
              <tr>
                <td colSpan={8} className="py-12 text-center text-ralph-muted">
                  No winners yet. Keep searching!
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
