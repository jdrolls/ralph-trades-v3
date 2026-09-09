'use client';

import { useQuery } from '@tanstack/react-query';
import { POLL_HEALTH_MS } from '@/lib/poll-policy';
import { queryKeys } from '@/lib/query-keys';

// Issue #39: Service health page. Surfaces 5 sections that previously required
// SSH + journalctl/systemctl/scripts to inspect. Polls every 60s.

type ServiceProbe = {
  name: string;
  scope: string;
  active_state: string;
  sub_state: string;
  active_enter_ts: string | null;
  uptime_seconds: number | null;
  main_pid: number;
  error: string | null;
};

type CheckRun = {
  id: number;
  check_type: string;
  started_at: string;
  completed_at: string | null;
  status: string;
  total_steps: number | null;
  passed_steps: number | null;
  failed_steps: number | null;
  failed_step_names: string[] | null;
  summary: string | null;
  invoked_by: string | null;
};

type IbkrFreshness = {
  instrument: string;
  parquet_path: string;
  parquet_exists: boolean;
  parquet_mtime: string | null;
  age_hours: number | null;
  is_stale: boolean;
  db_latest_backtest_end: string | null;
};

type Rejection = {
  id: number;
  created_at: string;
  action: string;
  contract_symbol: string;
  quantity: number;
  status: string;
  error_message: string | null;
  signal_reason: string | null;
  live_strategy_id: number | null;
  strategy_name: string | null;
  instrument_id: string | null;
  account_name: string | null;
};

type Throughput = {
  runs_24h: { eval: number; pa: number; other: number; total: number };
  runs_1h: number;
  refinement_queue: { pending: number; in_progress: number };
  error?: string;
};

function formatTimestampPair(iso: string | null): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const mst = d.toLocaleString('en-US', {
    timeZone: 'America/Denver',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
  const utc = d.toISOString().slice(0, 16).replace('T', ' ');
  return `${mst} MST (${utc} UTC)`;
}

function formatDuration(seconds: number | null): string {
  if (seconds === null || seconds < 0) return '—';
  if (seconds < 60) return `${seconds}s`;
  const mins = Math.floor(seconds / 60);
  if (mins < 60) return `${mins}m`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours}h ${mins % 60}m`;
  const days = Math.floor(hours / 24);
  return `${days}d ${hours % 24}h`;
}

function formatAgeHours(hours: number | null): string {
  if (hours === null) return '—';
  if (hours < 1) return `${Math.round(hours * 60)}m`;
  if (hours < 48) return `${hours.toFixed(1)}h`;
  return `${(hours / 24).toFixed(1)}d`;
}

function ServiceRow({ probe }: { probe: ServiceProbe }) {
  const isActive = probe.active_state === 'active';
  const dotColor = isActive ? 'bg-ralph-success' : probe.active_state === 'failed' ? 'bg-red-500' : 'bg-yellow-500';
  const labelColor = isActive ? 'text-ralph-success' : probe.active_state === 'failed' ? 'text-red-400' : 'text-yellow-400';
  return (
    <tr className="border-b border-ralph-border/50">
      <td className="py-3 px-4">
        <div className="flex items-center gap-2">
          <span className={`inline-block w-2 h-2 rounded-full ${dotColor}`} />
          <span className="font-mono text-ralph-text">{probe.name}</span>
          <span className="text-ralph-muted text-xs">({probe.scope})</span>
        </div>
      </td>
      <td className="py-3 px-4">
        <span className={`font-semibold uppercase text-xs ${labelColor}`}>{probe.active_state}</span>
        <span className="text-ralph-muted text-xs ml-2">{probe.sub_state}</span>
      </td>
      <td className="py-3 px-4 text-ralph-muted font-mono text-xs">
        {probe.main_pid > 0 ? probe.main_pid : '—'}
      </td>
      <td className="py-3 px-4 text-ralph-muted text-xs">
        {formatTimestampPair(probe.active_enter_ts)}
      </td>
      <td className="py-3 px-4 text-ralph-muted text-xs">{formatDuration(probe.uptime_seconds)}</td>
    </tr>
  );
}

export default function HealthPage() {
  const healthQuery = useQuery({
    queryKey: queryKeys.health,
    queryFn: async ({ signal }) => {
      const [s, c, i, r, t] = await Promise.all([
        fetch('/api/health/services', { signal }).then((res) => res.json()),
        fetch('/api/health/checks', { signal }).then((res) => res.json()),
        fetch('/api/health/ibkr-freshness', { signal }).then((res) => res.json()),
        fetch('/api/health/rejections', { signal }).then((res) => res.json()),
        fetch('/api/health/throughput', { signal }).then((res) => res.json()),
      ]);
      return {
        services: (s.services ?? []) as ServiceProbe[],
        checks: { checks: (c.checks ?? []) as CheckRun[], error: c.error as string | undefined },
        ibkr: {
          instruments: (i.instruments ?? []) as IbkrFreshness[],
          stale_threshold_hours: (i.stale_threshold_hours ?? 240) as number,
        },
        rejections: {
          rejections: (r.rejections ?? []) as Rejection[],
          rejections_24h: (r.rejections_24h ?? 0) as number,
        },
        throughput: t as Throughput,
      };
    },
    refetchInterval: POLL_HEALTH_MS,
    refetchIntervalInBackground: false,
  });
  const services = healthQuery.data?.services ?? null;
  const checks = healthQuery.data?.checks ?? null;
  const ibkr = healthQuery.data?.ibkr ?? null;
  const rejections = healthQuery.data?.rejections ?? null;
  const throughput = healthQuery.data?.throughput ?? null;
  const lastRefresh = healthQuery.dataUpdatedAt ? new Date(healthQuery.dataUpdatedAt) : null;
  const error = healthQuery.error ? String(healthQuery.error) : null;
  const fetchAll = () => {
    void healthQuery.refetch();
  };

  const allLoading = !services && !checks && !ibkr && !rejections && !throughput;

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-ralph-text">System Health</h1>
          <p className="text-ralph-muted text-sm mt-1">
            Service status, IBKR data freshness, recent rejections, and engine throughput. Polls every 60s.
          </p>
        </div>
        <div className="text-right text-xs text-ralph-muted">
          <div>Last refresh: {lastRefresh ? formatTimestampPair(lastRefresh.toISOString()) : '—'}</div>
          <button
            onClick={fetchAll}
            className="mt-1 px-3 py-1 text-xs bg-ralph-card border border-ralph-border rounded hover:bg-ralph-bg text-ralph-text"
          >
            Refresh now
          </button>
        </div>
      </div>

      {error && (
        <div className="bg-red-500/10 border border-red-500/40 rounded-lg p-4 text-red-300 text-sm">
          Error: {error}
        </div>
      )}

      {allLoading && <div className="text-ralph-muted">Loading health data…</div>}

      {/* (1) Service Status */}
      <section className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border bg-ralph-bg/40">
          <h2 className="text-lg font-semibold text-ralph-text">1. Service Status</h2>
          <p className="text-ralph-muted text-xs mt-0.5">
            systemctl probe on ralph-live (api/dashboard/live-executor) · engine heartbeat from shared DB (ralph-discovery).
          </p>
        </div>
        {services && services.length > 0 ? (
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-ralph-muted text-xs uppercase">
                <th className="py-2 px-4">Service</th>
                <th className="py-2 px-4">Active State</th>
                <th className="py-2 px-4">PID</th>
                <th className="py-2 px-4">Last Restart</th>
                <th className="py-2 px-4">Uptime</th>
              </tr>
            </thead>
            <tbody>
              {services.map((s) => (
                <ServiceRow key={s.name} probe={s} />
              ))}
            </tbody>
          </table>
        ) : (
          <div className="p-4 text-ralph-muted text-sm">No service data.</div>
        )}
      </section>

      {/* (2) Pre/Post-Market Check */}
      <section className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border bg-ralph-bg/40">
          <h2 className="text-lg font-semibold text-ralph-text">2. Pre/Post-Market Check</h2>
          <p className="text-ralph-muted text-xs mt-0.5">
            Last run per check type. Skills write to <code className="text-ralph-text">health_check_runs</code> on each invocation.
          </p>
        </div>
        {checks && checks.checks.length > 0 ? (
          <div className="divide-y divide-ralph-border/50">
            {checks.checks.map((run) => {
              const label = run.check_type === 'pre_market' ? 'Pre-Market Check' : run.check_type === 'post_market' ? 'Post-Market Check' : run.check_type;
              const statusColor =
                run.status === 'pass' ? 'text-ralph-success bg-ralph-success/10 border-ralph-success/30' :
                run.status === 'fail' ? 'text-red-400 bg-red-500/10 border-red-500/30' :
                run.status === 'partial' ? 'text-yellow-400 bg-yellow-500/10 border-yellow-500/30' :
                'text-ralph-muted bg-ralph-bg/40 border-ralph-border';
              const ageMs = run.completed_at
                ? Date.now() - new Date(run.completed_at).getTime()
                : run.started_at
                ? Date.now() - new Date(run.started_at).getTime()
                : null;
              const ageHours = ageMs !== null ? ageMs / 3_600_000 : null;
              const stale = ageHours !== null && ageHours > 28;
              return (
                <div key={run.id} className="px-4 py-3 flex flex-col gap-1">
                  <div className="flex items-center gap-3 flex-wrap">
                    <span className="text-sm font-semibold text-ralph-text">{label}</span>
                    <span className={`text-xs font-bold uppercase px-2 py-0.5 rounded border ${statusColor}`}>
                      {run.status}
                    </span>
                    {run.invoked_by && (
                      <span className="text-xs text-ralph-muted">{run.invoked_by}</span>
                    )}
                    {ageHours !== null && (
                      <span className={`text-xs font-mono ${stale ? 'text-yellow-400' : 'text-ralph-muted'}`}>
                        {formatAgeHours(ageHours)} ago{stale ? ' ⚠' : ''}
                      </span>
                    )}
                  </div>
                  {run.summary && (
                    <p className="text-xs text-ralph-muted">{run.summary}</p>
                  )}
                  <div className="flex gap-4 text-xs text-ralph-muted flex-wrap">
                    {run.total_steps !== null && (
                      <span>
                        Steps:{' '}
                        <span className="text-ralph-success">{run.passed_steps ?? 0} pass</span>
                        {(run.failed_steps ?? 0) > 0 && (
                          <span className="text-red-400 ml-1">{run.failed_steps} fail</span>
                        )}
                        <span className="text-ralph-muted ml-1">/ {run.total_steps} total</span>
                      </span>
                    )}
                    {run.failed_step_names && run.failed_step_names.length > 0 && (
                      <span className="text-red-400">Failed: {run.failed_step_names.join(', ')}</span>
                    )}
                    <span>Started: {formatTimestampPair(run.started_at)}</span>
                    {run.completed_at && <span>Completed: {formatTimestampPair(run.completed_at)}</span>}
                  </div>
                </div>
              );
            })}
          </div>
        ) : checks?.error ? (
          <div className="p-4 text-yellow-400 text-sm">
            DB error (table may not exist yet — run migration): {checks.error}
          </div>
        ) : (
          <div className="p-4 text-ralph-muted text-sm">
            No check runs recorded yet. Run <code className="text-ralph-text">/pre-market-check</code> or <code className="text-ralph-text">/post-market-check</code> to create the first artifact.
          </div>
        )}
      </section>

      {/* (3) IBKR Data Freshness */}
      <section className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border bg-ralph-bg/40">
          <h2 className="text-lg font-semibold text-ralph-text">3. IBKR Data Freshness</h2>
          <p className="text-ralph-muted text-xs mt-0.5">
            Per-instrument parquet mtime under <code className="text-ralph-text">engine/data/nt_exports/cache/</code> for currently-live instruments. Stale threshold:{' '}
            {ibkr ? `${ibkr.stale_threshold_hours / 24}d` : '10d'}.
          </p>
        </div>
        {ibkr && ibkr.instruments.length > 0 ? (
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-ralph-muted text-xs uppercase">
                <th className="py-2 px-4">Instrument</th>
                <th className="py-2 px-4">Parquet mtime</th>
                <th className="py-2 px-4">Age</th>
                <th className="py-2 px-4">DB Latest BT End</th>
              </tr>
            </thead>
            <tbody>
              {ibkr.instruments.map((inst) => (
                <tr key={inst.instrument} className="border-b border-ralph-border/50">
                  <td className="py-3 px-4 font-mono text-ralph-text">
                    {inst.instrument}
                    {!inst.parquet_exists && (
                      <span className="ml-2 text-red-400 text-xs">missing</span>
                    )}
                  </td>
                  <td className="py-3 px-4 text-xs text-ralph-muted">
                    {formatTimestampPair(inst.parquet_mtime)}
                  </td>
                  <td className={`py-3 px-4 text-xs font-mono ${inst.is_stale ? 'text-red-400 font-semibold' : 'text-ralph-success'}`}>
                    {formatAgeHours(inst.age_hours)}
                    {inst.is_stale && ' STALE'}
                  </td>
                  <td className="py-3 px-4 text-xs text-ralph-muted font-mono">
                    {inst.db_latest_backtest_end ?? '—'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <div className="p-4 text-ralph-muted text-sm">No live instruments enabled.</div>
        )}
      </section>

      {/* (4) Recent Rejections */}
      <section className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border bg-ralph-bg/40 flex items-center justify-between">
          <div>
            <h2 className="text-lg font-semibold text-ralph-text">4. Recent CrossTrade Rejections</h2>
            <p className="text-ralph-muted text-xs mt-0.5">
              Last 30 rejected orders in past 7 days. Silent prop-firm rejections (Apex CL near-expiry, MFFU MNQ data feed) are visible here.
            </p>
          </div>
          <div className="text-right">
            <div className="text-xs text-ralph-muted uppercase">Last 24h</div>
            <div className={`text-2xl font-bold ${rejections && rejections.rejections_24h > 0 ? 'text-red-400' : 'text-ralph-success'}`}>
              {rejections?.rejections_24h ?? 0}
            </div>
          </div>
        </div>
        {rejections && rejections.rejections.length > 0 ? (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-ralph-muted text-xs uppercase">
                  <th className="py-2 px-4">When</th>
                  <th className="py-2 px-4">Strategy</th>
                  <th className="py-2 px-4">Account</th>
                  <th className="py-2 px-4">Order</th>
                  <th className="py-2 px-4">Reason</th>
                </tr>
              </thead>
              <tbody>
                {rejections.rejections.map((r) => (
                  <tr key={r.id} className="border-b border-ralph-border/50">
                    <td className="py-2 px-4 text-xs text-ralph-muted whitespace-nowrap">
                      {formatTimestampPair(r.created_at)}
                    </td>
                    <td className="py-2 px-4 text-xs text-ralph-text">
                      {r.strategy_name ? (
                        <>
                          <span className="font-mono">#{r.live_strategy_id}</span> {r.strategy_name}
                          {r.instrument_id && <span className="text-ralph-muted"> · {r.instrument_id}</span>}
                        </>
                      ) : (
                        <span className="text-ralph-muted">unknown</span>
                      )}
                    </td>
                    <td className="py-2 px-4 text-xs text-ralph-muted font-mono">{r.account_name ?? '—'}</td>
                    <td className="py-2 px-4 text-xs text-ralph-muted">
                      {r.action} {r.quantity} {r.contract_symbol}
                    </td>
                    <td className="py-2 px-4 text-xs text-red-300 max-w-md break-words">
                      {r.error_message || r.signal_reason || '(no detail)'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="p-4 text-ralph-muted text-sm">No rejections in last 7 days.</div>
        )}
      </section>

      {/* (5) Engine Throughput */}
      <section className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border bg-ralph-bg/40">
          <h2 className="text-lg font-semibold text-ralph-text">5. Engine Throughput (Last 24h)</h2>
          <p className="text-ralph-muted text-xs mt-0.5">
            V5.1 dual-mode. <code className="text-ralph-text">eval</code> = evaluation workers, <code className="text-ralph-text">pa</code> = performance-account workers.
          </p>
        </div>
        {throughput ? (
          <div className="grid grid-cols-2 md:grid-cols-5 gap-4 p-4">
            <div className="bg-ralph-bg/40 rounded p-3">
              <div className="text-ralph-muted text-xs uppercase">Eval Runs (24h)</div>
              <div className="text-2xl font-bold text-ralph-text mt-1">{throughput.runs_24h.eval.toLocaleString()}</div>
            </div>
            <div className="bg-ralph-bg/40 rounded p-3">
              <div className="text-ralph-muted text-xs uppercase">PA Runs (24h)</div>
              <div className="text-2xl font-bold text-ralph-text mt-1">{throughput.runs_24h.pa.toLocaleString()}</div>
            </div>
            <div className="bg-ralph-bg/40 rounded p-3">
              <div className="text-ralph-muted text-xs uppercase">Total (24h)</div>
              <div className="text-2xl font-bold text-ralph-text mt-1">{throughput.runs_24h.total.toLocaleString()}</div>
              {throughput.runs_24h.other > 0 && (
                <div className="text-ralph-muted text-xs mt-1">incl. {throughput.runs_24h.other} other</div>
              )}
            </div>
            <div className="bg-ralph-bg/40 rounded p-3">
              <div className="text-ralph-muted text-xs uppercase">Last Hour</div>
              <div className={`text-2xl font-bold mt-1 ${throughput.runs_1h === 0 ? 'text-red-400' : 'text-ralph-text'}`}>
                {throughput.runs_1h.toLocaleString()}
              </div>
            </div>
            <div className="bg-ralph-bg/40 rounded p-3">
              <div className="text-ralph-muted text-xs uppercase">Refinement Queue</div>
              <div className="text-2xl font-bold text-ralph-text mt-1">{throughput.refinement_queue.pending.toLocaleString()}</div>
              <div className="text-ralph-muted text-xs mt-1">{throughput.refinement_queue.in_progress} in progress</div>
            </div>
          </div>
        ) : (
          <div className="p-4 text-ralph-muted text-sm">Loading throughput…</div>
        )}
      </section>
    </div>
  );
}
