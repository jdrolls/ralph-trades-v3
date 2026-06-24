'use client';

import { Category } from '@/lib/api';
import VariantHeatIndicator from './VariantHeatIndicator';
import GateChips, { SessionHint } from './GateChips';
import { formatRelativeTime } from '@/lib/relativeTime';

const STRATEGY_ICONS: Record<string, string> = {
  donchian: '🎯',
  trend: '📈',
  mr: '🔄',
  orb: '🌅',
  va: '📊',
  keltner: '📉',
  bb_squeeze: '💥',
  stochastic_pop: '⚡',
  session_momentum: '🚀',
};

type PhaseFilter = '1' | '2' | '3'; // V3.14.3: Removed 'combined'

interface CategoryRowProps {
  category: Category;
  rank: number;
  isExpanded: boolean;
  onToggle: () => void;
  phase: PhaseFilter;
}

// Get phase-specific values from category - V3.14.3: Always phase-specific
function getPhaseMetrics(category: Category, phase: PhaseFilter) {
  switch (phase) {
    case '1':
      return {
        score: category.phase1_score,
        passRate: category.phase1_pass_rate,
        avgDays: category.phase1_avg_days,
      };
    case '2':
      return {
        score: category.phase2_score,
        passRate: category.phase2_pass_rate,
        avgDays: category.phase2_avg_days,
      };
    case '3':
      return {
        score: category.phase3_score,
        passRate: category.phase3_pass_rate,
        avgDays: category.phase3_avg_days,
      };
    default:
      // Default to P1 if somehow invalid phase passed
      return {
        score: category.phase1_score,
        passRate: category.phase1_pass_rate,
        avgDays: category.phase1_avg_days,
      };
  }
}

// Color coding for pass rate
function getPassRateColor(rate: number | null): string {
  if (rate === null) return 'text-zinc-500';
  if (rate >= 70) return 'text-green-400';
  if (rate >= 40) return 'text-yellow-400';
  return 'text-red-400';
}

// Color coding for avg days / cycles (context-dependent on phase)
function getAvgDaysColor(value: number | null, phase: PhaseFilter): string {
  if (value === null) return 'text-zinc-500';

  // Phase-specific thresholds
  const thresholds: Record<PhaseFilter, { good: number; ok: number }> = {
    '1': { good: 5, ok: 10 },      // Eval: faster is better (days)
    '2': { good: 3, ok: 1.5 },     // PA: more payout cycles = better (reversed)
    '3': { good: 30, ok: 60 },     // Payouts: long-term sustainability
  };

  const { good, ok } = thresholds[phase];
  if (phase === '2') {
    // PA: higher cycles = better (reversed color logic)
    if (value >= good) return 'text-green-400';
    if (value >= ok) return 'text-yellow-400';
    return 'text-red-400';
  }
  if (value <= good) return 'text-green-400';
  if (value <= ok) return 'text-yellow-400';
  return 'text-red-400';
}

export default function CategoryRow({ category, rank, isExpanded, onToggle, phase }: CategoryRowProps) {
  const icon = STRATEGY_ICONS[category.strategy_type_id] || '📊';
  const instrument = category.instrument_id.replace('.v.0', '');
  const isConverged = category.confidence_tier === 'converged';
  
  const metrics = getPhaseMetrics(category, phase);
  const score = Number(metrics.score);
  const passRate = metrics.passRate !== null ? Number(metrics.passRate) : null;
  const avgDays = metrics.avgDays !== null ? Number(metrics.avgDays) : null;
  
  return (
    <tr
      className={`border-b border-zinc-800/50 cursor-pointer transition-colors hover:bg-zinc-800/30 ${
        isConverged ? 'bg-teal-950/10' : ''
      } ${isExpanded ? 'bg-zinc-800/40' : ''}`}
      onClick={onToggle}
    >
      {/* Left accent border for converged */}
      <td className={`w-1 p-0 ${isConverged ? 'bg-teal-500' : ''}`} />
      
      {/* Rank */}
      <td className="px-3 py-3 w-12">
        <span className="text-zinc-500 font-mono text-sm">{rank}</span>
      </td>
      
      {/* Category name */}
      <td className="px-3 py-3">
        <div className="flex items-center gap-2">
          <span className="text-lg" title={category.strategy_type_id}>{icon}</span>
          <span className="font-medium text-zinc-200 capitalize">{category.strategy_type_id}</span>
          <span className="text-zinc-600">·</span>
          <span className="text-zinc-300 font-medium">{instrument}</span>
          <span className="text-zinc-600">·</span>
          <span className="text-zinc-500 text-sm">{category.timeframe}m</span>
        </div>
        {/* #773 gate indicator for the category's best winner. Renders only when the
            dashboard category↔candidate join has populated gates / session columns
            (#769-C/#769-D); silent no-op today since /api/categories omits them. */}
        {category.gates ? (
          <div className="mt-1" onClick={(e) => e.stopPropagation()}>
            <GateChips gates={category.gates} size="xs" />
          </div>
        ) : (category.best_session || category.session_verdict_kind) ? (
          <div className="mt-1">
            <SessionHint bestSession={category.best_session} sessionVerdict={category.session_verdict_kind} size="xs" />
          </div>
        ) : null}
      </td>
      
      {/* Best strategy name - hidden on smaller screens */}
      <td className="px-3 py-3 hidden xl:table-cell">
        <span className="font-mono text-zinc-400 text-sm truncate max-w-[140px] block">
          {category.best_winner_name || 'Unnamed'}
        </span>
      </td>
      
      {/* Score with mini progress bar */}
      <td className="px-3 py-3 text-right">
        <div className="flex items-center justify-end gap-2">
          <span className="font-bold text-lg text-teal-400 tabular-nums">
            {!isNaN(score) ? score.toFixed(1) : '–'}
          </span>
          <div className="w-10 h-1.5 bg-zinc-700 rounded-full overflow-hidden hidden sm:block">
            <div
              className="h-full bg-gradient-to-r from-teal-600 to-teal-400"
              style={{ width: `${Math.min(score || 0, 100)}%` }}
            />
          </div>
        </div>
      </td>
      
      {/* Pass Rate with mini bar */}
      <td className="px-3 py-3 text-right">
        <div className="flex items-center justify-end gap-2">
          <div className="w-12 h-1.5 bg-zinc-700 rounded-full overflow-hidden hidden sm:block">
            <div
              className={`h-full ${passRate !== null && passRate >= 70 ? 'bg-green-500' : passRate !== null && passRate >= 40 ? 'bg-yellow-500' : 'bg-red-500'}`}
              style={{ width: `${Math.min(passRate || 0, 100)}%` }}
            />
          </div>
          <span className={`font-mono text-sm tabular-nums ${getPassRateColor(passRate)}`}>
            {passRate !== null ? `${passRate.toFixed(0)}%` : '–'}
          </span>
        </div>
      </td>
      
      {/* Avg Days / Cycles */}
      <td className="px-3 py-3 text-right">
        <span className={`font-mono text-sm tabular-nums ${getAvgDaysColor(avgDays, phase)}`}>
          {avgDays !== null ? (phase === '2' ? avgDays.toFixed(1) : `${avgDays.toFixed(1)}d`) : '–'}
        </span>
      </td>
      
      {/* V4.1.10: Updated timestamp (last validation against current data).
          Replaced the V4.1.9 Fresh score column — dates are a cleaner freshness
          signal and newly discovered winners are fresh by construction. */}
      <td className="px-3 py-3 text-right">
        {(() => {
          const rel = formatRelativeTime(category.fresh_score_at);
          if (!rel) {
            return <span className="text-zinc-600 font-mono text-sm">—</span>;
          }
          // Tooltip: exact timestamp + fresh_score number (if present) for diagnostic context.
          const freshNum = category.fresh_score != null ? Number(category.fresh_score) : null;
          const recentNum = category.recent_score != null ? Number(category.recent_score) : null;
          const tooltipParts = [new Date(category.fresh_score_at!).toLocaleString()];
          if (freshNum !== null) tooltipParts.push(`fresh score: ${freshNum.toFixed(1)}`);
          if (recentNum !== null) tooltipParts.push(`30d: ${recentNum.toFixed(0)}`);
          return (
            <span
              className={`font-mono text-sm tabular-nums ${rel.colorClass}`}
              title={tooltipParts.join(' · ')}
            >
              {rel.label}
            </span>
          );
        })()}
      </td>

      {/* Variant count with heat indicator */}
      <td className="px-3 py-3">
        <VariantHeatIndicator
          count={Number(category.variant_count)}
          tier={category.confidence_tier}
        />
      </td>
      
      {/* Expand chevron */}
      <td className="px-3 py-3 w-10">
        <svg 
          className={`w-5 h-5 text-zinc-500 transition-transform ${isExpanded ? 'rotate-180' : ''}`}
          fill="none" 
          stroke="currentColor" 
          viewBox="0 0 24 24"
        >
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
        </svg>
      </td>
    </tr>
  );
}
