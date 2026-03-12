'use client';

interface PhaseIndicatorsProps {
  phase1: boolean;
  phase2: boolean;
  phase3: boolean;
  showLabels?: boolean;
  size?: 'sm' | 'md' | 'lg';
}

const PHASE_CONFIG = [
  { key: 'phase1', label: 'EV', fullLabel: 'Eval Pass', color: 'blue' },
  { key: 'phase2', label: 'PA', fullLabel: 'PA Survival', color: 'green' },
  { key: 'phase3', label: 'ED', fullLabel: 'Market Edge', color: 'purple' },
] as const;

export default function PhaseIndicators({
  phase1,
  phase2,
  phase3,
  showLabels = false,
  size = 'sm',
}: PhaseIndicatorsProps) {
  const phases = { phase1, phase2, phase3 };

  const sizeClasses = {
    sm: 'w-5 h-5 text-xs',
    md: 'w-6 h-6 text-sm',
    lg: 'w-8 h-8 text-base',
  };

  const getColorClasses = (color: string, passed: boolean) => {
    if (!passed) return 'bg-gray-800 text-gray-600 border-gray-700';

    switch (color) {
      case 'blue':
        return 'bg-blue-900/50 text-blue-400 border-blue-600';
      case 'green':
        return 'bg-green-900/50 text-green-400 border-green-600';
      case 'purple':
        return 'bg-purple-900/50 text-purple-400 border-purple-600';
      default:
        return 'bg-gray-800 text-gray-400 border-gray-600';
    }
  };

  return (
    <div className="flex items-center gap-1">
      {PHASE_CONFIG.map((phase) => {
        const passed = phases[phase.key];
        return (
          <div
            key={phase.key}
            className={`flex items-center justify-center rounded border font-mono font-bold ${sizeClasses[size]} ${getColorClasses(phase.color, passed)}`}
            title={`${phase.fullLabel}: ${passed ? 'Passed' : 'Not Passed'}`}
          >
            {passed ? '✓' : '○'}
          </div>
        );
      })}
      {showLabels && (
        <span className="ml-2 text-xs text-ralph-muted">
          {[phase1 && 'Eval', phase2 && 'PA', phase3 && 'Edge'].filter(Boolean).join(' + ') || 'None'}
        </span>
      )}
    </div>
  );
}

// Compact version for tables
export function PhaseIndicatorsCompact({
  phase1,
  phase2,
  phase3,
}: {
  phase1: boolean;
  phase2: boolean;
  phase3: boolean;
}) {
  const highestPhase = phase3 ? 3 : phase2 ? 2 : phase1 ? 1 : 0;
  
  if (highestPhase === 0) {
    return <span className="text-gray-600 text-xs">-</span>;
  }

  const labels = {
    1: { class: 'bg-blue-900/30 text-blue-400', text: 'Eval' },
    2: { class: 'bg-green-900/30 text-green-400', text: 'PA' },
    3: { class: 'bg-purple-900/30 text-purple-400', text: 'Edge' },
  };
  const info = labels[highestPhase as 1 | 2 | 3];

  return (
    <span className={`text-xs px-2 py-0.5 rounded font-mono ${info.class}`}>
      {info.text}
    </span>
  );
}
