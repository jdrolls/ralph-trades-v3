'use client';

import { BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer, Cell, ReferenceLine } from 'recharts';

interface ScoreHistogramProps {
  data: Array<{ bucket: number; count: number }>;
  currentScore?: number;
  height?: number;
  title?: string;
}

const COLORS = {
  low: '#ef4444',      // red - 0-30
  medium: '#f59e0b',   // amber - 30-60
  high: '#22c55e',     // green - 60-80
  excellent: '#06b6d4', // cyan - 80-100
};

function getBarColor(bucket: number): string {
  if (bucket < 30) return COLORS.low;
  if (bucket < 60) return COLORS.medium;
  if (bucket < 80) return COLORS.high;
  return COLORS.excellent;
}

export default function ScoreHistogram({
  data,
  currentScore,
  height = 200,
  title = 'Score Distribution',
}: ScoreHistogramProps) {
  // Ensure all buckets 0-100 exist
  const fullData = Array.from({ length: 11 }, (_, i) => {
    const bucket = i * 10;
    const existing = data.find((d) => d.bucket === bucket);
    return { bucket, count: existing?.count || 0 };
  });

  const maxCount = Math.max(...fullData.map((d) => d.count), 1);

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      {title && (
        <h3 className="text-sm font-semibold text-ralph-text mb-4">{title}</h3>
      )}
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
          />
          <Tooltip
            contentStyle={{
              backgroundColor: '#1a1a1a',
              border: '1px solid #262626',
              borderRadius: '6px',
              fontSize: '12px',
            }}
            labelFormatter={(v) => `Score ${v}-${Number(v) + 10}`}
            formatter={(value: number) => [`${value} runs`, 'Count']}
          />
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
          <Bar dataKey="count" radius={[4, 4, 0, 0]} maxBarSize={40}>
            {fullData.map((entry) => (
              <Cell key={entry.bucket} fill={getBarColor(entry.bucket)} fillOpacity={0.8} />
            ))}
          </Bar>
        </BarChart>
      </ResponsiveContainer>
      <div className="flex justify-center gap-4 mt-2 text-xs">
        <span className="flex items-center gap-1">
          <div className="w-3 h-3 rounded" style={{ backgroundColor: COLORS.low }} />
          Low (0-30)
        </span>
        <span className="flex items-center gap-1">
          <div className="w-3 h-3 rounded" style={{ backgroundColor: COLORS.medium }} />
          Medium (30-60)
        </span>
        <span className="flex items-center gap-1">
          <div className="w-3 h-3 rounded" style={{ backgroundColor: COLORS.high }} />
          High (60-80)
        </span>
        <span className="flex items-center gap-1">
          <div className="w-3 h-3 rounded" style={{ backgroundColor: COLORS.excellent }} />
          Excellent (80+)
        </span>
      </div>
    </div>
  );
}
