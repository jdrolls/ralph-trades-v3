'use client';

import { SessionHint } from './GateChips';

interface PhaseIndicatorsProps {
  phase1: boolean;
  phase2: boolean;
  phase3: boolean;
  winnerMode?: string | null;  // V5.1: 'eval' or 'pa'
  showLabels?: boolean;
  size?: 'sm' | 'md' | 'lg';
}

// V5.1: Two-mode display (Eval + PA)
const PHASE_CONFIG = [
  { key: 'phase1', label: 'EV', fullLabel: 'Eval Pass', color: 'blue' },
  { key: 'phase2', label: 'PA', fullLabel: 'PA Lifecycle', color: 'green' },
] as const;

export default function PhaseIndicators({
  phase1,
  phase2,
  phase3,
  winnerMode,
  showLabels = false,
  size = 'sm',
}: PhaseIndicatorsProps) {
  const phases = { phase1, phase2 };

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
        const passed = phases[phase.key as keyof typeof phases];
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
      {/* V5.1: Show winner mode badge */}
      {winnerMode && (
        <span className={`ml-1 text-xs px-1.5 py-0.5 rounded font-mono ${
          winnerMode === 'eval' ? 'bg-blue-900/30 text-blue-400' : 'bg-green-900/30 text-green-400'
        }`}>
          {winnerMode === 'eval' ? 'EVAL' : 'PA'}
        </span>
      )}
      {showLabels && !winnerMode && (
        <span className="ml-2 text-xs text-ralph-muted">
          {[phase1 && 'Eval', phase2 && 'PA'].filter(Boolean).join(' + ') || 'None'}
        </span>
      )}
    </div>
  );
}

// Compact version for tables — V5.1: Shows winner mode.
// #773: optionally gate-aware — when bestSession/sessionVerdict are supplied
// (derived from a winner's raw session columns) a compact session/NY-validation
// hint is rendered alongside the EVAL/PA badge. Absent props → unchanged output.
export function PhaseIndicatorsCompact({
  phase1,
  phase2,
  phase3,
  winnerMode,
  bestSession,
  sessionVerdict,
}: {
  phase1: boolean;
  phase2: boolean;
  phase3: boolean;
  winnerMode?: string | null;
  bestSession?: string | null;
  sessionVerdict?: string | null;
}) {
  // The legacy EVAL/PA/Edge badge — unchanged.
  const modeBadge = (() => {
    if (winnerMode) {
      const modeConfig = {
        eval: { class: 'bg-blue-900/30 text-blue-400', text: 'Eval' },
        pa: { class: 'bg-green-900/30 text-green-400', text: 'PA' },
      };
      const info = modeConfig[winnerMode as 'eval' | 'pa'] || modeConfig.eval;
      return <span className={`text-xs px-2 py-0.5 rounded font-mono ${info.class}`}>{info.text}</span>;
    }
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
    return <span className={`text-xs px-2 py-0.5 rounded font-mono ${info.class}`}>{info.text}</span>;
  })();

  // No session evidence → preserve the exact legacy single-badge output.
  if (!bestSession && !sessionVerdict) return modeBadge;

  return (
    <span className="inline-flex items-center gap-1">
      {modeBadge}
      <SessionHint bestSession={bestSession} sessionVerdict={sessionVerdict} size="xs" />
    </span>
  );
}
