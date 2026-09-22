'use client';

import { useEffect, useState, useCallback } from 'react';
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query';
import { api, PropFarmAccount, PropFarmSummary, PropFarmPayout, PropFarmDecision, PayoutEligibility } from '@/lib/api';
import AddPayoutModal from '@/components/AddPayoutModal';
import PropFarmActivationModal from '@/components/PropFarmActivationModal';
import AddDecisionModal from '@/components/AddDecisionModal';
import { POLL_ACCOUNT_MS } from '@/lib/poll-policy';
import { queryKeys } from '@/lib/query-keys';

type SortField = 'sim_account_name' | 'account_name' | 'firm' | 'account_size' | 'strategy_type' | 'instrument' | 'status' | 'eval_cost' | 'total_payouts' | 'net_pnl' | 'eval_start_date';
type SortOrder = 'asc' | 'desc';

const FIRMS = ['apex', 'tradeify', 'mffu', 'bulenox', 'lucid', 'blusky', 'goat', 'tradeday', 'blueguardian'] as const;
const STATUSES = ['eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'blown', 'payout_received', 'closed'] as const;

// Statuses excluded by the synthetic 'active' filter — an account is "active"
// when it is neither closed nor blown (i.e. a live eval or PA we still care about).
const INACTIVE_STATUSES = new Set<string>(['blown', 'closed']);

const FIRM_COLORS: Record<string, string> = {
  apex: 'bg-blue-500/20 text-blue-400 border-blue-500/30',
  tradeify: 'bg-purple-500/20 text-purple-400 border-purple-500/30',
  mffu: 'bg-amber-500/20 text-amber-400 border-amber-500/30',
  bulenox: 'bg-emerald-500/20 text-emerald-400 border-emerald-500/30',
  lucid: 'bg-cyan-500/20 text-cyan-400 border-cyan-500/30',
  blusky: 'bg-indigo-500/20 text-indigo-400 border-indigo-500/30',
  goat: 'bg-orange-500/20 text-orange-400 border-orange-500/30',
  tradeday: 'bg-teal-500/20 text-teal-400 border-teal-500/30',
  blueguardian: 'bg-rose-500/20 text-rose-400 border-rose-500/30',
};

const STATUS_COLORS: Record<string, string> = {
  eval: 'bg-yellow-500/20 text-yellow-400 border-yellow-500/30',
  eval_passed: 'bg-green-500/20 text-green-400 border-green-500/30',
  pa_pending: 'bg-orange-500/20 text-orange-400 border-orange-500/30',
  pa_active: 'bg-blue-500/20 text-blue-400 border-blue-500/30',
  funded: 'bg-emerald-500/20 text-emerald-400 border-emerald-500/30',
  blown: 'bg-red-500/20 text-red-400 border-red-500/30',
  payout_received: 'bg-cyan-500/20 text-cyan-400 border-cyan-500/30',
  closed: 'bg-gray-500/20 text-gray-400 border-gray-500/30',
};


const PAYOUT_VERDICT_COLORS: Record<PayoutEligibility['effective_verdict'], string> = {
  eligible: 'bg-green-500/20 text-green-400 border-green-500/30',
  not_eligible: 'bg-amber-500/20 text-amber-400 border-amber-500/30',
  cannot_determine: 'bg-gray-500/20 text-gray-400 border-gray-500/30',
  unknown: 'bg-red-500/20 text-red-400 border-red-500/30',
};

function formatStatus(status: string): string {
  return status.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
}

// Postgres DATE columns serialize as full ISO timestamps ('2026-07-23T00:00:00.000Z').
// Render the calendar day only. Never Date-parse these: they carry no time zone
// intent, and local-time parsing would shift the day backwards west of UTC.
function formatDateOnly(value: string | null | undefined): string {
  if (!value) return '—';
  return value.slice(0, 10);
}

// Render a UTC timestamp as a coarse relative time ("2d ago", "3h ago", "just now").
// Returns '—' for nullish input. Negative deltas (server clock skew) render as 'just now'.
function formatRelativeTime(dateStr: string | null | undefined): string {
  if (!dateStr) return '—';
  const then = new Date(dateStr).getTime();
  if (!Number.isFinite(then)) return '—';
  const diffMs = Date.now() - then;
  if (diffMs < 60_000) return 'just now';
  const mins = Math.floor(diffMs / 60_000);
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  return `${days}d ago`;
}

// True when balance_updated_at is older than 24 hours. Used to amber-color
// the relative-time label on the prop-farm dashboard so stale balances are
// visually distinct from fresh ones written by the Mon–Fri 20:05 UTC cron
// (scripts/update_prop_farm_balances.py, issue #177).
function isBalanceStale(dateStr: string | null | undefined): boolean {
  if (!dateStr) return false;
  const then = new Date(dateStr).getTime();
  if (!Number.isFinite(then)) return false;
  return Date.now() - then > 86_400_000;
}

// Color the drawdown_remaining number:
//   < $500   → red    (about to blow)
//   < $1000  → yellow (close to the rails)
//   else     → green
function drawdownColor(remaining: number): string {
  if (remaining < 500) return 'text-red-400';
  if (remaining < 1000) return 'text-yellow-400';
  return 'text-ralph-success';
}

function StatCard({ label, value, subValue, color }: { label: string; value: string | number; subValue?: string; color?: string }) {
  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <div className="text-ralph-muted text-xs uppercase tracking-wide">{label}</div>
      <div className={`text-2xl font-bold mt-1 ${color || 'text-ralph-text'}`}>{value}</div>
      {subValue && <div className="text-ralph-muted text-sm mt-1">{subValue}</div>}
    </div>
  );
}

function Badge({ text, colorClass }: { text: string; colorClass: string }) {
  return (
    <span className={`inline-block px-2 py-0.5 text-xs font-medium rounded border ${colorClass}`}>
      {text}
    </span>
  );
}

function FirmCard({ firm, invested, payouts, net_pnl, total_accounts, active_accounts }: {
  firm: string; invested: number; payouts: number; net_pnl: number; total_accounts: number; active_accounts: number;
}) {
  const pnlColor = net_pnl >= 0 ? 'text-ralph-success' : 'text-red-400';
  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <div className="flex items-center justify-between mb-3">
        <Badge text={firm.toUpperCase()} colorClass={FIRM_COLORS[firm] || 'bg-gray-500/20 text-gray-400 border-gray-500/30'} />
        <span className="text-ralph-muted text-xs">{active_accounts}/{total_accounts} active</span>
      </div>
      <div className="grid grid-cols-3 gap-2 text-sm">
        <div>
          <div className="text-ralph-muted text-xs">Invested</div>
          <div className="text-ralph-text font-medium">${invested.toLocaleString()}</div>
        </div>
        <div>
          <div className="text-ralph-muted text-xs">Payouts</div>
          <div className="text-ralph-text font-medium">${payouts.toLocaleString()}</div>
        </div>
        <div>
          <div className="text-ralph-muted text-xs">Net P&L</div>
          <div className={`font-medium ${pnlColor}`}>
            {net_pnl >= 0 ? '+' : ''}${net_pnl.toLocaleString()}
          </div>
        </div>
      </div>
    </div>
  );
}

function SortableHeader({ label, field, sortField, sortOrder, onSort }: {
  label: string; field: SortField; sortField: SortField; sortOrder: SortOrder;
  onSort: (field: SortField) => void;
}) {
  const isActive = sortField === field;
  return (
    <th
      className="px-4 py-2 cursor-pointer hover:text-ralph-text select-none"
      onClick={() => onSort(field)}
    >
      <div className="flex items-center gap-1">
        {label}
        {isActive && (
          <span className="text-ralph-accent">{sortOrder === 'asc' ? '\u25B2' : '\u25BC'}</span>
        )}
      </div>
    </th>
  );
}

async function fetchPropFarmBundle(
  filter: { filterFirm: string; filterStatus: string },
  signal?: AbortSignal,
) {
  const init = signal ? { signal } : undefined;
  const [summary, accounts, payouts, decisions, payoutEligibility] = await Promise.all([
    api.propFarmSummary(init),
    // 'active' is a client-side composite (not-closed, not-blown), so it is
    // never sent to the API as a status — we fetch all and filter locally.
    api.propFarmAccounts({
      status: (filter.filterStatus && filter.filterStatus !== 'active') ? filter.filterStatus : undefined,
      firm: filter.filterFirm || undefined,
    }, init),
    api.propFarmPayouts(init),
    api.propFarmDecisions(init),
    api.propFarmPayoutEligibility(init),
  ]);
  return { summary, accounts, payouts, decisions, payoutEligibility };
}

export default function PropFarmPage() {
  const queryClient = useQueryClient();
  const [filterFirm, setFilterFirm] = useState<string>('');
  // Default to 'active' — the synthetic filter showing every account that is
  // NOT closed or blown (current evals + PAs). This is the most relevant view
  // most of the time, so it is the page default.
  const [filterStatus, setFilterStatus] = useState<string>('active');
  const [sortField, setSortField] = useState<SortField>('eval_start_date');
  const [sortOrder, setSortOrder] = useState<SortOrder>('desc');
  const [showPayoutModal, setShowPayoutModal] = useState(false);
  const [showDecisionModal, setShowDecisionModal] = useState(false);
  const [showActivationModal, setShowActivationModal] = useState(false);

  const filter = { filterFirm, filterStatus };
  const farmQuery = useQuery({
    queryKey: queryKeys.propFarm(filter),
    queryFn: ({ signal }) => fetchPropFarmBundle(filter, signal),
    refetchInterval: POLL_ACCOUNT_MS,
    refetchIntervalInBackground: false,
    placeholderData: keepPreviousData,
  });
  const summary: PropFarmSummary | null = farmQuery.data?.summary ?? null;
  const accounts: PropFarmAccount[] = farmQuery.data?.accounts ?? [];
  const payouts: PropFarmPayout[] = farmQuery.data?.payouts ?? [];
  const decisions: PropFarmDecision[] = farmQuery.data?.decisions ?? [];
  const payoutEligibility: PayoutEligibility[] = farmQuery.data?.payoutEligibility ?? [];
  const loading = farmQuery.isPending && !farmQuery.data;

  // A committed fast activation changes both the PFA table and live assignment
  // inventory. Refetch the former and invalidate/cache-refresh the latter so
  // other mounted live views do not retain a stale assignment picture.
  const handleActivationCommitted = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: ['prop-farm'] });
    const [, liveStrategies] = await Promise.all([farmQuery.refetch(), api.liveStrategies()]);
    queryClient.setQueryData(queryKeys.liveStrategies, liveStrategies);
    await queryClient.invalidateQueries({ queryKey: queryKeys.liveStrategies });
  }, [farmQuery, queryClient]);

  // Fetch all accounts (unfiltered) for the payout modal's account dropdown
  // so users can record payouts against any account regardless of current filter.
  const [allAccounts, setAllAccounts] = useState<PropFarmAccount[]>([]);
  useEffect(() => {
    api.propFarmAccounts().then(setAllAccounts).catch((e) => console.error('Failed to fetch all accounts:', e));
  }, []);

  const handleCreatePayout = useCallback(async (data: {
    account_id: number;
    amount: number;
    payout_date: string;
    processing_days?: number;
    notes?: string;
  }) => {
    await api.propFarmCreatePayout(data);
    await farmQuery.refetch();
  }, [farmQuery]);

  const handleCreateDecision = useCallback(async (data: {
    decision_date: string;
    accounts_purchased: number;
    total_spent: number;
    strategies_selected: unknown;
    rationale?: string;
    portfolio_status: unknown;
  }) => {
    await api.propFarmCreateDecision(data as Partial<PropFarmDecision>);
    await farmQuery.refetch();
  }, [farmQuery]);

  // Manual balance sync — open a prompt, validate the entered number, PATCH, refresh.
  // Issue #101 / Option D: simplest reliable path until firm APIs/scrapers exist.
  const handleBalanceUpdate = useCallback(async (accountId: number) => {
    const input = window.prompt('Enter current account balance:');
    if (input === null) return;
    const balance = parseFloat(input);
    if (isNaN(balance)) { alert('Invalid number'); return; }
    try {
      await api.propFarmPatchBalance(accountId, balance);
      await farmQuery.refetch();
    } catch {
      alert('Failed to update balance');
    }
  }, [farmQuery]);

  const handleSort = (field: SortField) => {
    if (sortField === field) {
      setSortOrder(prev => prev === 'asc' ? 'desc' : 'asc');
    } else {
      setSortField(field);
      setSortOrder('desc');
    }
  };

  // Apply the synthetic 'active' filter client-side (the API was queried
  // without a status when 'active' is selected). All other statuses are
  // already server-filtered, so this is a pass-through for them.
  const visibleAccounts = filterStatus === 'active'
    ? accounts.filter((a) => !INACTIVE_STATUSES.has(a.status))
    : accounts;

  const sortedAccounts = [...visibleAccounts].sort((a, b) => {
    const mult = sortOrder === 'asc' ? 1 : -1;
    const aVal = getFieldValue(a, sortField);
    const bVal = getFieldValue(b, sortField);

    if (aVal === null || aVal === undefined) return 1;
    if (bVal === null || bVal === undefined) return -1;
    if (typeof aVal === 'string' && typeof bVal === 'string') {
      return mult * aVal.localeCompare(bVal);
    }
    return mult * ((aVal as number) - (bVal as number));
  });

  // snapshot_date is a postgres DATE, which the API serializes as a full ISO
  // timestamp ('2026-07-23T00:00:00.000Z'). Show just the calendar day.
  const payoutSnapshotDates = Array.from(
    new Set(payoutEligibility.map((row) => formatDateOnly(row.snapshot_date)))
  ).sort();

  if (loading) {
    return <div className="text-ralph-muted">Loading prop farm data...</div>;
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between gap-4 flex-wrap">
        <h1 className="text-2xl font-bold text-ralph-text">Prop Farm Portfolio</h1>
        <div className="flex items-center gap-2">
          <a
            href="/leaderboard?view=opportunities"
            className="px-3 py-1.5 text-sm bg-ralph-bg border border-ralph-accent/50 text-ralph-accent rounded hover:bg-ralph-accent/10"
          >
            Next-account opportunities
          </a>
          <button
            onClick={() => setShowActivationModal(true)}
            className="px-3 py-1.5 text-sm bg-ralph-accent text-white rounded hover:bg-ralph-accent/80"
          >
            Register &amp; activate account
          </button>
          <button
            onClick={() => setShowPayoutModal(true)}
            className="px-3 py-1.5 text-sm bg-ralph-bg border border-ralph-border text-ralph-text rounded hover:bg-ralph-border/40"
          >
            + Add Payout
          </button>
          <button
            onClick={() => setShowDecisionModal(true)}
            className="px-3 py-1.5 text-sm bg-ralph-bg border border-ralph-border text-ralph-text rounded hover:bg-ralph-border/40"
          >
            + Add Decision
          </button>
        </div>
      </div>

      {/* Summary Cards */}
      {summary && (
        <>
          <div className="grid grid-cols-2 md:grid-cols-5 gap-4">
            <StatCard
              label="Total Invested"
              value={`$${summary.total_invested.toLocaleString()}`}
            />
            <StatCard
              label="Total Payouts"
              value={`$${summary.total_payouts.toLocaleString()}`}
              color="text-ralph-success"
            />
            <StatCard
              label="Net P&L"
              value={`${summary.net_pnl >= 0 ? '+' : ''}$${summary.net_pnl.toLocaleString()}`}
              color={summary.net_pnl >= 0 ? 'text-ralph-success' : 'text-red-400'}
            />
            <StatCard
              label="ROI"
              value={`${summary.roi_pct >= 0 ? '+' : ''}${summary.roi_pct.toFixed(1)}%`}
              color={summary.roi_pct >= 0 ? 'text-ralph-success' : 'text-red-400'}
            />
            <StatCard
              label="Active Accounts"
              value={summary.active_accounts}
              subValue={`${summary.total_accounts} total`}
            />
          </div>

          {/* Per-Firm Breakdown */}
          {summary.firm_breakdown.length > 0 && (
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
              {summary.firm_breakdown.map((fb) => (
                <FirmCard key={fb.firm} {...fb} />
              ))}
            </div>
          )}
        </>
      )}

      {/* Payout Eligibility Section */}
      <div className="space-y-3">
        <div className="flex items-center justify-between gap-4 flex-wrap">
          <h2 className="text-lg font-semibold text-ralph-text">Payout Eligibility</h2>
          <span className="text-ralph-muted text-sm">
            Snapshot: {payoutSnapshotDates.length > 0 ? payoutSnapshotDates.join(', ') : '—'}
          </span>
        </div>
        <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
          <div className="hidden lg:block">
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="text-left text-ralph-muted border-b border-ralph-border">
                    <th className="px-4 py-2">Account</th>
                    <th className="px-4 py-2">Firm</th>
                    <th className="px-4 py-2">Verdict</th>
                    <th className="px-4 py-2">Withdrawable</th>
                    <th className="px-4 py-2">Binding Constraint</th>
                    <th className="px-4 py-2">Next Eligible</th>
                    <th className="px-4 py-2">Data Quality</th>
                  </tr>
                </thead>
                <tbody>
                  {payoutEligibility.length === 0 ? (
                    <tr>
                      <td colSpan={7} className="px-4 py-8 text-center text-ralph-muted">
                        No payout eligibility snapshots available yet.
                      </td>
                    </tr>
                  ) : (
                    payoutEligibility.map((row) => (
                      <tr key={row.account_id} className="border-b border-ralph-border/50 hover:bg-ralph-bg/50 align-top">
                        <td className="px-4 py-2 text-ralph-text font-mono text-xs">{row.account_name || `#${row.account_id}`}</td>
                        <td className="px-4 py-2"><Badge text={row.firm.toUpperCase()} colorClass={FIRM_COLORS[row.firm] || ''} /></td>
                        <td className="px-4 py-2">
                          <div className="flex flex-wrap items-center gap-1">
                            <Badge text={formatStatus(row.effective_verdict)} colorClass={PAYOUT_VERDICT_COLORS[row.effective_verdict]} />
                            {row.stale && (
                              <>
                                <span className="text-xs font-medium text-amber-400">STALE {row.snapshot_age_days ?? '?'}d</span>
                                <span className="text-xs text-ralph-muted">was: {row.verdict}</span>
                              </>
                            )}
                          </div>
                        </td>
                        <td className="px-4 py-2 text-ralph-success font-medium">
                          {row.withdrawable_amount != null ? `$${Number(row.withdrawable_amount).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : '—'}
                        </td>
                        <td className="px-4 py-2 text-ralph-muted text-xs max-w-md">{row.binding_constraint_detail || row.binding_constraint || '—'}</td>
                        <td className="px-4 py-2 text-ralph-muted">{formatDateOnly(row.next_eligible_date)}</td>
                        <td className="px-4 py-2">
                          {row.data_quality_flags && row.data_quality_flags.length > 0 && (
                            <div className="flex flex-wrap gap-1">
                              {row.data_quality_flags.map((flag) => <span key={flag} className="px-1.5 py-0.5 text-xs text-ralph-muted bg-ralph-bg border border-ralph-border rounded">{flag}</span>)}
                            </div>
                          )}
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </div>
          <div className="lg:hidden">
            {payoutEligibility.length === 0 ? (
              <div className="px-4 py-8 text-center text-ralph-muted">No payout eligibility snapshots available yet.</div>
            ) : (
              <div className="divide-y divide-ralph-border">
                {payoutEligibility.map((row) => (
                  <div key={row.account_id} className="p-4">
                    <div className="flex items-start justify-between gap-3 mb-2">
                      <div className="text-ralph-text font-mono text-sm font-medium">{row.account_name || `#${row.account_id}`}</div>
                      <div className="flex flex-wrap items-center justify-end gap-1">
                        <Badge text={formatStatus(row.effective_verdict)} colorClass={PAYOUT_VERDICT_COLORS[row.effective_verdict]} />
                        {row.stale && (
                          <>
                            <span className="text-xs font-medium text-amber-400">STALE {row.snapshot_age_days ?? '?'}d</span>
                            <span className="text-xs text-ralph-muted">was: {row.verdict}</span>
                          </>
                        )}
                      </div>
                    </div>
                    <div className="flex items-center gap-2 mb-3">
                      <Badge text={row.firm.toUpperCase()} colorClass={FIRM_COLORS[row.firm] || ''} />
                      <span className="text-ralph-success text-sm font-medium">
                        {row.withdrawable_amount != null ? `$${Number(row.withdrawable_amount).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : '—'}
                      </span>
                    </div>
                    <div className="space-y-2">
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Binding Constraint</div>
                        <div className="text-sm min-w-0 break-words text-right text-ralph-muted">{row.binding_constraint_detail || row.binding_constraint || '—'}</div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Next Eligible</div>
                        <div className="text-sm min-w-0 break-words text-right text-ralph-muted">{formatDateOnly(row.next_eligible_date)}</div>
                      </div>
                      {row.data_quality_flags && row.data_quality_flags.length > 0 && (
                        <div className="flex items-start justify-between gap-3">
                          <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Data Quality</div>
                          <div className="flex flex-wrap justify-end gap-1">
                            {row.data_quality_flags.map((flag) => <span key={flag} className="px-1.5 py-0.5 text-xs text-ralph-muted bg-ralph-bg border border-ralph-border rounded">{flag}</span>)}
                          </div>
                        </div>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Filters */}
      <div className="flex items-center gap-4">
        <div>
          <label className="text-xs text-ralph-muted uppercase tracking-wide mr-2">Firm</label>
          <select
            value={filterFirm}
            onChange={(e) => { setFilterFirm(e.target.value); }}
            className="bg-ralph-bg border border-ralph-border rounded px-2 py-1 text-sm text-ralph-text focus:outline-none focus:ring-1 focus:ring-ralph-accent"
          >
            <option value="">All Firms</option>
            {FIRMS.map(f => <option key={f} value={f}>{f.toUpperCase()}</option>)}
          </select>
        </div>
        <div>
          <label className="text-xs text-ralph-muted uppercase tracking-wide mr-2">Status</label>
          <select
            value={filterStatus}
            onChange={(e) => { setFilterStatus(e.target.value); }}
            className="bg-ralph-bg border border-ralph-border rounded px-2 py-1 text-sm text-ralph-text focus:outline-none focus:ring-1 focus:ring-ralph-accent"
          >
            <option value="active">Active (Evals + PAs)</option>
            <option value="">All Statuses</option>
            {STATUSES.map(s => <option key={s} value={s}>{formatStatus(s)}</option>)}
          </select>
        </div>
        <div className="text-ralph-muted text-sm ml-auto">
          {visibleAccounts.length} account{visibleAccounts.length !== 1 ? 's' : ''}
        </div>
      </div>

      {/* Account Table */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="hidden lg:block">
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-ralph-muted border-b border-ralph-border">
                  <SortableHeader label="Copy From (Sim)" field="sim_account_name" sortField={sortField} sortOrder={sortOrder} onSort={handleSort} />
                  <SortableHeader label="Copy To (Firm Account)" field="account_name" sortField={sortField} sortOrder={sortOrder} onSort={handleSort} />
                  <SortableHeader label="Firm" field="firm" sortField={sortField} sortOrder={sortOrder} onSort={handleSort} />
                  <SortableHeader label="Size" field="account_size" sortField={sortField} sortOrder={sortOrder} onSort={handleSort} />
                  <SortableHeader label="Strategy" field="strategy_type" sortField={sortField} sortOrder={sortOrder} onSort={handleSort} />
                  <SortableHeader label="Instrument" field="instrument" sortField={sortField} sortOrder={sortOrder} onSort={handleSort} />
                  <SortableHeader label="Status" field="status" sortField={sortField} sortOrder={sortOrder} onSort={handleSort} />
                  <SortableHeader label="Cost" field="eval_cost" sortField={sortField} sortOrder={sortOrder} onSort={handleSort} />
                  <th className="px-4 py-2">Balance</th>
                  <th className="px-4 py-2">Drawdown Left</th>
                  <SortableHeader label="Payouts" field="total_payouts" sortField={sortField} sortOrder={sortOrder} onSort={handleSort} />
                  <th className="px-4 py-2">Net P&L</th>
                  <SortableHeader label="Start" field="eval_start_date" sortField={sortField} sortOrder={sortOrder} onSort={handleSort} />
                </tr>
              </thead>
              <tbody>
                {sortedAccounts.length === 0 ? (
                  <tr>
                    <td colSpan={13} className="px-4 py-8 text-center text-ralph-muted">
                      No prop farm accounts found. Add your first account to get started.
                    </td>
                  </tr>
                ) : (
                  sortedAccounts.map((acct) => {
                    const totalCost = (Number(acct.eval_cost) || 0) + (Number(acct.activation_cost) || 0);
                    const netPnl = Number(acct.total_payouts) - totalCost;
                    const pnlColor = netPnl > 0 ? 'text-ralph-success' : netPnl < 0 ? 'text-red-400' : 'text-ralph-muted';

                    return (
                      <tr key={acct.id} className="border-b border-ralph-border/50 hover:bg-ralph-bg/50">
                        <td className="px-4 py-2 text-ralph-text font-mono text-xs">
                          {acct.sim_account_name || <span className="text-ralph-muted">—</span>}
                        </td>
                        <td className="px-4 py-2 text-ralph-text font-mono text-xs">
                          {acct.account_name || `#${acct.id}`}
                        </td>
                        <td className="px-4 py-2">
                          <Badge text={acct.firm.toUpperCase()} colorClass={FIRM_COLORS[acct.firm] || ''} />
                        </td>
                        <td className="px-4 py-2 text-ralph-text">
                          ${acct.account_size.toLocaleString()}
                        </td>
                        <td className="px-4 py-2">
                          {acct.winner_id ? (
                            <a href={`/explorer/${acct.winner_id}`} className="text-ralph-accent hover:underline">
                              {acct.winner_name || acct.strategy_type || '-'}
                            </a>
                          ) : (
                            <span className="text-ralph-muted">{acct.strategy_type || '-'}</span>
                          )}
                        </td>
                        <td className="px-4 py-2 text-ralph-muted">
                          {acct.instrument || '-'}
                        </td>
                        <td className="px-4 py-2">
                          <Badge text={formatStatus(acct.status)} colorClass={STATUS_COLORS[acct.status] || ''} />
                        </td>
                        <td className="px-4 py-2 text-ralph-text">
                          {totalCost > 0 ? `$${totalCost.toFixed(0)}` : '-'}
                        </td>
                        <td className="px-4 py-2">
                          <div className="flex items-center gap-2">
                            <div>
                              <div className="text-ralph-text">
                                {acct.current_balance != null
                                  ? `$${Number(acct.current_balance).toLocaleString()}`
                                  : <span className="text-ralph-muted">—</span>}
                              </div>
                              {acct.balance_updated_at && (
                                <div className={`text-xs ${isBalanceStale(acct.balance_updated_at) ? 'text-amber-400' : 'text-ralph-muted'}`}>
                                  {formatRelativeTime(acct.balance_updated_at)}
                                </div>
                              )}
                            </div>
                            <button
                              onClick={() => handleBalanceUpdate(acct.id)}
                              title="Update balance"
                              className="text-ralph-muted hover:text-ralph-accent text-xs px-1"
                            >
                              ✎
                            </button>
                          </div>
                        </td>
                        <td className="px-4 py-2">
                          {acct.drawdown_remaining != null ? (
                            <span className={`font-medium ${drawdownColor(Number(acct.drawdown_remaining))}`}>
                              ${Number(acct.drawdown_remaining).toFixed(0)}
                            </span>
                          ) : (
                            <span className="text-ralph-muted">—</span>
                          )}
                        </td>
                        <td className="px-4 py-2 text-ralph-text">
                          {Number(acct.total_payouts) > 0 ? `$${Number(acct.total_payouts).toLocaleString()}` : '-'}
                        </td>
                        <td className={`px-4 py-2 font-medium ${pnlColor}`}>
                          {totalCost > 0 ? `${netPnl >= 0 ? '+' : ''}$${netPnl.toFixed(0)}` : '-'}
                        </td>
                        <td className="px-4 py-2 text-ralph-muted">
                          {acct.eval_start_date ? new Date(acct.eval_start_date).toLocaleDateString() : '-'}
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
        <div className="lg:hidden">
          {sortedAccounts.length === 0 ? (
            <div className="px-4 py-8 text-center text-ralph-muted">
              No prop farm accounts found. Add your first account to get started.
            </div>
          ) : (
            <div className="divide-y divide-ralph-border">
              {sortedAccounts.map((acct) => {
                const totalCost = (Number(acct.eval_cost) || 0) + (Number(acct.activation_cost) || 0);
                const netPnl = Number(acct.total_payouts) - totalCost;
                const pnlColor = netPnl > 0 ? 'text-ralph-success' : netPnl < 0 ? 'text-red-400' : 'text-ralph-muted';

                return (
                  <div key={acct.id} className="p-4">
                    <div className="flex items-start justify-between gap-3 mb-2">
                      <div className="text-ralph-text font-mono text-sm font-medium">
                        {acct.account_name || `#${acct.id}`}
                      </div>
                      <Badge text={formatStatus(acct.status)} colorClass={STATUS_COLORS[acct.status] || ''} />
                    </div>
                    <div className="flex items-center gap-2 mb-3">
                      <Badge text={acct.firm.toUpperCase()} colorClass={FIRM_COLORS[acct.firm] || ''} />
                      <span className="text-ralph-muted text-xs">${acct.account_size.toLocaleString()}</span>
                    </div>
                    <div className="space-y-2">
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Copy To</div>
                        <div className="text-sm min-w-0 break-words text-right font-mono text-xs">
                          {acct.account_name || `#${acct.id}`}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Copy From</div>
                        <div className="text-sm min-w-0 break-words text-right font-mono text-xs">
                          {acct.sim_account_name || <span className="text-ralph-muted">—</span>}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Strategy</div>
                        <div className="text-sm min-w-0 break-words text-right">
                          {acct.winner_id ? (
                            <a href={`/explorer/${acct.winner_id}`} className="text-ralph-accent hover:underline">
                              {acct.winner_name || acct.strategy_type || '-'}
                            </a>
                          ) : (
                            <span className="text-ralph-muted">{acct.strategy_type || '-'}</span>
                          )}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Instrument</div>
                        <div className="text-sm min-w-0 break-words text-right">
                          <span className="text-ralph-muted">{acct.instrument || '-'}</span>
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Cost</div>
                        <div className="text-sm min-w-0 break-words text-right">
                          <span className="text-ralph-text">{totalCost > 0 ? `$${totalCost.toFixed(0)}` : '-'}</span>
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Balance</div>
                        <div className="text-sm min-w-0 break-words text-right">
                          <div className="flex items-center justify-end gap-2">
                            <div>
                              <div className="text-ralph-text">
                                {acct.current_balance != null
                                  ? `$${Number(acct.current_balance).toLocaleString()}`
                                  : <span className="text-ralph-muted">—</span>}
                              </div>
                              {acct.balance_updated_at && (
                                <div className={`text-xs ${isBalanceStale(acct.balance_updated_at) ? 'text-amber-400' : 'text-ralph-muted'}`}>
                                  {formatRelativeTime(acct.balance_updated_at)}
                                </div>
                              )}
                            </div>
                            <button
                              onClick={() => handleBalanceUpdate(acct.id)}
                              title="Update balance"
                              className="text-ralph-muted hover:text-ralph-accent text-xs px-1"
                            >
                              ✎
                            </button>
                          </div>
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Drawdown Left</div>
                        <div className="text-sm min-w-0 break-words text-right">
                          {acct.drawdown_remaining != null ? (
                            <span className={`font-medium ${drawdownColor(Number(acct.drawdown_remaining))}`}>
                              ${Number(acct.drawdown_remaining).toFixed(0)}
                            </span>
                          ) : (
                            <span className="text-ralph-muted">—</span>
                          )}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Payouts</div>
                        <div className="text-sm min-w-0 break-words text-right">
                          <span className="text-ralph-text">{Number(acct.total_payouts) > 0 ? `$${Number(acct.total_payouts).toLocaleString()}` : '-'}</span>
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Net P&amp;L</div>
                        <div className="text-sm min-w-0 break-words text-right">
                          <span className={`font-medium ${pnlColor}`}>{totalCost > 0 ? `${netPnl >= 0 ? '+' : ''}$${netPnl.toFixed(0)}` : '-'}</span>
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Start</div>
                        <div className="text-sm min-w-0 break-words text-right">
                          <span className="text-ralph-muted">{acct.eval_start_date ? new Date(acct.eval_start_date).toLocaleDateString() : '-'}</span>
                        </div>
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>

      {/* Payouts Section */}
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <h2 className="text-lg font-semibold text-ralph-text">Payouts</h2>
          <span className="text-ralph-muted text-sm">
            {payouts.length} record{payouts.length !== 1 ? 's' : ''}
          </span>
        </div>
        <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
          <div className="hidden lg:block">
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="text-left text-ralph-muted border-b border-ralph-border">
                    <th className="px-4 py-2">Date</th>
                    <th className="px-4 py-2">Firm</th>
                    <th className="px-4 py-2">Account</th>
                    <th className="px-4 py-2">Amount</th>
                    <th className="px-4 py-2">Processing Days</th>
                    <th className="px-4 py-2">Notes</th>
                  </tr>
                </thead>
                <tbody>
                  {payouts.length === 0 ? (
                    <tr>
                      <td colSpan={6} className="px-4 py-8 text-center text-ralph-muted">
                        No payouts recorded yet. Click &quot;Add Payout&quot; to log one.
                      </td>
                    </tr>
                  ) : (
                    payouts.map((p) => (
                      <tr key={p.id} className="border-b border-ralph-border/50 hover:bg-ralph-bg/50">
                        <td className="px-4 py-2 text-ralph-text">
                          {new Date(p.payout_date).toLocaleDateString()}
                        </td>
                        <td className="px-4 py-2">
                          <Badge text={p.firm.toUpperCase()} colorClass={FIRM_COLORS[p.firm] || ''} />
                        </td>
                        <td className="px-4 py-2 text-ralph-text font-mono text-xs">
                          {p.account_name || `#${p.account_id}`}
                        </td>
                        <td className="px-4 py-2 text-ralph-success font-medium">
                          ${Number(p.amount).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                        </td>
                        <td className="px-4 py-2 text-ralph-muted">
                          {p.processing_days != null ? `${p.processing_days}d` : '-'}
                        </td>
                        <td className="px-4 py-2 text-ralph-muted text-xs max-w-md truncate">
                          {p.notes || '-'}
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </div>
          <div className="lg:hidden">
            {payouts.length === 0 ? (
              <div className="px-4 py-8 text-center text-ralph-muted">
                No payouts recorded yet. Click &quot;Add Payout&quot; to log one.
              </div>
            ) : (
              <div className="divide-y divide-ralph-border">
                {payouts.map((p) => (
                  <div key={p.id} className="p-4">
                    <div className="flex items-start justify-between gap-3 mb-2">
                      <div className="text-base font-semibold text-ralph-success">
                        ${Number(p.amount).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                      </div>
                      <div className="text-sm text-ralph-text">
                        {new Date(p.payout_date).toLocaleDateString()}
                      </div>
                    </div>
                    <div className="flex items-center gap-2 mb-3">
                      <Badge text={p.firm.toUpperCase()} colorClass={FIRM_COLORS[p.firm] || ''} />
                      <span className="text-ralph-text font-mono text-xs">{p.account_name || `#${p.account_id}`}</span>
                    </div>
                    <div className="space-y-2">
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Processing Days</div>
                        <div className="text-sm min-w-0 break-words text-right">
                          <span className="text-ralph-muted">{p.processing_days != null ? `${p.processing_days}d` : '-'}</span>
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Notes</div>
                        <div className="text-sm min-w-0 break-words text-right">
                          <span className="text-ralph-muted text-xs whitespace-pre-wrap">{p.notes || '-'}</span>
                        </div>
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Decisions Section */}
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <h2 className="text-lg font-semibold text-ralph-text">Weekly Decisions</h2>
          <span className="text-ralph-muted text-sm">
            {decisions.length} record{decisions.length !== 1 ? 's' : ''}
          </span>
        </div>
        <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
          <div className="hidden lg:block">
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="text-left text-ralph-muted border-b border-ralph-border">
                    <th className="px-4 py-2">Date</th>
                    <th className="px-4 py-2">Accounts</th>
                    <th className="px-4 py-2">Spent</th>
                    <th className="px-4 py-2">Rationale</th>
                  </tr>
                </thead>
                <tbody>
                  {decisions.length === 0 ? (
                    <tr>
                      <td colSpan={4} className="px-4 py-8 text-center text-ralph-muted">
                        No decisions logged yet. Click &quot;Add Decision&quot; to log one.
                      </td>
                    </tr>
                  ) : (
                    decisions.map((d) => (
                      <tr key={d.id} className="border-b border-ralph-border/50 hover:bg-ralph-bg/50 align-top">
                        <td className="px-4 py-2 text-ralph-text">
                          {new Date(d.decision_date).toLocaleDateString()}
                        </td>
                        <td className="px-4 py-2 text-ralph-text">{d.accounts_purchased}</td>
                        <td className="px-4 py-2 text-ralph-text">
                          ${Number(d.total_spent).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                        </td>
                        <td className="px-4 py-2 text-ralph-muted text-xs whitespace-pre-wrap max-w-2xl">
                          {d.rationale || '-'}
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </div>
          <div className="lg:hidden">
            {decisions.length === 0 ? (
              <div className="px-4 py-8 text-center text-ralph-muted">
                No decisions logged yet. Click &quot;Add Decision&quot; to log one.
              </div>
            ) : (
              <div className="divide-y divide-ralph-border">
                {decisions.map((d) => (
                  <div key={d.id} className="p-4">
                    <div className="flex items-start justify-between gap-3 mb-3">
                      <div className="text-sm text-ralph-text font-medium">
                        {new Date(d.decision_date).toLocaleDateString()}
                      </div>
                      <div className="text-sm text-ralph-text font-medium">
                        ${Number(d.total_spent).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                      </div>
                    </div>
                    <div className="space-y-2">
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Accounts</div>
                        <div className="text-sm min-w-0 break-words text-right">
                          <span className="text-ralph-text">{d.accounts_purchased}</span>
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Rationale</div>
                        <div className="text-sm min-w-0 break-words text-right">
                          <span className="text-ralph-muted text-xs whitespace-pre-wrap break-words max-w-full">{d.rationale || '-'}</span>
                        </div>
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>

      {showActivationModal && (
        <PropFarmActivationModal
          onClose={() => setShowActivationModal(false)}
          onCommitted={handleActivationCommitted}
        />
      )}
      {showPayoutModal && (
        <AddPayoutModal
          accounts={allAccounts}
          onClose={() => setShowPayoutModal(false)}
          onSubmit={handleCreatePayout}
        />
      )}
      {showDecisionModal && (
        <AddDecisionModal
          onClose={() => setShowDecisionModal(false)}
          onSubmit={handleCreateDecision}
        />
      )}
    </div>
  );
}

function getFieldValue(account: PropFarmAccount, field: SortField): string | number | null {
  switch (field) {
    case 'sim_account_name': return account.sim_account_name || '';
    case 'account_name': return account.account_name || '';
    case 'firm': return account.firm;
    case 'account_size': return account.account_size;
    case 'strategy_type': return account.strategy_type || '';
    case 'instrument': return account.instrument || '';
    case 'status': return account.status;
    case 'eval_cost': return (Number(account.eval_cost) || 0) + (Number(account.activation_cost) || 0);
    case 'total_payouts': return Number(account.total_payouts) || 0;
    case 'net_pnl': return (Number(account.total_payouts) || 0) - ((Number(account.eval_cost) || 0) + (Number(account.activation_cost) || 0));
    case 'eval_start_date': return account.eval_start_date || '';
    default: return null;
  }
}
