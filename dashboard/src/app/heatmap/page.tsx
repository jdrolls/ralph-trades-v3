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

export default function HeatmapPage() {
  const [heatmap, setHeatmap] = useState<HeatmapCell[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    async function loadHeatmap() {
      try {
        const data = await api.heatmap();
        setHeatmap(data);
      } catch (error) {
        console.error('Failed to load heatmap:', error);
      } finally {
        setLoading(false);
      }
    }
    loadHeatmap();
    
    const interval = setInterval(loadHeatmap, 30000);
    return () => clearInterval(interval);
  }, []);

  if (loading) {
    return <div className="text-ralph-muted">Loading heatmap...</div>;
  }

  const strategies = [...new Set(heatmap.map(h => h.strategy_type_id))];
  const instruments = [...new Set(heatmap.map(h => h.instrument_id))];
  
  const matrix: Record<string, Record<string, HeatmapCell>> = {};
  heatmap.forEach(cell => {
    if (!matrix[cell.strategy_type_id]) {
      matrix[cell.strategy_type_id] = {};
    }
    matrix[cell.strategy_type_id][cell.instrument_id] = cell;
  });

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-ralph-text">Strategy × Instrument Heatmap</h1>
        <p className="text-ralph-muted mt-1">Win rates across all combinations</p>
      </div>

      <div className="bg-ralph-card border border-ralph-border rounded-lg p-6 overflow-x-auto">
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
                          <div className="absolute hidden group-hover:block z-10 bg-ralph-bg border border-ralph-border rounded p-2 text-xs whitespace-nowrap -top-20 left-1/2 transform -translate-x-1/2">
                            <div>Runs: {cell.total_runs}</div>
                            <div>Wins: {cell.wins}</div>
                            <div>Best Sharpe: {cell.best_sharpe?.toFixed(2) || 'N/A'}</div>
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
        
        <div className="flex items-center justify-center space-x-6 mt-6 text-xs text-ralph-muted">
          <span className="flex items-center">
            <span className="w-4 h-4 bg-ralph-success/30 rounded mr-2"></span>
            &gt;50% win rate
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
    </div>
  );
}
