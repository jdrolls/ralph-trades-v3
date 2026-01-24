'use client';

import { useEffect, useState } from 'react';
import { api, BanditWeight, RegimePerformance } from '@/lib/api';
import BanditHeatmap from '@/components/BanditHeatmap';
import ScoreHistogram from '@/components/ScoreHistogram';

export default function LearningPage() {
  const [bandits, setBandits] = useState<BanditWeight[]>([]);
  const [regimePerformance, setRegimePerformance] = useState<RegimePerformance[]>([]);
  const [scoreDistribution, setScoreDistribution] = useState<Array<{ bucket: number; count: number }>>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    loadData();
  }, []);

  async function loadData() {
    setLoading(true);
    try {
      const [banditData, regimeData, scoreData] = await Promise.all([
        api.bandits(),
        api.regimePerformance(),
        api.scoreDistribution(),
      ]);
      setBandits(banditData);
      setRegimePerformance(regimeData);
      setScoreDistribution(scoreData);
    } catch (error) {
      console.error('Failed to load learning data:', error);
    } finally {
      setLoading(false);
    }
  }

  // Group regime performance by strategy
  const strategyRegimeMap = regimePerformance.reduce((acc, item) => {
    if (!acc[item.strategy_type_id]) {
      acc[item.strategy_type_id] = [];
    }
    acc[item.strategy_type_id].push(item);
    return acc;
  }, {} as Record<string, RegimePerformance[]>);

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="flex items-center gap-2 text-ralph-muted">
          <div className="w-4 h-4 border-2 border-ralph-accent border-t-transparent rounded-full animate-spin" />
          Loading learning data...
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-bold text-ralph-text">Learning Observatory</h1>
        <p className="text-ralph-muted mt-1">
          What has the Bayesian system learned about strategies and markets?
        </p>
      </div>

      {/* Score Distribution */}
      <ScoreHistogram
        data={scoreDistribution}
        title="Optimization Score Distribution"
        height={250}
      />

      {/* Bandit Heatmap */}
      <BanditHeatmap data={bandits} colorScale="winRate" />

      {/* Regime Performance by Strategy */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
        <h3 className="text-sm font-semibold text-ralph-text mb-4">
          Strategy Performance by Market Regime
        </h3>
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          {Object.entries(strategyRegimeMap).map(([strategy, regimes]) => (
            <div key={strategy} className="bg-ralph-bg rounded-lg p-4">
              <h4 className="text-sm font-medium text-ralph-text mb-3">{strategy}</h4>
              <div className="space-y-2">
                {regimes.map((regime) => (
                  <div key={regime.regime_id} className="flex items-center justify-between">
                    <span className="text-xs text-ralph-muted">{regime.regime_name || `Regime ${regime.regime_id}`}</span>
                    <div className="flex items-center gap-2">
                      <div className="w-24 h-2 bg-gray-800 rounded-full overflow-hidden">
                        <div
                          className="h-full bg-ralph-accent transition-all"
                          style={{ width: `${Math.min(typeof regime.win_rate === 'string' ? parseFloat(regime.win_rate) : (regime.win_rate || 0), 100)}%` }}
                        />
                      </div>
                      <span className="text-xs font-mono text-ralph-text w-12 text-right">
                        {(typeof regime.win_rate === 'string' ? parseFloat(regime.win_rate) : regime.win_rate)?.toFixed(1) || 0}%
                      </span>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* Learning Insights Summary */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
        <h3 className="text-sm font-semibold text-ralph-text mb-4">Learning Insights</h3>
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          <div className="bg-ralph-bg rounded-lg p-4 text-center">
            <div className="text-3xl font-bold text-ralph-accent">
              {bandits.length}
            </div>
            <div className="text-xs text-ralph-muted mt-1">Active Bandit Arms</div>
          </div>
          <div className="bg-ralph-bg rounded-lg p-4 text-center">
            <div className="text-3xl font-bold text-green-400">
              {bandits.filter(b => {
                const rate = typeof b.win_rate === 'string' ? parseFloat(b.win_rate) : b.win_rate;
                return rate > 30;
              }).length}
            </div>
            <div className="text-xs text-ralph-muted mt-1">Profitable Combinations (&gt;30% win rate)</div>
          </div>
          <div className="bg-ralph-bg rounded-lg p-4 text-center">
            <div className="text-3xl font-bold text-purple-400">
              {Math.max(...bandits.map(b => b.total_trials), 0)}
            </div>
            <div className="text-xs text-ralph-muted mt-1">Max Trials on Single Arm</div>
          </div>
        </div>
      </div>
    </div>
  );
}
