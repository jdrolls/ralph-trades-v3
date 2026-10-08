'use client';

import { Fragment } from 'react';
import { FirmCategory } from '@/lib/api';
import { formatRelativeTime } from '@/lib/relativeTime';

interface SortConfig {
  key: string;
  order: 'asc' | 'desc';
}

interface CategoryLeaderboardProps {
  categories: FirmCategory[];
  loading: boolean;
  expandedKey: string | null;
  onToggle: (key: string) => void;
  page: number;
  pageSize: number;
  sortConfig?: SortConfig;
  onSort?: (key: string) => void;
}

function evidenceHealthColor(score: number | null): string {
  if (score == null) return 'text-zinc-600';
  if (score >= 70) return 'text-green-400';
  if (score >= 50) return 'text-teal-400';
  if (score >= 30) return 'text-yellow-400';
  return 'text-red-400';
}

const STATUS_COLORS: Record<FirmCategory['eligibility_status'], string> = {
  Eligible: 'text-green-400 border-green-500/30 bg-green-500/10',
  Stale: 'text-amber-400 border-amber-500/30 bg-amber-500/10',
  Ineligible: 'text-red-400 border-red-500/30 bg-red-500/10',
  Pending: 'text-blue-400 border-blue-500/30 bg-blue-500/10',
  Unscored: 'text-zinc-400 border-zinc-500/30 bg-zinc-500/10',
};

function Status({ category }: { category: FirmCategory }) {
  return (
    <span
      className={`inline-flex rounded border px-2 py-0.5 text-xs ${STATUS_COLORS[category.eligibility_status]}`}
      title={category.status_reason}
    >
      {category.eligibility_status}
    </span>
  );
}

const EDGE_STATUS_BADGE: Record<string, { label: string; cls: string }> = {
  edge_validated: { label: 'Validated', cls: 'text-green-400 border-green-500/30 bg-green-500/10' },
  discovered: { label: 'Discovered', cls: 'text-blue-400 border-blue-500/30 bg-blue-500/10' },
  edge_rejected: { label: 'Rejected', cls: 'text-red-400 border-red-500/30 bg-red-500/10' },
  edge_rejected_final: { label: 'Rejected', cls: 'text-red-400 border-red-500/30 bg-red-500/10' },
};

function EdgeStatusBadge({ status }: { status?: string | null }) {
  if (!status) return null;
  const badge = EDGE_STATUS_BADGE[status];
  if (!badge) return null;
  return (
    <span className={`inline-flex rounded border px-1.5 py-0.5 text-[10px] ${badge.cls}`} title={`Edge verdict: ${status}`}>
      {badge.label}
    </span>
  );
}

function SortHeader({ label, sortKey, sortConfig, onSort, title }: {
  label: string;
  sortKey: string;
  sortConfig?: SortConfig;
  onSort?: (key: string) => void;
  title?: string;
}) {
  const active = sortConfig?.key === sortKey;
  return (
    <th className="px-3 py-3 text-right text-xs font-semibold uppercase tracking-wider text-ralph-muted" aria-sort={active ? (sortConfig?.order === 'desc' ? 'descending' : 'ascending') : 'none'}>
      <button type="button" className="hover:text-ralph-text" onClick={() => onSort?.(sortKey)} title={title}>
        {label} {active ? (sortConfig?.order === 'desc' ? '↓' : '↑') : '↕'}
      </button>
    </th>
  );
}

function CategoryName({ category }: { category: FirmCategory }) {
  return (
    <span>
      <span className="font-medium text-zinc-200 capitalize">{category.strategy_type_id}</span>{' '}
      <span className="text-ralph-accent">{category.instrument_id.replace('.v.0', '')}</span>{' '}
      <span className="text-zinc-500 text-xs">{category.timeframe}</span>
    </span>
  );
}

function Updated({ category }: { category: FirmCategory }) {
  const relative = formatRelativeTime(category.rescored_at);
  return (
    <span
      className={`font-mono text-sm ${relative?.colorClass || 'text-zinc-600'}`}
      title={`Re-scored: ${category.rescored_at || 'unknown'} · Data cutoff: ${category.fresh_data_end || 'unknown'}${category.firm_score_data_end !== undefined ? ` · Firm score cutoff: ${category.firm_score_data_end || 'unknown'}` : ''} · ${category.ranking_provenance}`}
    >
      {relative?.label || 'Unknown'}
    </span>
  );
}

function CategoryDetails({ category, mobile = false }: { category: FirmCategory; mobile?: boolean }) {
  const content = (
    <div className="grid gap-3 sm:grid-cols-2 text-sm">
      <div><span className="text-ralph-muted">Status reason:</span> <span className="text-zinc-300">{category.status_reason}</span></div>
      <div><span className="text-ralph-muted">Ranking evidence:</span> <span className="text-zinc-300">{category.ranking_score == null ? 'Unavailable' : Number(category.ranking_score).toFixed(3)} · {category.ranking_provenance}</span></div>
      <div><span className="text-ralph-muted">Display score:</span> <span className="text-zinc-300">{category.display_score == null ? 'Unavailable' : Number(category.display_score).toFixed(1)} · {category.display_score_provenance}</span></div>
      <div><span className="text-ralph-muted">Discovery fallback:</span> <span className="text-zinc-300">{category.discovery_score == null ? 'Unavailable' : Number(category.discovery_score).toFixed(2)}</span></div>
      <div><span className="text-ralph-muted">Verdict:</span> <span className="text-zinc-300">{category.validated_count ?? 0} validated, {category.discovered_count ?? 0} discovered, {category.rejected_count ?? 0} rejected</span></div>
      <div className="sm:col-span-2 text-xs text-ralph-muted">This normalized expansion deliberately replaces Apex-only variant scoring with comparable representative evidence for every firm. Open the representative strategy for its full parameters and analysis.</div>
      {category.best_winner_id && <a className="text-ralph-accent hover:underline" href={`/explorer/${category.best_winner_id}`}>Open representative strategy →</a>}
    </div>
  );
  if (mobile) return <div className="bg-zinc-900/60 border-t border-ralph-border px-4 py-5">{content}</div>;
  return <tr className="bg-zinc-900/60"><td colSpan={13} className="px-8 py-5">{content}</td></tr>;
}

export default function CategoryLeaderboard({
  categories,
  loading,
  expandedKey,
  onToggle,
  page,
  pageSize,
  sortConfig,
  onSort,
}: CategoryLeaderboardProps) {
  if (loading || categories.length === 0) {
    return (
      <div className="bg-ralph-card border border-ralph-border rounded-lg py-12 text-center text-ralph-muted">
        {loading ? 'Loading categories...' : 'No categories found matching your criteria'}
      </div>
    );
  }

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
      <div className="hidden lg:block overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-ralph-border bg-ralph-bg text-ralph-muted">
              <th className="px-3 py-3 text-left">#</th>
              <th className="px-3 py-3 text-left">Category</th>
              <th className="px-3 py-3 text-left">Representative</th>
              <th className="px-3 py-3 text-left">Status</th>
              <SortHeader label="Score" sortKey="optimization_score" sortConfig={sortConfig} onSort={onSort} title="Current display score; hover Updated for ranking provenance" />
              <SortHeader label="30d" sortKey="recent_score" sortConfig={sortConfig} onSort={onSort} title="Last-30-day re-backtest score. 0.0 can mean net-losing OR fewer than 10 trades in the window." />
              <SortHeader label="Forward" sortKey="forward_score" sortConfig={sortConfig} onSort={onSort} title="Out-of-sample score from discovery date forward." />
              <SortHeader label="Pass Rate" sortKey="pass_rate" sortConfig={sortConfig} onSort={onSort} title="Representative winner pass/survival rate" />
              <SortHeader label="Duration" sortKey="avg_days" sortConfig={sortConfig} onSort={onSort} title="Representative winner duration" />
              <th className="px-3 py-3 text-right">Updated / cutoff</th>
              <SortHeader label="Variants" sortKey="variant_count" sortConfig={sortConfig} onSort={onSort} />
              <th className="px-3 py-3 text-right">Compatible</th>
              <th className="w-10" />
            </tr>
          </thead>
          <tbody>
            {categories.map((category, index) => {
              const expanded = expandedKey === category.category_key;
              return (
                <Fragment key={category.category_key}>
                  <tr className="border-b border-zinc-800/50 hover:bg-zinc-800/30">
                    <td className="px-3 py-3 text-zinc-500 font-mono">{(page - 1) * pageSize + index + 1}</td>
                    <td className="px-3 py-3"><CategoryName category={category} /></td>
                    <td className="px-3 py-3 font-mono text-zinc-400 max-w-[170px] truncate">
                      {category.best_winner_id ? <span className="inline-flex items-center gap-1.5"><a href={`/explorer/${category.best_winner_id}`} onClick={(e) => e.stopPropagation()} className="hover:text-ralph-accent">{category.best_winner_name || 'View'}</a><EdgeStatusBadge status={category.edge_status} /></span> : '—'}
                    </td>
                    <td className="px-3 py-3"><Status category={category} /></td>
                    <td className="px-3 py-3 text-right font-bold text-teal-400" title={category.display_score_provenance}>{category.display_score == null ? '—' : Number(category.display_score).toFixed(1)}</td>
                    <td
                      className={`px-3 py-3 text-right font-mono tabular-nums ${evidenceHealthColor(category.recent_score)}`}
                      title={category.recent_score === 0
                        ? '0.0 — net-losing over the window OR fewer than 10 trades'
                        : `Recent 30-day score${category.recent_score_at ? ` scored ${new Date(category.recent_score_at).toLocaleDateString()}` : ''}`}
                    >
                      {category.recent_score == null ? '—' : Number(category.recent_score).toFixed(1)}
                    </td>
                    <td
                      className={`px-3 py-3 text-right font-mono tabular-nums ${evidenceHealthColor(category.forward_score)}`}
                      title={category.forward_score === 0
                        ? '0.0 — net-losing since discovery OR fewer than 10 trades'
                        : `Out-of-sample score from discovery date forward${category.forward_score_at ? ` scored ${new Date(category.forward_score_at).toLocaleDateString()}` : ''}`}
                    >
                      {category.forward_score == null ? '—' : Number(category.forward_score).toFixed(1)}
                    </td>
                    <td className="px-3 py-3 text-right font-mono">{category.pass_rate == null ? '—' : `${Number(category.pass_rate).toFixed(0)}%`}</td>
                    <td className="px-3 py-3 text-right font-mono" title={category.duration_label}>{category.duration == null ? '—' : `${Number(category.duration).toFixed(1)}${category.duration_unit === 'days' ? 'd' : ' cycles'}`}</td>
                    <td className="px-3 py-3 text-right"><Updated category={category} /><div className="text-[10px] text-zinc-600">cutoff {category.fresh_data_end ? new Date(category.fresh_data_end).toLocaleDateString() : 'unknown'}</div></td>
                    <td className="px-3 py-3 text-right">{category.variant_count}</td>
                    <td className="px-3 py-3 text-right">{category.compatible_count}/{category.variant_count}</td>
                    <td className="px-3 py-3 text-zinc-500"><button type="button" aria-label={`${expanded ? 'Collapse' : 'Expand'} ${category.category_key}`} aria-expanded={expanded} onClick={() => onToggle(category.category_key)}>{expanded ? '⌃' : '⌄'}</button></td>
                  </tr>
                  {expanded && <CategoryDetails category={category} />}
                </Fragment>
              );
            })}
          </tbody>
        </table>
      </div>

      <div className="lg:hidden divide-y divide-ralph-border">
        {categories.map((category, index) => {
          const expanded = expandedKey === category.category_key;
          const rows = [
            ['Representative', category.best_winner_name || '—'],
            ['Status', category.eligibility_status],
            ['Score', category.display_score == null ? '—' : Number(category.display_score).toFixed(1)],
            ['30d', category.recent_score == null ? '—' : Number(category.recent_score).toFixed(1)],
            ['Forward', category.forward_score == null ? '—' : Number(category.forward_score).toFixed(1)],
            ['Pass Rate', category.pass_rate == null ? '—' : `${Number(category.pass_rate).toFixed(0)}%`],
            [category.duration_label, category.duration == null ? '—' : `${Number(category.duration).toFixed(1)} ${category.duration_unit}`],
            ['Updated', formatRelativeTime(category.rescored_at)?.label || 'Unknown'],
            ['Data cutoff', category.fresh_data_end ? new Date(category.fresh_data_end).toLocaleDateString() : 'Unknown'],
            ['Variants', String(category.variant_count)],
            ['Verdict', `${category.validated_count ?? 0} validated, ${category.discovered_count ?? 0} discovered, ${category.rejected_count ?? 0} rejected`],
            ['Compatible', `${category.compatible_count}/${category.variant_count}`],
          ];
          return (
            <div key={category.category_key}>
              <button className="w-full p-4 text-left" aria-expanded={expanded} onClick={() => onToggle(category.category_key)}>
                <div className="flex justify-between gap-3 mb-3">
                  <span><span className="text-zinc-500 font-mono mr-2">{(page - 1) * pageSize + index + 1}</span><CategoryName category={category} /></span>
                  <span className="text-zinc-500">{expanded ? '⌃' : '⌄'}</span>
                </div>
                <div className="space-y-2">
                  {rows.map(([label, value]) => (
                    <div key={label} className="flex justify-between gap-3">
                      <span className="text-xs uppercase tracking-wider text-ralph-muted">{label}</span>
                      <span className="text-sm text-right text-zinc-300">{value}</span>
                    </div>
                  ))}
                </div>
              </button>
              {expanded && <CategoryDetails category={category} mobile />}
            </div>
          );
        })}
      </div>
    </div>
  );
}
