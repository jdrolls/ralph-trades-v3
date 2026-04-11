'use client';

import { Category } from '@/lib/api';
import CategoryRow from './CategoryRow';
import CategoryExpanded from './CategoryExpanded';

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
      <div className="overflow-x-auto">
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
    </div>
  );
}
