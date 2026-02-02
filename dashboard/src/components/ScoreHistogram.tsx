'use client';

import { useState, useEffect } from 'react';
import { BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer, Cell, ReferenceLine } from 'recharts';

/**
 * V3.4.5 Enhanced Score Histogram
 * 
 * Improvements based on Red Team analysis:
 * - Percentage mode (default) for better differentiation when counts are similar
 * - Time period filter (7d/30d/90d/All)
 * - Median reference line for baseline context
 * - Improvement indicator (30d vs all-time)
 * - Enhanced tooltips with both count and percentage
 * - 5-tier color system for better visual hierarchy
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
  onPeriodChange?: (period: string) => void;
}

// V3.4.5: 5-tier color system for better differentiation
const COLORS = {
  poor: '#ef4444',      // red - 0-40
  low: '#f59e0b',       // amber - 40-60  
  medium: '#eab308',    // yellow - 60-70
  high: '#22c55e',      // green - 70-85
  excellent: '#06b6d4', // cyan - 85-100
};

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

// Custom tooltip with enhanced information
function CustomTooltip({ active, payload, label, showPercentage }: {
  active?: boolean;
  payload?: Array<{ value: number; payload: ScoreDistributionItem }>;
  label?: number;
  showPercentage?: boolean;
}) {
  if (!active || !payload || !payload.length) return null;
  
  const data = payload[0].payload;
  const tier = getTierLabel(Number(label));
  
  return (
    <div className="bg-[#1a1a1a] border border-[#262626] rounded-lg p-3 shadow-lg">
      <div className="text-xs text-gray-400 mb-1">Score Range</div>
      <div className="text-sm font-semibold text-white mb-2">
        {label} - {Number(label) + 10} ({tier})
      </div>
      <div className="space-y-1">
        <div className="flex justify-between gap-4">
          <span className="text-xs text-gray-400">Count:</span>
          <span className="text-xs font-mono text-white">{data.count.toLocaleString()} runs</span>
        </div>
        {data.percentage !== undefined && (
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
  onPeriodChange,
}: ScoreHistogramProps) {
  const [selectedPeriod, setSelectedPeriod] = useState(metadata?.period || '30d');
  
  // Sync selectedPeriod with metadata.period when it changes from parent
  useEffect(() => {
    if (metadata?.period && metadata.period !== selectedPeriod) {
      setSelectedPeriod(metadata.period);
    }
  }, [metadata?.period]);
  
  // Ensure all buckets 0-100 exist
  const fullData = Array.from({ length: 11 }, (_, i) => {
    const bucket = i * 10;
    const existing = data.find((d) => d.bucket === bucket);
    return { 
      bucket, 
      count: existing?.count || 0,
      percentage: existing?.percentage || 0
    };
  });

  const displayKey = showPercentage ? 'percentage' : 'count';
  const maxValue = Math.max(...fullData.map((d) => d[displayKey]), 1);

  const handlePeriodChange = (period: string) => {
    setSelectedPeriod(period);
    onPeriodChange?.(period);
  };

  // Calculate improvement color
  const improvementPct = metadata?.improvement_pct || 0;
  const improvementColor = improvementPct > 0 ? 'text-green-400' : improvementPct < 0 ? 'text-red-400' : 'text-gray-400';
  const improvementSign = improvementPct > 0 ? '+' : '';

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      {/* Header with title and controls */}
      <div className="flex items-center justify-between mb-4">
        <div className="flex items-center gap-3">
          {title && (
            <h3 className="text-sm font-semibold text-ralph-text">{title}</h3>
          )}
          {/* V3.4.5: Improvement indicator */}
          {showImprovement && metadata?.improvement_pct !== undefined && (
            <span className={`text-xs font-mono ${improvementColor}`}>
              {improvementSign}{metadata.improvement_pct.toFixed(1)}% vs all-time
            </span>
          )}
        </div>
        
        {/* V3.4.5: Time period filter */}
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

      {/* Chart */}
      <ResponsiveContainer width="100%" height={height}>
        <BarChart data={fullData} margin={{ top: 10, right: 10, left: 0, bottom: 20 }}>
          <XAxis
            dataKey="bucket"
            tickFormatter={(v) => `${v}`}
            tick={{ fill: '#737373', fontSize: 11 }}
            axisLine={{ stroke: '#262626' }}
            tickLine={{ stroke: '#262626' }}
            label={{ value: 'Score', position: 'bottom', offset: 0, fill: '#737373', fontSize: 11 }}
          />
          <YAxis
            tick={{ fill: '#737373', fontSize: 11 }}
            axisLine={{ stroke: '#262626' }}
            tickLine={{ stroke: '#262626' }}
            width={40}
            tickFormatter={(v) => showPercentage ? `${v}%` : v.toLocaleString()}
          />
          <Tooltip 
            content={<CustomTooltip showPercentage={showPercentage} />}
          />
          
          {/* V3.4.5: Median reference line */}
          {showMedian && metadata?.median_score !== undefined && metadata.median_score > 0 && (
            <ReferenceLine
              x={Math.floor(metadata.median_score / 10) * 10}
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
          
          {/* Current score reference line (if provided) */}
          {currentScore !== undefined && (
            <ReferenceLine
              x={Math.floor(currentScore / 10) * 10}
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
              <Cell key={entry.bucket} fill={getBarColor(entry.bucket)} fillOpacity={0.8} />
            ))}
          </Bar>
        </BarChart>
      </ResponsiveContainer>

      {/* V3.4.5: Updated 5-tier legend */}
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
      </div>
    </div>
  );
}
