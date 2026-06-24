'use client';

import { Category } from '@/lib/api';
import CategoryRow from './CategoryRow';
import CategoryExpanded from './CategoryExpanded';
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

function getPhaseMetricsFor(category: Category, phase: PhaseFilter) {
  switch (phase) {
    case '1':
      return { score: category.phase1_score, passRate: category.phase1_pass_rate, avgDays: category.phase1_avg_days };
    case '2':
      return { score: category.phase2_score, passRate: category.phase2_pass_rate, avgDays: category.phase2_avg_days };
    case '3':
      return { score: category.phase3_score, passRate: category.phase3_pass_rate, avgDays: category.phase3_avg_days };
  }
}

type PhaseFilter = '1' | '2' | '3'; // V3.14.3: Removed 'combined'

interface SortConfig {
  key: string;
  order: 'asc' | 'desc';
}

interface CategoryLeaderboardProps {
  categories: Category[];
  loading: boolean;
  expandedKey: string | null;
  onToggle: (key: string) => void;
  page: number;
  pageSize: number;
  phase: PhaseFilter;
  sortConfig?: SortConfig;
  onSort?: (key: string) => void;
}

const PHASE_LABELS: Record<PhaseFilter, string> = {
  '1': 'Eval',
  '2': 'PA Survival',
  '3': 'Payouts',
};

// Sort indicator component
function SortIndicator({ active, order }: { active: boolean; order: 'asc' | 'desc' }) {
  if (!active) {
    return (
      <svg className="w-3 h-3 ml-1 opacity-30" fill="none" stroke="currentColor" viewBox="0 0 24 24">
        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M7 16V4m0 0L3 8m4-4l4 4m6 0v12m0 0l4-4m-4 4l-4-4" />
      </svg>
    );
  }
  
  return order === 'desc' ? (
    <svg className="w-3 h-3 ml-1 text-ralph-accent" fill="none" stroke="currentColor" viewBox="0 0 24 24">
      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 14l-7 7m0 0l-7-7m7 7V3" />
    </svg>
  ) : (
    <svg className="w-3 h-3 ml-1 text-ralph-accent" fill="none" stroke="currentColor" viewBox="0 0 24 24">
      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 10l7-7m0 0l7 7m-7-7v18" />
    </svg>
  );
}

// Clickable header component
function SortableHeader({
  label,
  sortKey,
  sortConfig,
  onSort,
  align = 'left',
  tooltip,
  phaseLabel,
}: {
  label: string;
  sortKey: string;
  sortConfig?: SortConfig;
  onSort?: (key: string) => void;
  align?: 'left' | 'right';
  tooltip?: string;
  phaseLabel?: string;
}) {
  const isActive = sortConfig?.key === sortKey;
  const canSort = !!onSort;
  
  const content = (
    <>
      {label}
      {phaseLabel && <span className="text-teal-500 ml-1">({phaseLabel})</span>}
      {canSort && <SortIndicator active={isActive} order={sortConfig?.order || 'desc'} />}
    </>
  );
  
  if (!canSort) {
    return (
      <th
        className={`px-3 py-3 text-${align} text-xs font-semibold uppercase tracking-wider text-ralph-muted`}
        title={tooltip}
      >
        {content}
      </th>
    );
  }
  
  return (
    <th
      className={`px-3 py-3 text-${align} text-xs font-semibold uppercase tracking-wider text-ralph-muted cursor-pointer hover:text-ralph-text transition-colors group`}
      onClick={() => onSort(sortKey)}
      title={tooltip}
    >
      <span className={`inline-flex items-center ${align === 'right' ? 'justify-end' : ''}`}>
        {content}
      </span>
    </th>
  );
}

export default function CategoryLeaderboard({
  categories,
  loading,
  expandedKey,
  onToggle,
  page,
  pageSize,
  phase,
  sortConfig,
  onSort,
}: CategoryLeaderboardProps) {
  if (loading) {
    return (
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="flex items-center justify-center py-12 text-ralph-muted">
          <div className="w-5 h-5 border-2 border-ralph-accent border-t-transparent rounded-full animate-spin mr-3" />
          Loading categories...
        </div>
      </div>
    );
  }

  if (categories.length === 0) {
    return (
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="flex items-center justify-center py-12 text-ralph-muted">
          No categories found matching your criteria
        </div>
      </div>
    );
  }

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
      {/* Desktop table — hidden below lg (1024px) */}
      <div className="hidden lg:block overflow-x-auto">
        <table className="w-full">
          <thead>
            <tr className="border-b border-ralph-border bg-ralph-bg">
              <th className="w-1 p-0" /> {/* Accent border column */}
              <th className="px-3 py-3 text-left text-xs font-semibold uppercase tracking-wider text-ralph-muted w-12">
                #
              </th>
              <th className="px-3 py-3 text-left text-xs font-semibold uppercase tracking-wider text-ralph-muted">
                Category
              </th>
              <th className="px-3 py-3 text-left text-xs font-semibold uppercase tracking-wider text-ralph-muted hidden xl:table-cell">
                Best Strategy
              </th>
              <SortableHeader
                label="Score"
                sortKey="optimization_score"
                sortConfig={sortConfig}
                onSort={onSort}
                align="right"
                tooltip={`Score for ${PHASE_LABELS[phase]}`}
                phaseLabel={PHASE_LABELS[phase]}
              />
              <SortableHeader
                label="Pass Rate"
                sortKey="pass_rate"
                sortConfig={sortConfig}
                onSort={onSort}
                align="right"
                tooltip="Percentage of backtests passing this phase"
              />
              <SortableHeader
                label={phase === '2' ? 'Avg Cycles' : 'Avg Days'}
                sortKey="avg_days"
                sortConfig={sortConfig}
                onSort={onSort}
                align="right"
                tooltip={phase === '2' ? 'Average payout cycles completed' : 'Average trading days to reach profit target'}
              />
              <th
                className="px-3 py-3 text-right text-xs font-semibold uppercase tracking-wider text-ralph-muted"
                title="When this category's best winner was last validated against current data. Green < 24h, yellow < 7d, amber < 30d, red older. Newly discovered winners are fresh by construction."
              >
                Updated
              </th>
              <SortableHeader
                label="Variants"
                sortKey="variant_count"
                sortConfig={sortConfig}
                onSort={onSort}
                align="left"
              />
              <th className="px-3 py-3 w-10" /> {/* Expand chevron */}
            </tr>
          </thead>
          <tbody>
            {categories.map((category, index) => {
              const isExpanded = expandedKey === category.category_key;
              const rank = (page - 1) * pageSize + index + 1;
              
              return (
                <>
                  <CategoryRow
                    key={category.category_key}
                    category={category}
                    rank={rank}
                    isExpanded={isExpanded}
                    onToggle={() => onToggle(category.category_key)}
                    phase={phase}
                  />
                  {isExpanded && (
                    <CategoryExpanded key={`${category.category_key}-expanded`} category={category} />
                  )}
                </>
              );
            })}
          </tbody>
        </table>
      </div>

      {/* Mobile cards — every desktop column present as a labeled row.
          Tap toggles expansion just like the desktop row. */}
      <div className="lg:hidden divide-y divide-ralph-border">
        {categories.map((category, index) => {
          const isExpanded = expandedKey === category.category_key;
          const rank = (page - 1) * pageSize + index + 1;
          const icon = STRATEGY_ICONS[category.strategy_type_id] || '📊';
          const instrument = category.instrument_id.replace('.v.0', '');
          const isConverged = category.confidence_tier === 'converged';
          const m = getPhaseMetricsFor(category, phase);
          const score = Number(m.score);
          const passRate = m.passRate !== null ? Number(m.passRate) : null;
          const avgDays = m.avgDays !== null ? Number(m.avgDays) : null;
          const rel = formatRelativeTime(category.fresh_score_at);

          return (
            <div key={category.category_key}>
              <button
                onClick={() => onToggle(category.category_key)}
                className={`w-full text-left p-4 active:bg-ralph-bg transition-colors ${
                  isConverged ? 'border-l-2 border-teal-500' : 'border-l-2 border-transparent'
                } ${isExpanded ? 'bg-zinc-800/40' : ''}`}
              >
                {/* Header: rank · icon · category · chevron */}
                <div className="flex items-center justify-between gap-3 mb-2">
                  <div className="flex items-center gap-2 min-w-0">
                    <span className="text-zinc-500 font-mono text-sm shrink-0">{rank}</span>
                    <span className="text-lg shrink-0" title={category.strategy_type_id}>{icon}</span>
                    <span className="font-medium text-zinc-200 capitalize truncate">{category.strategy_type_id}</span>
                    <span className="text-zinc-600 shrink-0">·</span>
                    <span className="text-zinc-300 font-medium shrink-0">{instrument}</span>
                    <span className="text-zinc-600 shrink-0">·</span>
                    <span className="text-zinc-500 text-sm shrink-0">{category.timeframe}m</span>
                  </div>
                  <svg
                    className={`w-5 h-5 text-zinc-500 transition-transform shrink-0 ${isExpanded ? 'rotate-180' : ''}`}
                    fill="none"
                    stroke="currentColor"
                    viewBox="0 0 24 24"
                  >
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
                  </svg>
                </div>

                {/* Sub-header: best winner name */}
                {category.best_winner_name && (
                  <div className="text-xs text-zinc-500 font-mono truncate mb-3">
                    {category.best_winner_name}
                  </div>
                )}

                {/* #773 gate indicator (graceful no-op until the category↔candidate
                    join populates gates / session columns) */}
                {category.gates ? (
                  <div className="mb-3" onClick={(e) => e.stopPropagation()}>
                    <GateChips gates={category.gates} size="xs" />
                  </div>
                ) : (category.best_session || category.session_verdict_kind) ? (
                  <div className="mb-3">
                    <SessionHint bestSession={category.best_session} sessionVerdict={category.session_verdict_kind} size="xs" />
                  </div>
                ) : null}

                {/* Labeled rows */}
                <div className="space-y-2">
                  <div className="flex items-center justify-between gap-3">
                    <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0">
                      Score
                    </div>
                    <div className="text-sm font-bold text-teal-400 tabular-nums">
                      {!isNaN(score) ? score.toFixed(1) : '–'}
                    </div>
                  </div>
                  <div className="flex items-center justify-between gap-3">
                    <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0">
                      Pass Rate
                    </div>
                    <div
                      className={`text-sm font-mono tabular-nums ${
                        passRate === null
                          ? 'text-zinc-500'
                          : passRate >= 70
                          ? 'text-green-400'
                          : passRate >= 40
                          ? 'text-yellow-400'
                          : 'text-red-400'
                      }`}
                    >
                      {passRate !== null ? `${passRate.toFixed(0)}%` : '–'}
                    </div>
                  </div>
                  <div className="flex items-center justify-between gap-3">
                    <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0">
                      {phase === '2' ? 'Avg Cycles' : 'Avg Days'}
                    </div>
                    <div className="text-sm font-mono tabular-nums text-zinc-300">
                      {avgDays !== null
                        ? phase === '2'
                          ? avgDays.toFixed(1)
                          : `${avgDays.toFixed(1)}d`
                        : '–'}
                    </div>
                  </div>
                  <div className="flex items-center justify-between gap-3">
                    <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0">
                      Updated
                    </div>
                    <div className={`text-sm font-mono tabular-nums ${rel?.colorClass || 'text-zinc-600'}`}>
                      {rel?.label || '—'}
                    </div>
                  </div>
                  <div className="flex items-center justify-between gap-3">
                    <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0">
                      Variants
                    </div>
                    <div onClick={(e) => e.stopPropagation()}>
                      <VariantHeatIndicator
                        count={Number(category.variant_count)}
                        tier={category.confidence_tier}
                      />
                    </div>
                  </div>
                </div>
              </button>

              {isExpanded && <CategoryExpanded category={category} mobile={true} />}
            </div>
          );
        })}
      </div>
    </div>
  );
}
