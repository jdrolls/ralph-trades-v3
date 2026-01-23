'use client';

import { useEffect, useState } from 'react';
import { api, HeatmapCell } from '@/lib/api';

function WinRateCell({ rate }: { rate: number | null | undefined }) {
  const numRate = rate || 0;
  let bgColor = 'bg-gray-800';
  let textColor = 'text-ralph-muted';
  
  if (numRate >= 50) {
    bgColor = 'bg-ralph-success/30';
    textColor = 'text-ralph-success';
  } else if (numRate >= 25) {
    bgColor = 'bg-ralph-warning/30';
    textColor = 'text-ralph-warning';
  } else if (numRate > 0) {
    bgColor = 'bg-ralph-error/30';
    textColor = 'text-ralph-error';
  }
  
  return (
    <div className={`${bgColor} ${textColor} px-3 py-2 rounded text-center text-sm font-mono`}>
      {numRate > 0 ? `${numRate.toFixed(1)}%` : '-'}
    </div>
  );
}

function HeatmapTable({ title, data, color }: { title: string, data: HeatmapCell[], color: string }) {
  if (data.length === 0) return null;

  const strategies = Array.from(new Set(data.map(h => h.strategy_type_id))).sort();
  const instruments = Array.from(new Set(data.map(h => h.instrument_id))).sort();
  
  const matrix: Record<string, Record<string, HeatmapCell>> = {};
  data.forEach(cell => {
    if (!matrix[cell.strategy_type_id]) {
      matrix[cell.strategy_type_id] = {};
    }
    matrix[cell.strategy_type_id][cell.instrument_id] = cell;
  });

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-6 overflow-x-auto">
      <h2 className={`text-xl font-bold mb-4 ${color}`}>{title}</h2>
      <table className="w-full">
        <thead>
          <tr>
            <th className="text-left text-ralph-muted pb-4 pr-6"></th>
            {instruments.map(inst => (
              <th key={inst} className="text-center text-ralph-muted pb-4 px-2">
                {inst.replace('.v.0', '')}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {strategies.map(strat => (
            <tr key={strat}>
              <td className="text-ralph-text font-mono pr-6 py-2">{strat}</td>
              {instruments.map(inst => {
                const cell = matrix[strat]?.[inst];
                return (
                  <td key={inst} className="px-2 py-2">
                    {cell ? (
                      <div className="group relative">
                        <WinRateCell rate={cell.win_rate} />
                        <div className="absolute hidden group-hover:block z-10 bg-ralph-bg border border-ralph-border rounded p-2 text-xs whitespace-nowrap -top-20 left-1/2 transform -translate-x-1/2 shadow-xl">
                          <div>Runs: {cell.total_runs}</div>
                          <div>Wins (&gt;50% PR): {cell.wins}</div>
                          <div>Best PR: {cell.best_sharpe ? cell.best_sharpe.toFixed(1) : 0}%</div>
                          <div>Avg PR: {cell.avg_sharpe ? cell.avg_sharpe.toFixed(1) : 0}%</div>
                        </div>
                      </div>
                    ) : (
                      <WinRateCell rate={0} />
                    )}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function HeatmapPage() {
  const [phase1, setPhase1] = useState<HeatmapCell[]>([]);
  const [phase2, setPhase2] = useState<HeatmapCell[]>([]);
  const [phase3, setPhase3] = useState<HeatmapCell[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    async function loadHeatmaps() {
      try {
        const results = await Promise.allSettled([
          api.heatmapPhase1(),
          api.heatmapPhase2(),
          api.heatmapPhase3()
        ]);
        
        if (results[0].status === 'fulfilled') setPhase1(results[0].value);
        if (results[1].status === 'fulfilled') setPhase2(results[1].value);
        if (results[2].status === 'fulfilled') setPhase3(results[2].value);
        
      } catch (error) {
        console.error('Failed to load heatmaps:', error);
      } finally {
        setLoading(false);
      }
    }
    loadHeatmaps();
    
    const interval = setInterval(loadHeatmaps, 60000);
    return () => clearInterval(interval);
  }, []);

  if (loading) {
    return <div className="text-ralph-muted">Loading heatmaps...</div>;
  }

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-bold text-ralph-text">Apex Performance Heatmaps</h1>
        <p className="text-ralph-muted mt-1">Win rates (&gt;50% Pass Rate) by Phase</p>
      </div>

      <HeatmapTable title="Phase 1: Evaluation (7 Days)" data={phase1} color="text-blue-400" />
      <HeatmapTable title="Phase 2: Consistency (14 Days)" data={phase2} color="text-green-400" />
      <HeatmapTable title="Phase 3: Funding (30 Days)" data={phase3} color="text-purple-400" />
      
      <div className="flex items-center justify-center space-x-6 mt-6 text-xs text-ralph-muted">
          <span className="flex items-center">
            <span className="w-4 h-4 bg-ralph-success/30 rounded mr-2"></span>
            &gt;50% success
          </span>
          <span className="flex items-center">
            <span className="w-4 h-4 bg-ralph-warning/30 rounded mr-2"></span>
            25-50%
          </span>
          <span className="flex items-center">
            <span className="w-4 h-4 bg-ralph-error/30 rounded mr-2"></span>
            &lt;25%
          </span>
          <span className="flex items-center">
            <span className="w-4 h-4 bg-gray-800 rounded mr-2"></span>
            No data
          </span>
      </div>
    </div>
  );
}
