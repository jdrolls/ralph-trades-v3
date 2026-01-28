'use client';

interface ParameterRangeBarProps {
  label: string;
  min: number;
  max: number;
  avg: number;
  best?: number;
  absoluteMin?: number;
  absoluteMax?: number;
}

export default function ParameterRangeBar({
  label,
  min: rawMin,
  max: rawMax,
  avg: rawAvg,
  best: rawBest,
  absoluteMin,
  absoluteMax,
}: ParameterRangeBarProps) {
  // Ensure all values are numbers
  const min = Number(rawMin);
  const max = Number(rawMax);
  const avg = Number(rawAvg);
  const best = rawBest !== undefined ? Number(rawBest) : undefined;
  
  // Handle NaN cases
  if (isNaN(min) || isNaN(max)) return null;
  
  // Auto-calculate absolute range if not provided (with 20% padding)
  const padding = (max - min) * 0.3 || 5;
  const absMin = absoluteMin ?? Math.max(0, min - padding);
  const absMax = absoluteMax ?? max + padding;
  
  const range = absMax - absMin;
  if (range <= 0) return null;
  
  const leftPct = ((min - absMin) / range) * 100;
  const widthPct = ((max - min) / range) * 100;
  const bestPct = best !== undefined ? ((best - absMin) / range) * 100 : null;
  
  return (
    <div className="flex items-center gap-4">
      <span className="w-28 text-sm text-zinc-400 font-mono truncate" title={label}>
        {label}
      </span>
      <div className="flex-1 relative h-2.5 min-w-[100px]">
        {/* Track background */}
        <div className="absolute inset-0 bg-zinc-700/50 rounded-full" />
        {/* Filled range */}
        <div
          className="absolute h-full bg-gradient-to-r from-teal-700 to-teal-500 rounded-full"
          style={{ 
            left: `${Math.max(0, leftPct)}%`, 
            width: `${Math.max(widthPct, 3)}%` 
          }}
        />
        {/* Best marker (triangle) */}
        {bestPct !== null && bestPct >= 0 && bestPct <= 100 && (
          <div
            className="absolute w-0 h-0 border-l-[5px] border-r-[5px] border-b-[7px] border-l-transparent border-r-transparent border-b-teal-400 -top-1.5"
            style={{ left: `calc(${bestPct}% - 5px)` }}
            title={`Best: ${best}`}
          />
        )}
      </div>
      <span className="w-40 text-xs text-zinc-500 text-right whitespace-nowrap">
        {min.toFixed(1)} – {max.toFixed(1)} <span className="text-zinc-600">(avg: {avg.toFixed(1)})</span>
      </span>
    </div>
  );
}
