'use client';

interface SensitivityBarsProps {
  data: Record<string, number>;
  threshold?: number;
}

function getSensitivityLabel(value: number): { label: string; color: string } {
  if (value >= 0.7) return { label: 'High', color: 'bg-red-500' };
  if (value >= 0.4) return { label: 'Medium', color: 'bg-yellow-500' };
  return { label: 'Low', color: 'bg-green-500' };
}

export default function SensitivityBars({ data, threshold = 0.5 }: SensitivityBarsProps) {
  const entries = Object.entries(data).sort(([, a], [, b]) => b - a);

  if (entries.length === 0) {
    return (
      <div className="text-ralph-muted text-sm">No sensitivity data available</div>
    );
  }

  const maxValue = Math.max(...entries.map(([, v]) => v), 1);

  return (
    <div className="space-y-3">
      {entries.map(([param, value]) => {
        const { label, color } = getSensitivityLabel(value);
        const percentage = (value / maxValue) * 100;
        const isCritical = value >= threshold;

        return (
          <div key={param} className="space-y-1">
            <div className="flex items-center justify-between text-xs">
              <span className={`font-mono ${isCritical ? 'text-red-400' : 'text-ralph-text'}`}>
                {param}
                {isCritical && <span className="ml-1 text-red-400">⚠</span>}
              </span>
              <span className="text-ralph-muted">
                {label} ({value.toFixed(2)})
              </span>
            </div>
            <div className="h-2 bg-gray-800 rounded-full overflow-hidden">
              <div
                className={`h-full ${color} transition-all duration-300`}
                style={{ width: `${percentage}%` }}
              />
            </div>
          </div>
        );
      })}
    </div>
  );
}

// Compact inline version for cards
export function SensitivityIndicator({ robustness }: { robustness: number }) {
  const getConfig = (r: number) => {
    if (r >= 0.7) return { label: 'Robust', color: 'text-green-400', bg: 'bg-green-900/30' };
    if (r >= 0.4) return { label: 'Moderate', color: 'text-yellow-400', bg: 'bg-yellow-900/30' };
    return { label: 'Fragile', color: 'text-red-400', bg: 'bg-red-900/30' };
  };

  const config = getConfig(robustness);

  return (
    <span className={`text-xs px-2 py-0.5 rounded ${config.bg} ${config.color}`}>
      {config.label} ({(robustness * 100).toFixed(0)}%)
    </span>
  );
}
