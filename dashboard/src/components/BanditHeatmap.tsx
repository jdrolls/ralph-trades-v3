'use client';

import { useMemo } from 'react';

interface BanditWeight {
  strategy_type_id: string;
  instrument_id: string;
  alpha: number;
  beta: number;
  total_trials: number;
  total_wins: number;
  win_rate: number | string; // API may return as string
  regime_name?: string;
}

interface BanditHeatmapProps {
  data: BanditWeight[];
  colorScale?: 'winRate' | 'confidence';
  onCellClick?: (strategy: string, instrument: string) => void;
}

function getWinRateColor(winRate: number | string): string {
  // winRate is 0-100, may come as string from API
  const rate = typeof winRate === 'string' ? parseFloat(winRate) : winRate;
  if (rate >= 60) return 'bg-green-600';
  if (rate >= 40) return 'bg-green-800';
  if (rate >= 25) return 'bg-yellow-700';
  if (rate >= 10) return 'bg-orange-800';
  return 'bg-red-900';
}

function getConfidenceColor(alpha: number, beta: number): string {
  const total = alpha + beta;
  if (total >= 50) return 'bg-purple-600';
  if (total >= 20) return 'bg-purple-700';
  if (total >= 10) return 'bg-purple-800';
  return 'bg-purple-900';
}

export default function BanditHeatmap({
  data,
  colorScale = 'winRate',
  onCellClick,
}: BanditHeatmapProps) {
  const { strategies, instruments, matrix } = useMemo(() => {
    const stratSet = new Set<string>();
    const instSet = new Set<string>();
    const matrixMap = new Map<string, BanditWeight>();

    data.forEach((item) => {
      stratSet.add(item.strategy_type_id);
      instSet.add(item.instrument_id);
      matrixMap.set(`${item.strategy_type_id}-${item.instrument_id}`, item);
    });

    return {
      strategies: Array.from(stratSet).sort(),
      instruments: Array.from(instSet).sort((a, b) => {
        // Sort by common instruments first
        const priority = ['ES.v.0', 'NQ.v.0', 'GC.v.0', 'CL.v.0'];
        const aIdx = priority.indexOf(a);
        const bIdx = priority.indexOf(b);
        if (aIdx !== -1 && bIdx !== -1) return aIdx - bIdx;
        if (aIdx !== -1) return -1;
        if (bIdx !== -1) return 1;
        return a.localeCompare(b);
      }),
      matrix: matrixMap,
    };
  }, [data]);

  if (strategies.length === 0 || instruments.length === 0) {
    return (
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-8 text-center text-ralph-muted">
        No bandit data available
      </div>
    );
  }

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4 overflow-x-auto">
      <div className="flex items-center justify-between mb-4">
        <h3 className="text-sm font-semibold text-ralph-text">Thompson Sampler Weights</h3>
        <div className="flex items-center gap-4 text-xs text-ralph-muted">
          <span className="flex items-center gap-1">
            <div className="w-3 h-3 rounded bg-red-900" /> Low
          </span>
          <span className="flex items-center gap-1">
            <div className="w-3 h-3 rounded bg-yellow-700" /> Med
          </span>
          <span className="flex items-center gap-1">
            <div className="w-3 h-3 rounded bg-green-600" /> High
          </span>
        </div>
      </div>

      <table className="w-full text-xs">
        <thead>
          <tr>
            <th className="px-2 py-2 text-left text-ralph-muted font-normal">Strategy</th>
            {instruments.map((inst) => (
              <th
                key={inst}
                className="px-2 py-2 text-center text-ralph-muted font-normal"
                title={inst}
              >
                {inst.replace('.v.0', '')}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {strategies.map((strat) => (
            <tr key={strat}>
              <td className="px-2 py-2 text-ralph-text font-medium whitespace-nowrap">
                {strat}
              </td>
              {instruments.map((inst) => {
                const cell = matrix.get(`${strat}-${inst}`);
                if (!cell) {
                  return (
                    <td key={inst} className="px-1 py-1">
                      <div className="w-full h-8 bg-gray-900 rounded flex items-center justify-center text-gray-700">
                        -
                      </div>
                    </td>
                  );
                }

                const colorClass =
                  colorScale === 'winRate'
                    ? getWinRateColor(cell.win_rate)
                    : getConfidenceColor(cell.alpha, cell.beta);

                const winRateNum = typeof cell.win_rate === 'string' ? parseFloat(cell.win_rate) : cell.win_rate;

                return (
                  <td key={inst} className="px-1 py-1">
                    <div
                      className={`w-full h-8 ${colorClass} rounded flex items-center justify-center text-white font-mono cursor-pointer hover:ring-2 hover:ring-ralph-accent transition-all`}
                      title={`${strat} on ${inst}\nWin Rate: ${winRateNum.toFixed(1)}%\nTrials: ${cell.total_trials}\nWins: ${cell.total_wins}\nα: ${cell.alpha.toFixed(1)}, β: ${cell.beta.toFixed(1)}`}
                      onClick={() => onCellClick?.(strat, inst)}
                    >
                      {winRateNum.toFixed(0)}%
                    </div>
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
