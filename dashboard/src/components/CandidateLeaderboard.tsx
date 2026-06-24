'use client';

/**
 * CandidateLeaderboard — #773 (wave 3/5 of #769).
 *
 * Renders the #772 `/api/leaderboard/candidates` rows: ONE row per
 * (winner_id, firm), NOT collapsed to the category-best winner. Each row carries
 * a gate-status chip strip (GateChips) so gate-validated non-leaders — the rows
 * the category-best collapse structurally hid — are visible and filterable.
 */

import { useRouter } from 'next/navigation';
import type { CandidateEntry } from '@/lib/api';
import GateChips from './GateChips';

interface SortConfig {
  key: string;
  order: 'asc' | 'desc';
}

interface CandidateLeaderboardProps {
  candidates: CandidateEntry[];
  loading: boolean;
  page: number;
  pageSize: number;
  sortConfig?: SortConfig;
  onSort?: (key: string) => void;
}

function SortIndicator({ active, order }: { active: boolean; order: 'asc' | 'desc' }) {
  if (!active) {
    return (
      <svg className="w-3 h-3 ml-1 inline opacity-30" fill="none" stroke="currentColor" viewBox="0 0 24 24">
        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M7 16V4m0 0L3 8m4-4l4 4m6 0v12m0 0l4-4m-4 4l-4-4" />
      </svg>
    );
  }
  return (
    <svg className="w-3 h-3 ml-1 inline text-ralph-accent" fill="none" stroke="currentColor" viewBox="0 0 24 24">
      <path
        strokeLinecap="round"
        strokeLinejoin="round"
        strokeWidth={2}
        d={order === 'desc' ? 'M19 14l-7 7m0 0l-7-7m7 7V3' : 'M5 10l7-7m0 0l7 7m-7-7v18'}
      />
    </svg>
  );
}

function SortableTh({
  label,
  sortKey,
  sortConfig,
  onSort,
  align = 'left',
}: {
  label: string;
  sortKey: string;
  sortConfig?: SortConfig;
  onSort?: (key: string) => void;
  align?: 'left' | 'right';
}) {
  const isActive = sortConfig?.key === sortKey;
  const canSort = !!onSort;
  return (
    <th
      className={`px-3 py-3 text-${align} text-xs font-semibold uppercase tracking-wider text-ralph-muted ${
        canSort ? 'cursor-pointer hover:text-ralph-text transition-colors' : ''
      }`}
      onClick={canSort ? () => onSort!(sortKey) : undefined}
    >
      <span className={`inline-flex items-center ${align === 'right' ? 'justify-end' : ''}`}>
        {label}
        {canSort && <SortIndicator active={isActive} order={sortConfig?.order || 'desc'} />}
      </span>
    </th>
  );
}

function fmtNum(v: number | null | undefined, digits = 1): string {
  return v != null && Number.isFinite(Number(v)) ? Number(v).toFixed(digits) : '–';
}

export default function CandidateLeaderboard({
  candidates,
  loading,
  page,
  pageSize,
  sortConfig,
  onSort,
}: CandidateLeaderboardProps) {
  const router = useRouter();

  if (loading) {
    return (
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="flex items-center justify-center py-12 text-ralph-muted">
          <div className="w-5 h-5 border-2 border-ralph-accent border-t-transparent rounded-full animate-spin mr-3" />
          Loading candidates...
        </div>
      </div>
    );
  }

  if (candidates.length === 0) {
    return (
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="flex items-center justify-center py-12 text-ralph-muted">
          No candidates match the selected gate filters
        </div>
      </div>
    );
  }

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
      {/* Desktop table — hidden below lg */}
      <div className="hidden lg:block overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-ralph-border bg-ralph-bg/50">
              <th className="px-3 py-3 text-left text-xs font-semibold uppercase tracking-wider text-ralph-muted w-12">#</th>
              <SortableTh label="Name" sortKey="winner_name" sortConfig={sortConfig} onSort={onSort} />
              <th className="px-3 py-3 text-left text-xs font-semibold uppercase tracking-wider text-ralph-muted">Strategy</th>
              <th className="px-3 py-3 text-left text-xs font-semibold uppercase tracking-wider text-ralph-muted">Instrument</th>
              <th className="px-3 py-3 text-left text-xs font-semibold uppercase tracking-wider text-ralph-muted">Firm</th>
              <SortableTh label="Eval" sortKey="eval_score" sortConfig={sortConfig} onSort={onSort} align="right" />
              <SortableTh label="PA" sortKey="pa_score" sortConfig={sortConfig} onSort={onSort} align="right" />
              <SortableTh label="PF" sortKey="profit_factor" sortConfig={sortConfig} onSort={onSort} align="right" />
              <SortableTh label="TPD" sortKey="tpd" sortConfig={sortConfig} onSort={onSort} align="right" />
              <SortableTh label="Seats" sortKey="live_seat_count" sortConfig={sortConfig} onSort={onSort} align="right" />
              <th className="px-3 py-3 text-left text-xs font-semibold uppercase tracking-wider text-ralph-muted">Gates</th>
            </tr>
          </thead>
          <tbody>
            {candidates.map((c, idx) => (
              <tr
                key={`${c.winner_id}-${c.firm}-${c.account_size ?? 'na'}`}
                onClick={() => router.push(`/explorer/${c.winner_id}`)}
                className="border-b border-ralph-border/30 hover:bg-ralph-bg/50 cursor-pointer transition-colors"
              >
                <td className="px-3 py-3 text-ralph-muted font-mono">{(page - 1) * pageSize + idx + 1}</td>
                <td className="px-3 py-3 font-medium text-ralph-text">{c.winner_name || c.strategy_type_id}</td>
                <td className="px-3 py-3 text-ralph-muted">{c.strategy_type_id}</td>
                <td className="px-3 py-3 text-ralph-muted">{c.instrument_id.replace('.v.0', '')}</td>
                <td className="px-3 py-3">
                  <span className="text-xs px-2 py-0.5 rounded bg-ralph-bg text-ralph-text font-medium capitalize">{c.firm}</span>
                </td>
                <td className="px-3 py-3 text-right font-mono text-blue-400">{fmtNum(c.eval_score)}</td>
                <td className="px-3 py-3 text-right font-mono text-green-400">{fmtNum(c.pa_score)}</td>
                <td className="px-3 py-3 text-right font-mono text-ralph-muted">{fmtNum(c.profit_factor, 2)}</td>
                <td className="px-3 py-3 text-right font-mono text-ralph-muted">{fmtNum(c.gates.daily.tpd, 2)}</td>
                <td className="px-3 py-3 text-right font-mono text-ralph-muted">{c.live_seat_count || 0}</td>
                <td className="px-3 py-3" onClick={(e) => e.stopPropagation()}>
                  <GateChips gates={c.gates} size="xs" />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Mobile cards — gate chips front and centre */}
      <div className="lg:hidden divide-y divide-ralph-border">
        {candidates.map((c, idx) => (
          <div
            key={`${c.winner_id}-${c.firm}-${c.account_size ?? 'na'}`}
            onClick={() => router.push(`/explorer/${c.winner_id}`)}
            className="p-4 space-y-2 cursor-pointer active:bg-ralph-bg transition-colors"
          >
            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-2 min-w-0">
                <span className="text-zinc-500 font-mono text-sm shrink-0">{(page - 1) * pageSize + idx + 1}</span>
                <span className="font-medium text-ralph-text truncate">{c.winner_name || c.strategy_type_id}</span>
              </div>
              <span className="text-xs px-2 py-0.5 rounded bg-ralph-bg text-ralph-text font-medium capitalize shrink-0">{c.firm}</span>
            </div>
            <div className="text-xs text-ralph-muted">
              {c.strategy_type_id} · {c.instrument_id.replace('.v.0', '')}
            </div>
            <div className="flex items-center gap-4 text-sm font-mono">
              <span className="text-blue-400">Eval {fmtNum(c.eval_score)}</span>
              <span className="text-green-400">PA {fmtNum(c.pa_score)}</span>
              <span className="text-ralph-muted">PF {fmtNum(c.profit_factor, 2)}</span>
              {c.live_seat_count > 0 && <span className="text-ralph-muted">{c.live_seat_count} seat{c.live_seat_count > 1 ? 's' : ''}</span>}
            </div>
            {/* stopPropagation so tapping a chip (to read its tooltip) doesn't navigate,
                matching the desktop table's gate cell. */}
            <div onClick={(e) => e.stopPropagation()}>
              <GateChips gates={c.gates} size="xs" />
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
