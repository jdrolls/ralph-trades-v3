'use client';

import { useState, useEffect } from 'react';
import { BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer, Cell, ReferenceLine } from 'recharts';

/**
 * V3.4.5 Enhanced Score Histogram
 *
 * Eval scores are 0–100 (plus any overflow buckets). PA extraction EV is
 * unbounded dollars — never clip or drop buckets above 100.
 */

interface ScoreDistributionItem {
  bucket: number;
  count: number;
  percentage?: number;
}

interface ScoreMetadata {
  median_score?: number;
  avg_30d?: number;
  avg_all_time?: number;
  improvement_pct?: number;
  period?: string;
  mode?: 'eval' | 'pa';
  score_units?: 'eval_score' | 'pa_extraction_ev';
  metric_version?: string | null;
  bin_width?: number;
  max_bucket?: number;
}

interface ScoreHistogramProps {
  data: ScoreDistributionItem[];
  metadata?: ScoreMetadata;
  currentScore?: number;
  height?: number;
  title?: string;
  showPercentage?: boolean;
  showTimeFilter?: boolean;
  showMedian?: boolean;
  showImprovement?: boolean;
  showModeFilter?: boolean;
  onPeriodChange?: (period: string) => void;
  onModeChange?: (mode: 'eval' | 'pa') => void;
}

const COLORS = {
  poor: '#ef4444',
  low: '#f59e0b',
  medium: '#eab308',
  high: '#22c55e',
  excellent: '#06b6d4',
};

const PA_COLORS = ['#164e63', '#0e7490', '#0891b2', '#06b6d4', '#22d3ee', '#67e8f9'];

function getBarColor(bucket: number): string {
  if (bucket < 40) return COLORS.poor;
  if (bucket < 60) return COLORS.low;
  if (bucket < 70) return COLORS.medium;
  if (bucket < 85) return COLORS.high;
  return COLORS.excellent;
}

function getTierLabel(bucket: number): string {
  if (bucket < 40) return 'Poor';
  if (bucket < 60) return 'Low';
  if (bucket < 70) return 'Medium';
  if (bucket < 85) return 'High';
  return 'Excellent';
}

function getPaBarColor(bucket: number, minBucket: number, maxBucket: number): string {
  const span = Math.max(maxBucket - minBucket, 1);
  const t = (bucket - minBucket) / span;
  const idx = Math.min(PA_COLORS.length - 1, Math.max(0, Math.round(t * (PA_COLORS.length - 1))));
  return PA_COLORS[idx];
}

export function isEvalHistogram(metadata?: ScoreMetadata, data: ScoreDistributionItem[] = []): boolean {
  if (metadata?.score_units === 'eval_score' || metadata?.mode === 'eval') return true;
  if (metadata?.score_units === 'pa_extraction_ev' || metadata?.mode === 'pa') return false;
  const maxBucket = Math.max(metadata?.max_bucket ?? 0, ...data.map((d) => d.bucket), 0);
  return metadata?.bin_width === 10 && maxBucket <= 100;
}

export function buildHistogramSeries(
  data: ScoreDistributionItem[],
  metadata?: ScoreMetadata,
): ScoreDistributionItem[] {
  if (isEvalHistogram(metadata, data)) {
    const filled: ScoreDistributionItem[] = [];
    for (let bucket = 0; bucket <= 100; bucket += 10) {
      const existing = data.find((d) => d.bucket === bucket);
      filled.push({
        bucket,
        count: existing?.count || 0,
        percentage: existing?.percentage || 0,
      });
    }
    const extras = data
      .filter((d) => d.bucket > 100)
      .slice()
      .sort((a, b) => a.bucket - b.bucket)
      .map((d) => ({ bucket: d.bucket, count: d.count, percentage: d.percentage || 0 }));
    return [...filled, ...extras];
  }
  return data
    .slice()
    .sort((a, b) => a.bucket - b.bucket)
    .map((d) => ({ bucket: d.bucket, count: d.count, percentage: d.percentage || 0 }));
}

function CustomTooltip({ active, payload, label, showPercentage, binWidth, isEval }: {
  active?: boolean;
  payload?: Array<{ value: number; payload: ScoreDistributionItem }>;
  label?: number;
  showPercentage?: boolean;
  binWidth: number;
  isEval: boolean;
}) {
  if (!active || !payload || !payload.length) return null;

  const data = payload[0].payload;
  const start = Number(label);
  const end = start + binWidth;
  const rangeLabel = isEval ? getTierLabel(start) : 'extraction EV';

  return (
    <div className="bg-[#1a1a1a] border border-[#262626] rounded-lg p-3 shadow-lg">
      <div className="text-xs text-gray-400 mb-1">Score Range</div>
      <div className="text-sm font-semibold text-white mb-2">
        {start} - {end} ({rangeLabel})
      </div>
      <div className="space-y-1">
        <div className="flex justify-between gap-4">
          <span className="text-xs text-gray-400">Count:</span>
          <span className="text-xs font-mono text-white">{data.count.toLocaleString()} runs</span>
        </div>
        {showPercentage && data.percentage !== undefined && (
          <div className="flex justify-between gap-4">
            <span className="text-xs text-gray-400">Percentage:</span>
            <span className="text-xs font-mono text-cyan-400">{data.percentage.toFixed(1)}%</span>
          </div>
        )}
      </div>
    </div>
  );
}

export default function ScoreHistogram({
  data,
  metadata,
  currentScore,
  height = 200,
  title = 'Score Distribution',
  showPercentage = true,
  showTimeFilter = true,
  showMedian = true,
  showImprovement = true,
  showModeFilter = false,
  onPeriodChange,
  onModeChange,
}: ScoreHistogramProps) {
  const [selectedPeriod, setSelectedPeriod] = useState(metadata?.period || '30d');
  const binWidth = metadata?.bin_width || 10;
  const isEval = isEvalHistogram(metadata, data);
  const selectedMode: 'eval' | 'pa' = metadata?.mode === 'pa' || !isEval ? 'pa' : 'eval';

  useEffect(() => {
    if (metadata?.period && metadata.period !== selectedPeriod) {
      setSelectedPeriod(metadata.period);
    }
  }, [metadata?.period]);

  const fullData = buildHistogramSeries(data, metadata);
  const displayKey = showPercentage ? 'percentage' : 'count';
  const minBucket = fullData.length ? fullData[0].bucket : 0;
  const maxBucket = fullData.length ? fullData[fullData.length - 1].bucket : 0;
  const hasOver100 = fullData.some((d) => d.bucket > 100);

  const handlePeriodChange = (period: string) => {
    setSelectedPeriod(period);
    onPeriodChange?.(period);
  };

  const improvementPct = metadata?.improvement_pct || 0;
  const improvementColor = improvementPct > 0 ? 'text-green-400' : improvementPct < 0 ? 'text-red-400' : 'text-gray-400';
  const improvementSign = improvementPct > 0 ? '+' : '';
  const xAxisLabel = isEval ? 'Eval score' : 'PA extraction EV ($)';

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <div className="flex items-center justify-between mb-4">
        <div className="flex items-center gap-3">
          {title && (
            <h3 className="text-sm font-semibold text-ralph-text">{title}</h3>
          )}
          {showImprovement && metadata?.improvement_pct !== undefined && (
            <span className={`text-xs font-mono ${improvementColor}`}>
              {improvementSign}{metadata.improvement_pct.toFixed(1)}% vs all-time
            </span>
          )}
        </div>

        <div className="flex items-center gap-2">
          {showModeFilter && (
            <div className="flex items-center gap-1 bg-ralph-bg rounded-md p-0.5">
              {(['eval', 'pa'] as const).map((mode) => (
                <button
                  key={mode}
                  onClick={() => onModeChange?.(mode)}
                  className={`px-2 py-1 text-xs rounded transition-colors ${
                    selectedMode === mode
                      ? mode === 'eval' ? 'bg-blue-600 text-white' : 'bg-green-600 text-white'
                      : 'text-ralph-muted hover:text-ralph-text'
                  }`}
                >
                  {mode === 'eval' ? 'Eval' : 'PA'}
                </button>
              ))}
            </div>
          )}
          {showTimeFilter && (
            <div className="flex items-center gap-1 bg-ralph-bg rounded-md p-0.5">
              {['7d', '30d', '90d', 'all'].map((period) => (
                <button
                  key={period}
                  onClick={() => handlePeriodChange(period)}
                  className={`px-2 py-1 text-xs rounded transition-colors ${
                    selectedPeriod === period
                      ? 'bg-ralph-accent text-white'
                      : 'text-ralph-muted hover:text-ralph-text'
                  }`}
                >
                  {period === 'all' ? 'All' : period.toUpperCase()}
                </button>
              ))}
            </div>
          )}
        </div>
      </div>

      <div className="sr-only" data-testid="histogram-series">
        {fullData.map((d) => (
          <span key={d.bucket}>{`${d.bucket}:${d.count}`}</span>
        ))}
      </div>

      <div className="text-center text-xs text-ralph-muted mb-1">{xAxisLabel}</div>
      <ResponsiveContainer width="100%" height={height}>
        <BarChart data={fullData} margin={{ top: 10, right: 10, left: 0, bottom: 20 }}>
          <XAxis
            dataKey="bucket"
            tickFormatter={(v) => `${v}`}
            tick={{ fill: '#737373', fontSize: 11 }}
            axisLine={{ stroke: '#262626' }}
            tickLine={{ stroke: '#262626' }}
          />
          <YAxis
            tick={{ fill: '#737373', fontSize: 11 }}
            axisLine={{ stroke: '#262626' }}
            tickLine={{ stroke: '#262626' }}
            width={40}
            tickFormatter={(v) => showPercentage ? `${v}%` : v.toLocaleString()}
          />
          <Tooltip
            content={(props) => (
              <CustomTooltip
                {...props}
                showPercentage={showPercentage}
                binWidth={binWidth}
                isEval={isEval}
              />
            )}
          />

          {showMedian && metadata?.median_score !== undefined && metadata.median_score > 0 && (
            <ReferenceLine
              x={Math.floor(metadata.median_score / binWidth) * binWidth}
              stroke="#a855f7"
              strokeWidth={2}
              strokeDasharray="4 4"
              label={{
                value: `Median: ${metadata.median_score.toFixed(0)}`,
                position: 'top',
                fill: '#a855f7',
                fontSize: 10,
              }}
            />
          )}

          {currentScore !== undefined && (
            <ReferenceLine
              x={Math.floor(currentScore / binWidth) * binWidth}
              stroke="#f472b6"
              strokeWidth={2}
              strokeDasharray="4 4"
              label={{
                value: `Current: ${currentScore.toFixed(1)}`,
                position: 'top',
                fill: '#f472b6',
                fontSize: 10,
              }}
            />
          )}

          <Bar dataKey={displayKey} radius={[4, 4, 0, 0]} maxBarSize={40}>
            {fullData.map((entry) => (
              <Cell
                key={entry.bucket}
                fill={isEval ? getBarColor(entry.bucket) : getPaBarColor(entry.bucket, minBucket, maxBucket)}
                fillOpacity={0.8}
              />
            ))}
          </Bar>
        </BarChart>
      </ResponsiveContainer>

      {isEval ? (
        <div className="flex flex-wrap justify-center gap-3 mt-2 text-xs">
          <span className="flex items-center gap-1">
            <div className="w-3 h-3 rounded" style={{ backgroundColor: COLORS.poor }} />
            Poor (0-40)
          </span>
          <span className="flex items-center gap-1">
            <div className="w-3 h-3 rounded" style={{ backgroundColor: COLORS.low }} />
            Low (40-60)
          </span>
          <span className="flex items-center gap-1">
            <div className="w-3 h-3 rounded" style={{ backgroundColor: COLORS.medium }} />
            Medium (60-70)
          </span>
          <span className="flex items-center gap-1">
            <div className="w-3 h-3 rounded" style={{ backgroundColor: COLORS.high }} />
            High (70-85)
          </span>
          <span className="flex items-center gap-1">
            <div className="w-3 h-3 rounded" style={{ backgroundColor: COLORS.excellent }} />
            Excellent (85+)
          </span>
          {hasOver100 && (
            <span className="flex items-center gap-1">
              <div className="w-3 h-3 rounded" style={{ backgroundColor: COLORS.excellent }} />
              100+
            </span>
          )}
        </div>
      ) : (
        <div className="flex flex-wrap justify-center gap-3 mt-2 text-xs">
          {fullData.map((entry) => (
            <span key={entry.bucket} className="flex items-center gap-1">
              <div
                className="w-3 h-3 rounded"
                style={{ backgroundColor: getPaBarColor(entry.bucket, minBucket, maxBucket) }}
              />
              ${entry.bucket}–${entry.bucket + binWidth}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}
