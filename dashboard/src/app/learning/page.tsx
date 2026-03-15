'use client';

import { useEffect, useState, useCallback } from 'react';
import { api, BanditWeight, RegimePerformance } from '@/lib/api';
import BanditHeatmap from '@/components/BanditHeatmap';
import ScoreHistogram from '@/components/ScoreHistogram';

// V3.4.5: Enhanced score distribution types
interface ScoreDistributionData {
  distribution: Array<{ bucket: number; count: number; percentage: number }>;
  metadata: { total_count: number; avg_score: number; median_score: number; period: string };
}

type BanditMode = 'eval' | 'pa';

export default function LearningPage() {
  const [evalBandits, setEvalBandits] = useState<BanditWeight[]>([]);
  const [paBandits, setPaBandits] = useState<BanditWeight[]>([]);
  const [banditMode, setBanditMode] = useState<BanditMode>('eval');
  const [regimePerformance, setRegimePerformance] = useState<RegimePerformance[]>([]);
  const [scoreData, setScoreData] = useState<ScoreDistributionData | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    loadData();
  }, []);

  async function loadData() {
    setLoading(true);
    try {
      const [evalData, paData, regimeData, distData] = await Promise.all([
        api.bandits('eval'),
        api.bandits('pa'),
        api.regimePerformance(),
        api.scoreDistribution(),
      ]);
      setEvalBandits(evalData);
      setPaBandits(paData);
      setRegimePerformance(regimeData);
      setScoreData(distData);
    } catch (error) {
      console.error('Failed to load learning data:', error);
    } finally {
      setLoading(false);
    }
  }

  // V3.4.5: Handle period change from histogram
  const handlePeriodChange = useCallback(async (period: string) => {
    try {
      const distData = await api.scoreDistribution(period as '7d' | '30d' | '90d' | 'all');
      setScoreData(distData);
    } catch (error) {
      console.error('Failed to load score distribution:', error);
    }
  }, []);

  // Group regime performance by strategy
  const strategyRegimeMap = regimePerformance.reduce((acc, item) => {
    if (!acc[item.strategy_type_id]) {
      acc[item.strategy_type_id] = [];
    }
    acc[item.strategy_type_id].push(item);
    return acc;
  }, {} as Record<string, RegimePerformance[]>);

  const currentBandits = banditMode === 'eval' ? evalBandits : paBandits;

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

      {/* Score Distribution - V3.4.5 Enhanced */}
      <ScoreHistogram
        data={scoreData?.distribution || []}
        metadata={scoreData?.metadata ? {
          median_score: scoreData.metadata.median_score,
          avg_30d: scoreData.metadata.avg_score,
          avg_all_time: scoreData.metadata.avg_score,
          improvement_pct: 0,
          period: scoreData.metadata.period
        } : undefined}
        title="V5.1 Score Distribution"
        height={250}
        showPercentage={true}
        showTimeFilter={true}
        showMedian={true}
        showImprovement={false}
        onPeriodChange={handlePeriodChange}
      />

      {/* V5.1: Mode tabs for bandit heatmap */}
      <div>
        <div className="flex items-center gap-2 mb-2">
          <button
            onClick={() => setBanditMode('eval')}
            className={`px-3 py-1.5 text-xs font-medium rounded transition-colors ${
              banditMode === 'eval'
                ? 'bg-blue-600 text-white'
                : 'bg-ralph-border text-ralph-muted hover:text-ralph-text'
            }`}
          >
            Eval Bandits ({evalBandits.length} arms)
          </button>
          <button
            onClick={() => setBanditMode('pa')}
            className={`px-3 py-1.5 text-xs font-medium rounded transition-colors ${
              banditMode === 'pa'
                ? 'bg-green-600 text-white'
                : 'bg-ralph-border text-ralph-muted hover:text-ralph-text'
            }`}
          >
            PA Bandits ({paBandits.length} arms)
          </button>
        </div>
        <BanditHeatmap data={currentBandits} colorScale="winRate" />
      </div>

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
        <div className="grid grid-cols-1 md:grid-cols-4 gap-4">
          <div className="bg-ralph-bg rounded-lg p-4 text-center">
            <div className="text-3xl font-bold text-blue-400">
              {evalBandits.length}
            </div>
            <div className="text-xs text-ralph-muted mt-1">Eval Bandit Arms</div>
          </div>
          <div className="bg-ralph-bg rounded-lg p-4 text-center">
            <div className="text-3xl font-bold text-green-400">
              {paBandits.length}
            </div>
            <div className="text-xs text-ralph-muted mt-1">PA Bandit Arms</div>
          </div>
          <div className="bg-ralph-bg rounded-lg p-4 text-center">
            <div className="text-3xl font-bold text-yellow-400">
              {[...evalBandits, ...paBandits].filter(b => {
                const rate = typeof b.win_rate === 'string' ? parseFloat(b.win_rate) : b.win_rate;
                return rate > 30;
              }).length}
            </div>
            <div className="text-xs text-ralph-muted mt-1">Profitable Arms (&gt;30%)</div>
          </div>
          <div className="bg-ralph-bg rounded-lg p-4 text-center">
            <div className="text-3xl font-bold text-purple-400">
              {Math.max(...[...evalBandits, ...paBandits].map(b => b.total_trials), 0)}
            </div>
            <div className="text-xs text-ralph-muted mt-1">Max Trials on Single Arm</div>
          </div>
        </div>
      </div>
    </div>
  );
}
