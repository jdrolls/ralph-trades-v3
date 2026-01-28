'use client';

interface VariantHeatIndicatorProps {
  count: number;
  tier: 'emerging' | 'validated' | 'confident' | 'converged';
}

export default function VariantHeatIndicator({ count, tier }: VariantHeatIndicatorProps) {
  const tierConfig = {
    emerging: { bars: 1, color: 'bg-zinc-600', textColor: 'text-zinc-400', glow: false },
    validated: { bars: 2, color: 'bg-teal-700', textColor: 'text-zinc-400', glow: false },
    confident: { bars: 3, color: 'bg-teal-600', textColor: 'text-teal-500', glow: false },
    converged: { bars: 4, color: 'bg-teal-500', textColor: 'text-teal-400', glow: true },
  };
  
  const config = tierConfig[tier];
  
  return (
    <div className="flex items-center gap-2">
      <div className="flex gap-0.5">
        {[1, 2, 3, 4].map((bar) => (
          <div
            key={bar}
            className={`w-2 h-4 rounded-sm transition-all ${
              bar <= config.bars ? config.color : 'bg-zinc-800'
            } ${config.glow && bar <= config.bars ? 'shadow-[0_0_8px_rgba(20,184,166,0.5)]' : ''}`}
          />
        ))}
      </div>
      <span className={`text-sm font-mono ${config.textColor}`}>
        {count}
      </span>
      {tier === 'converged' && (
        <span className="text-xs text-teal-500" title="High confidence - 10+ variants found">
          🔥
        </span>
      )}
    </div>
  );
}
