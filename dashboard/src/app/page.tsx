'use client';

import { useEffect, useState } from 'react';
import { api, Stats, Winner, HeatmapCell } from '@/lib/api';

function StatCard({ label, value, subValue }: { label: string; value: string | number; subValue?: string }) {
  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <div className="text-ralph-muted text-xs uppercase tracking-wide">{label}</div>
      <div className="text-2xl font-bold text-ralph-text mt-1">{value}</div>
      {subValue && <div className="text-ralph-muted text-sm mt-1">{subValue}</div>}
    </div>
  );
}

function WinRateCell({ rate }: { rate: number }) {
  let bgColor = 'bg-gray-800';
  if (rate >= 50) bgColor = 'bg-ralph-success/30';
  else if (rate >= 25) bgColor = 'bg-ralph-warning/30';
  else if (rate > 0) bgColor = 'bg-ralph-error/30';
  
  return (
    <div className={`${bgColor} px-2 py-1 rounded text-center text-xs`}>
      {rate > 0 ? `${rate}%` : '-'}
    </div>
  );
}

export default function Dashboard() {
  const [stats, setStats] = useState<Stats | null>(null);
  const [winners, setWinners] = useState<Winner[]>([]);
  const [heatmap, setHeatmap] = useState<HeatmapCell[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    async function loadData() {
      try {
        const results = await Promise.allSettled([
          api.stats(),
          api.winners(),
          api.heatmap(),
        ]);
        
        // Handle stats
        if (results[0].status === 'fulfilled') {
          setStats(results[0].value);
        } else {
          console.error('Failed to load stats:', results[0].reason);
        }
        
        // Handle winners
        if (results[1].status === 'fulfilled') {
          setWinners(results[1].value.slice(0, 5));
        } else {
          console.error('Failed to load winners:', results[1].reason);
        }
        
        // Handle heatmap
        if (results[2].status === 'fulfilled') {
          setHeatmap(results[2].value);
        } else {
          console.error('Failed to load heatmap:', results[2].reason);
        }
      } catch (error) {
        console.error('Failed to load data:', error);
      } finally {
        setLoading(false);
      }
    }
    loadData();
    
    // Refresh every 30 seconds
    const interval = setInterval(loadData, 30000);
    return () => clearInterval(interval);
  }, []);

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="text-ralph-muted">Loading...</div>
      </div>
    );
  }

  // Build heatmap matrix
  const strategies = Array.from(new Set(heatmap.map(h => h.strategy_type_id)));
  const instruments = Array.from(new Set(heatmap.map(h => h.instrument_id)));
  const heatmapMatrix: Record<string, Record<string, number>> = {};
  
  heatmap.forEach(cell => {
    if (!heatmapMatrix[cell.strategy_type_id]) {
      heatmapMatrix[cell.strategy_type_id] = {};
    }
    heatmapMatrix[cell.strategy_type_id][cell.instrument_id] = cell.win_rate;
  });

  return (
    <div className="space-y-8">
      {/* Header with Ralph */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-ralph-text">Ralph Trades Dashboard</h1>
          <p className="text-ralph-muted mt-1">Self-Learning Strategy Discovery Engine with Apex Trader Funding Integration</p>
        </div>
        <img src="/ralph-trading.png" alt="Ralph Trading" className="h-24 w-24 object-contain" />
      </div>

      {/* Stats Grid */}
      <div className="grid grid-cols-2 md:grid-cols-5 gap-4">
        <StatCard 
          label="Total Runs" 
          value={stats?.total_runs.toLocaleString() || 0}
          subValue={`+${stats?.runs_today || 0} today`}
        />
        <StatCard 
          label="Apex Phase 1 PR" 
          value={stats?.apex_phase1_pass_rate ? `${(stats.apex_phase1_pass_rate * 100).toFixed(1)}%` : 'N/A'}
          subValue="90-day pass rate"
        />
        <StatCard 
          label="Apex Phase 2 PR" 
          value={stats?.apex_phase2_pass_rate ? `${(stats.apex_phase2_pass_rate * 100).toFixed(1)}%` : 'N/A'}
          subValue="90-day pass rate"
        />
        <StatCard 
          label="Apex Phase 3 PR" 
          value={stats?.apex_phase3_pass_rate ? `${(stats.apex_phase3_pass_rate * 100).toFixed(1)}%` : 'N/A'}
          subValue="365-day pass rate"
        />
        <StatCard 
          label="Apex Winners" 
          value={stats?.apex_winners || 0}
          subValue={`${stats?.total_winners || 0} total winners`}
        />
      </div>

      {/* Main Content */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-8">
        {/* Heatmap */}
        <div className="lg:col-span-2 bg-ralph-card border border-ralph-border rounded-lg p-4">
          <h2 className="text-lg font-semibold text-ralph-text mb-4">Strategy x Instrument</h2>
          
          {heatmap.length > 0 ? (
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr>
                    <th className="text-left text-ralph-muted pb-2"></th>
                    {instruments.map(inst => (
                      <th key={inst} className="text-center text-ralph-muted pb-2 px-1">
                        {inst.replace('.v.0', '')}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {strategies.map(strat => (
                    <tr key={strat}>
                      <td className="text-ralph-muted pr-4 py-1">{strat}</td>
                      {instruments.map(inst => (
                        <td key={inst} className="px-1 py-1">
                          <WinRateCell rate={heatmapMatrix[strat]?.[inst] || 0} />
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="text-ralph-muted text-center py-8">
              No heatmap data yet. Run some backtests first.
            </div>
          )}
          
          <div className="flex items-center justify-center space-x-4 mt-4 text-xs text-ralph-muted">
            <span className="flex items-center">
              <span className="w-3 h-3 bg-ralph-success/30 rounded mr-1"></span>
              &gt;50%
            </span>
            <span className="flex items-center">
              <span className="w-3 h-3 bg-ralph-warning/30 rounded mr-1"></span>
              25-50%
            </span>
            <span className="flex items-center">
              <span className="w-3 h-3 bg-ralph-error/30 rounded mr-1"></span>
              &lt;25%
            </span>
            <span className="flex items-center">
              <span className="w-3 h-3 bg-gray-800 rounded mr-1"></span>
              No data
            </span>
          </div>
        </div>

        {/* Recent Winners */}
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
          <h2 className="text-lg font-semibold text-ralph-text mb-4">Recent Winners</h2>
          
          {winners.length > 0 ? (
            <div className="space-y-3">
              {winners.map(winner => (
                <div key={winner.id} className="border border-ralph-border rounded p-3">
                  <div className="flex justify-between items-start">
                    <div>
                      <span className="text-ralph-text font-medium">
                        {winner.strategy_type_id}
                      </span>
                      <span className="text-ralph-muted ml-2">
                        {winner.instrument_id.replace('.v.0', '')}
                      </span>
                    </div>
                    <span className={`text-xs px-2 py-0.5 rounded ${
                      winner.status === 'deployed' ? 'bg-ralph-success/20 text-ralph-success' :
                      winner.status === 'validated' ? 'bg-ralph-accent/20 text-ralph-accent' :
                      'bg-ralph-muted/20 text-ralph-muted'
                    }`}>
                      {winner.status}
                    </span>
                  </div>
                  <div className="mt-2 space-y-1 text-xs">
                    <div className="flex justify-between">
                      <span className="text-ralph-muted">Sharpe:</span>
                      <span className="text-ralph-text">{winner.sharpe_ratio.toFixed(2)}</span>
                    </div>
                    {winner.apex_phase && winner.apex_pass_rate && (
                      <>
                        <div className="flex justify-between">
                          <span className="text-ralph-muted">Apex Phase {winner.apex_phase}:</span>
                          <span className="text-ralph-accent font-semibold">{(winner.apex_pass_rate * 100).toFixed(1)}% PR</span>
                        </div>
                        <div className="flex justify-between">
                          <span className="text-ralph-muted">Contracts:</span>
                          <span className="text-ralph-text">{winner.apex_contracts?.toFixed(1)}</span>
                        </div>
                        <div className="flex justify-between">
                          <span className="text-ralph-muted">Avg Days:</span>
                          <span className="text-ralph-text">{winner.apex_avg_days?.toFixed(0)}</span>
                        </div>
                      </>
                    )}
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="text-ralph-muted text-center py-8">
              No winners yet. Keep searching!
            </div>
          )}
          
          <a href="/winners" className="block text-center text-ralph-accent text-sm mt-4 hover:underline">
            View all winners →
          </a>
        </div>
      </div>
    </div>
  );
}
