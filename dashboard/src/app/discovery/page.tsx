'use client';

import { useEffect, useState, useCallback } from 'react';
import Link from 'next/link';
import { api, EnhancedStats, ActivityItem } from '@/lib/api';
import ScoreHistogram from '@/components/ScoreHistogram';
import { PhaseIndicatorsCompact } from '@/components/PhaseIndicators';

function StatCard({ label, value, subValue }: { label: string; value: string | number; subValue?: string }) {
  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <div className="text-ralph-muted text-xs uppercase tracking-wide">{label}</div>
      <div className="text-2xl font-bold text-ralph-text mt-1">{value}</div>
      {subValue && <div className="text-ralph-muted text-sm mt-1">{subValue}</div>}
    </div>
  );
}

function TierCard({ label, count, total, tone, hint }: {
  label: string;
  count: number;
  total: number;
  tone: 'critical' | 'degraded' | 'passing' | 'strong' | 'stale';
  hint: string;
}) {
  const toneStyles = {
    critical: { value: 'text-red-400', accent: 'bg-red-500/40', border: 'border-red-500/20' },
    degraded: { value: 'text-orange-400', accent: 'bg-orange-500/40', border: 'border-orange-500/20' },
    passing: { value: 'text-yellow-400', accent: 'bg-yellow-500/40', border: 'border-yellow-500/20' },
    strong: { value: 'text-green-400', accent: 'bg-green-500/40', border: 'border-green-500/20' },
    stale: { value: 'text-gray-400', accent: 'bg-gray-500/40', border: 'border-gray-500/20' },
  }[tone];
  const pct = total > 0 ? (count / total) * 100 : 0;

  return (
    <div className={`bg-ralph-card border ${toneStyles.border} rounded-lg p-4`}>
      <div className="flex items-center justify-between">
        <div className="text-ralph-muted text-xs uppercase tracking-wide">{label}</div>
        <span className={`text-xs font-mono ${toneStyles.value}`}>{pct.toFixed(1)}%</span>
      </div>
      <div className={`text-2xl font-bold font-mono mt-1 ${toneStyles.value}`}>{count.toLocaleString()}</div>
      <div className="text-ralph-muted text-xs mt-1">{hint}</div>
      <div className="mt-2 h-1 bg-gray-800 rounded-full overflow-hidden">
        <div className={`h-full ${toneStyles.accent}`} style={{ width: `${Math.min(pct, 100)}%` }} />
      </div>
    </div>
  );
}

export default function Overview() {
  const [stats, setStats] = useState<EnhancedStats | null>(null);
  const [activity, setActivity] = useState<ActivityItem[]>([]);
  const [engineStatus, setEngineStatus] = useState<{ running: boolean; current_task?: string }>({ running: false });
  const [loading, setLoading] = useState(true);
  const [histogramPeriod, setHistogramPeriod] = useState<'7d' | '30d' | '90d' | 'all'>('30d');
  const [histogramMode, setHistogramMode] = useState<'eval' | 'pa'>('eval');

  const applyDistribution = useCallback((
    previous: EnhancedStats,
    result: Awaited<ReturnType<typeof api.scoreDistribution>>,
  ): EnhancedStats => ({
    ...previous,
    score_distribution: result.distribution,
    score_metadata: {
      median_score: result.metadata.median_score,
      avg_30d: result.metadata.avg_score,
      avg_all_time: previous.score_metadata?.avg_all_time || result.metadata.avg_score,
      improvement_pct: previous.score_metadata?.improvement_pct || 0,
      period: result.metadata.period,
      mode: result.metadata.mode,
      score_units: result.metadata.score_units,
      metric_version: result.metadata.metric_version,
      bin_width: result.metadata.bin_width,
      max_bucket: result.metadata.max_bucket,
    },
  }), []);

  const fetchDistribution = useCallback(async (
    period: '7d' | '30d' | '90d' | 'all',
    mode: 'eval' | 'pa',
  ) => {
    try {
      const result = await api.scoreDistribution(period, mode);
      setStats((previous) => previous ? applyDistribution(previous, result) : null);
    } catch (error) {
      console.error('Failed to fetch distribution:', error);
    }
  }, [applyDistribution]);

  const handlePeriodChange = useCallback((period: string) => {
    const selectedPeriod = period as '7d' | '30d' | '90d' | 'all';
    setHistogramPeriod(selectedPeriod);
    fetchDistribution(selectedPeriod, histogramMode);
  }, [fetchDistribution, histogramMode]);

  const handleModeChange = useCallback((mode: 'eval' | 'pa') => {
    setHistogramMode(mode);
    fetchDistribution(histogramPeriod, mode);
  }, [fetchDistribution, histogramPeriod]);

  useEffect(() => {
    async function loadData() {
      try {
        const results = await Promise.allSettled([
          api.statsEnhanced(),
          api.activity(10),
          fetch('/api/engine/status').then((response) => response.json()),
          api.scoreDistribution(histogramPeriod, histogramMode),
        ]);
        if (results[0].status === 'fulfilled') {
          const enhancedStats = results[0].value;
          if (results[3].status === 'fulfilled') {
            setStats(applyDistribution(enhancedStats, results[3].value));
          } else {
            setStats(enhancedStats);
          }
        }
        if (results[1].status === 'fulfilled') setActivity(results[1].value);
        if (results[2].status === 'fulfilled') setEngineStatus(results[2].value);
      } catch (error) {
        console.error('Failed to load data:', error);
      } finally {
        setLoading(false);
      }
    }
    loadData();
    const interval = setInterval(loadData, 5000);
    return () => clearInterval(interval);
  }, [histogramPeriod, histogramMode, applyDistribution]);

  if (loading) {
    return <div className="flex items-center justify-center h-64"><div className="text-ralph-muted">Loading...</div></div>;
  }

  return (
    <div className="space-y-8">
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold text-ralph-text">Overview</h1>
          <p className="text-ralph-muted mt-1">Real-time Strategy Discovery &amp; Validation</p>
        </div>
        <span className={`flex items-center gap-2 px-3 py-1.5 rounded-full text-sm ${engineStatus.running ? 'bg-green-900/30 text-green-400' : 'bg-gray-800 text-gray-400'}`}>
          <span className={`w-2 h-2 rounded-full ${engineStatus.running ? 'bg-green-400 animate-pulse' : 'bg-gray-500'}`} />
          {engineStatus.running ? 'Engine Running' : 'Engine Stopped'}
        </span>
      </div>

      <div className="grid grid-cols-2 md:grid-cols-5 gap-4">
        <StatCard label="Total Runs" value={parseInt(String(stats?.total_runs || 0)).toLocaleString()} subValue={engineStatus.running ? `+${stats?.runs_today || 0} today` : 'engine stopped'} />
        <StatCard label="Eval Pass Rate" value={stats?.apex_phase1_pass_rate ? `${(stats.apex_phase1_pass_rate * 100).toFixed(1)}%` : 'N/A'} subValue="Best Eval Score" />
        <StatCard label="PA Survival" value={stats?.apex_phase2_pass_rate ? `${(stats.apex_phase2_pass_rate * 100).toFixed(1)}%` : 'N/A'} subValue="Best Survival Rate" />
        <StatCard label="Payout Cycles" value={stats?.apex_phase3_pass_rate ? `${(stats.apex_phase3_pass_rate * 100).toFixed(1)}%` : 'N/A'} subValue="Best Payout Score" />
        <StatCard label="Winners Found" value={parseInt(String(stats?.apex_winners || 0)).toLocaleString()} subValue="Apex Validated" />
      </div>

      {stats?.score_tiers && (
        <div className="space-y-3">
          <div className="flex items-baseline justify-between">
            <h2 className="text-sm font-semibold text-ralph-text">Fresh Score Tiers<span className="ml-2 text-xs font-normal text-ralph-muted">Databento-era · {stats.score_tiers.total_active.toLocaleString()} active winners</span></h2>
            <span className="text-xs text-ralph-muted">{stats.score_tiers.stale.toLocaleString()} stale<span className="text-ralph-muted/60 ml-1">(pre-{new Date(stats.score_tiers.fresh_cutoff).toLocaleDateString()})</span></span>
          </div>
          <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
            <TierCard label="Critical" count={stats.score_tiers.critical} total={stats.score_tiers.total_active} tone="critical" hint="Score < 30" />
            <TierCard label="Degraded" count={stats.score_tiers.degraded} total={stats.score_tiers.total_active} tone="degraded" hint="Score 30 – 50" />
            <TierCard label="Passing" count={stats.score_tiers.passing} total={stats.score_tiers.total_active} tone="passing" hint="Score 50 – 70" />
            <TierCard label="Strong" count={stats.score_tiers.strong} total={stats.score_tiers.total_active} tone="strong" hint="Score ≥ 70" />
          </div>
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-8">
        <div className="lg:col-span-2">
          <ScoreHistogram
            data={stats?.score_distribution || []}
            metadata={{
              ...stats?.score_metadata,
              mode: histogramMode,
              score_units: histogramMode === 'eval' ? 'eval_score' : 'pa_extraction_ev',
              period: stats?.score_metadata?.period || histogramPeriod,
            }}
            title={histogramMode === 'eval' ? 'Eval Score Distribution' : 'PA Extraction EV Distribution'}
            height={280}
            showPercentage
            showTimeFilter
            showMedian
            showImprovement
            showModeFilter
            onPeriodChange={handlePeriodChange}
            onModeChange={handleModeChange}
          />
        </div>
        <div className="space-y-6">
          <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
            <div className="flex items-center justify-between mb-4"><h2 className="text-lg font-semibold text-ralph-text">Top Performers</h2><Link href="/leaderboard" className="text-xs text-ralph-accent hover:underline">View All →</Link></div>
            {stats?.top_performers && stats.top_performers.length > 0 ? (
              <div className="space-y-3">
                {stats.top_performers.map((performer, index) => (
                  <Link key={performer.id} href={`/explorer/${performer.id}`} className="flex items-center justify-between p-2 rounded hover:bg-ralph-bg transition-colors">
                    <div className="flex items-center gap-3"><span className="text-ralph-muted text-sm font-mono w-5">{index + 1}.</span><div><div className="text-sm font-medium text-ralph-text">{performer.strategy_type_id}</div><div className="text-xs text-ralph-muted">{performer.instrument_id.replace('.v.0', '')}</div></div></div>
                    <div className="flex items-center gap-2"><PhaseIndicatorsCompact phase1={performer.apex_phase >= 1} phase2={performer.apex_phase >= 2} phase3={performer.apex_phase >= 3} /><span className="text-sm font-mono text-ralph-accent font-bold">{performer.optimization_score?.toFixed(1)}</span></div>
                  </Link>
                ))}
              </div>
            ) : <div className="text-ralph-muted text-center py-4 text-sm">No winners yet</div>}
          </div>
          <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
            <h2 className="text-lg font-semibold text-ralph-text mb-4">Recent Activity</h2>
            <div className="space-y-2 max-h-64 overflow-y-auto">
              {activity.length > 0 ? activity.map((item) => (
                <div key={item.run_id} className="flex items-center justify-between py-2 border-b border-ralph-border/30 last:border-0">
                  <div className="flex items-center gap-2"><span className={`w-2 h-2 rounded-full ${item.passed ? 'bg-green-400' : 'bg-red-400'}`} /><span className="text-xs text-ralph-text">{item.strategy_type_id}</span><span className="text-xs text-ralph-muted">{item.instrument_id.replace('.v.0', '')}</span></div>
                  <span className={`text-xs font-mono ${item.passed ? 'text-green-400' : 'text-ralph-muted'}`}>{item.score?.toFixed(1) || '-'}</span>
                </div>
              )) : <div className="text-ralph-muted text-center py-4 text-sm">No recent activity</div>}
            </div>
          </div>
        </div>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        <Link href="/leaderboard" className="bg-ralph-card border border-ralph-border rounded-lg p-4 hover:border-ralph-accent/50 transition-colors group"><div className="text-lg font-semibold text-ralph-text group-hover:text-ralph-accent transition-colors">📊 Leaderboard</div><div className="text-sm text-ralph-muted mt-1">View all strategies ranked by score</div></Link>
        <Link href="/learning" className="bg-ralph-card border border-ralph-border rounded-lg p-4 hover:border-ralph-accent/50 transition-colors group"><div className="text-lg font-semibold text-ralph-text group-hover:text-ralph-accent transition-colors">🧠 Learning</div><div className="text-sm text-ralph-muted mt-1">Explore what the Bayesian system has learned</div></Link>
        <Link href="/explorer" className="bg-ralph-card border border-ralph-border rounded-lg p-4 hover:border-ralph-accent/50 transition-colors group"><div className="text-lg font-semibold text-ralph-text group-hover:text-ralph-accent transition-colors">🔍 Explorer</div><div className="text-sm text-ralph-muted mt-1">Deep dive into individual strategies</div></Link>
      </div>
    </div>
  );
}
