/**
 * /forward-test — Forward-Test Bench dashboard route (F4).
 *
 * Two-tier surface (per PRD §7.5 + handoff §F4):
 *   1. Top: 6 per-firm summary cards in a responsive grid.
 *   2. Bottom: full bench-row table sorted by firm + enrolled_at DESC.
 *
 * RSC pattern (React Server Component) — fetches both endpoints server-side
 * and revalidates every 60s via Next.js ISR-style `revalidate`. No client JS.
 *
 * API base: `process.env.RALPH_API_INTERNAL_URL` (set in dashboard service env
 * on dora to `http://127.0.0.1:4000`); falls back to localhost for dev.
 */
import Link from 'next/link';

export const revalidate = 60;
// Force dynamic rendering so Next does not try to prerender at build time
// (the API isn't reachable from the build host and we want fresh data on
// every request anyway, with a 60s revalidate window for cached fetches).
export const dynamic = 'force-dynamic';

type FirmSummary = {
  firm: string;
  target_bench_size: number;
  current_testing: number;
  current_graduated: number;
  current_retired: number;
  current_failed: number;
  ready_pa: number;
  ready_eval: number;
};

type BenchRow = {
  bench_row_id: number;
  winner_id: string;
  firm: string;
  sim_account_id: number;
  status: string;
  forward_score_pa: number | null;
  forward_score_eval: number | null;
  graduated_pa_at: string | null;
  graduated_eval_at: string | null;
  sim_trade_count: number;
  sim_session_count: number;
  sim_eligible_session_count: number;
  last_fill_at: string | null;
  quarantine_events: number;
  dll_breaches: number;
  enrolled_at: string;
  retired_at: string | null;
  retire_reason: string | null;
  days_on_bench: number;
  winner_name: string | null;
  instrument_id: string | null;
  strategy_type_id: string | null;
  sim_account_name: string | null;
  // Optional tier label — populated when /api/forward-test/bench is called
  // with ?include_provisional=1, or always present on rows from
  // /api/forward-test/bench/provisional. See PRD §7.6.
  tier?: 'graduated' | 'provisional' | 'testing' | 'retired' | 'failed' | 're_evaluate';
  // #961 — whether this row is a pinned verification cohort seat, and a
  // computed human-readable explanation of why the row is currently
  // selected on the bench (pinned / execution-verified / under
  // investigation / retired / awaiting evidence).
  verification_pin?: boolean;
  selection_reason?: string;
};

// Returned by GET /api/forward-test/bench/provisional. Tier 2 of the
// three-tier FindStrategy ranking (PRD §7.6). Each row is enrolled with
// trades but NOT yet graduated; deployment requires --bypass-bench.
type BenchProvisionalRow = BenchRow & {
  tier: 'provisional';
  requires_bypass_bench: true;
  forward_score_phase: number | null;
  trades_to_graduation: number;
  days_to_graduation: number;
  graduation_distance: {
    trades: string; // e.g., "8/20"
    days: string;   // e.g., "3/14"
    score_phase: 'eval' | 'pa';
    score_threshold: number; // typically 0.70
  };
};

type BenchProvisionalResponse = {
  tier: 'provisional';
  phase: 'eval' | 'pa';
  firm: string | null;
  requires_bypass_bench_to_deploy: true;
  thresholds: {
    trades: number;
    days: number;
    forward_score: number;
  };
  rows: BenchProvisionalRow[];
  error?: string;
};

const FIRM_COLORS: Record<string, string> = {
  apex: 'bg-blue-500/20 text-blue-400 border-blue-500/30',
  tradeify: 'bg-purple-500/20 text-purple-400 border-purple-500/30',
  mffu: 'bg-amber-500/20 text-amber-400 border-amber-500/30',
  bulenox: 'bg-emerald-500/20 text-emerald-400 border-emerald-500/30',
  lucid: 'bg-cyan-500/20 text-cyan-400 border-cyan-500/30',
  goat: 'bg-orange-500/20 text-orange-400 border-orange-500/30',
};

const STATUS_COLORS: Record<string, string> = {
  testing: 'bg-yellow-500/20 text-yellow-400 border-yellow-500/30',
  graduated: 'bg-ralph-success/20 text-ralph-success border-ralph-success/30',
  retired: 'bg-gray-500/20 text-gray-400 border-gray-500/30',
  failed: 'bg-red-500/20 text-red-400 border-red-500/30',
  re_evaluate: 'bg-orange-500/20 text-orange-400 border-orange-500/30',
};

function getApiBase(): string {
  return process.env.RALPH_API_INTERNAL_URL || 'http://127.0.0.1:4000';
}

async function fetchJson<T>(url: string, fallback: T): Promise<T> {
  try {
    const res = await fetch(url, { next: { revalidate: 60 } });
    if (!res.ok) {
      console.error(`[forward-test] non-OK ${res.status} from ${url}`);
      return fallback;
    }
    return (await res.json()) as T;
  } catch (err) {
    console.error(`[forward-test] fetch error for ${url}:`, err);
    return fallback;
  }
}

function formatScore(score: number | null): string {
  if (score === null || score === undefined) return '—';
  return Number(score).toFixed(2);
}

function formatDate(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (!Number.isFinite(d.getTime())) return '—';
  return d.toLocaleDateString();
}

function FirmSummaryCard({ s }: { s: FirmSummary }) {
  const firmColor = FIRM_COLORS[s.firm] || 'bg-gray-500/20 text-gray-400 border-gray-500/30';
  const totalActive = s.current_testing + s.current_graduated;
  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <div className="flex items-center justify-between mb-3">
        <span className={`inline-block px-2 py-0.5 text-xs font-medium rounded border ${firmColor}`}>
          {s.firm.toUpperCase()}
        </span>
        <span className="text-ralph-muted text-xs">{totalActive}/{s.target_bench_size} seats</span>
      </div>
      <div className="space-y-1 text-sm">
        <div className="flex justify-between">
          <span className="text-ralph-muted">Testing</span>
          <span className="text-ralph-text font-medium">{s.current_testing}</span>
        </div>
        <div className="flex justify-between">
          <span className="text-ralph-muted">Graduated</span>
          <span className="text-ralph-success font-medium">{s.current_graduated}</span>
        </div>
        <div className="flex justify-between">
          <span className="text-ralph-muted">Ready PA</span>
          <span className={`font-medium ${s.ready_pa > 0 ? 'text-ralph-success' : 'text-ralph-muted'}`}>
            {s.ready_pa}
          </span>
        </div>
        <div className="flex justify-between">
          <span className="text-ralph-muted">Ready Eval</span>
          <span className={`font-medium ${s.ready_eval > 0 ? 'text-ralph-success' : 'text-ralph-muted'}`}>
            {s.ready_eval}
          </span>
        </div>
        {(s.current_retired > 0 || s.current_failed > 0) && (
          <div className="flex justify-between text-xs pt-1 border-t border-ralph-border/50 mt-1">
            <span className="text-ralph-muted">Retired / Failed</span>
            <span className="text-ralph-muted">{s.current_retired} / {s.current_failed}</span>
          </div>
        )}
      </div>
    </div>
  );
}

export default async function ForwardTestPage() {
  const apiBase = getApiBase();
  const [summaryResp, bench] = await Promise.all([
    fetchJson<{ firms: FirmSummary[] }>(`${apiBase}/api/forward-test/summary`, { firms: [] }),
    fetchJson<BenchRow[]>(`${apiBase}/api/forward-test/bench`, []),
  ]);

  const firms = summaryResp.firms || [];
  const lastUpdated = new Date().toLocaleString();

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between gap-4 flex-wrap">
        <div>
          <h1 className="text-2xl font-bold text-ralph-text">Forward Test Bench</h1>
          <p className="text-ralph-muted text-sm mt-1">
            Always-on candidates being forward-tested on SimRalph seats. Refreshed nightly at 00:00 UTC.
          </p>
        </div>
        <div className="text-ralph-muted text-xs">
          Last updated: {lastUpdated}
        </div>
      </div>

      {/* Per-firm summary cards */}
      {firms.length === 0 ? (
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-6 text-center text-ralph-muted">
          No firms configured in <code className="text-ralph-text">forward_test_config</code>.
        </div>
      ) : (
        <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-4">
          {firms.map((s) => <FirmSummaryCard key={s.firm} s={s} />)}
        </div>
      )}

      {/* Bench rows table */}
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <h2 className="text-lg font-semibold text-ralph-text">Bench Rows</h2>
          <span className="text-ralph-muted text-sm">
            {bench.length} row{bench.length !== 1 ? 's' : ''}
          </span>
        </div>

        <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-ralph-muted border-b border-ralph-border">
                  <th className="px-4 py-2">Firm</th>
                  <th className="px-4 py-2">Winner</th>
                  <th className="px-4 py-2">Instrument</th>
                  <th className="px-4 py-2">Status</th>
                  <th className="px-4 py-2 text-right">Fwd PA</th>
                  <th className="px-4 py-2 text-right">Fwd Eval</th>
                  <th className="px-4 py-2 text-right">Trades</th>
                  <th className="px-4 py-2 text-right">Days</th>
                  <th className="px-4 py-2">Sim Master</th>
                  <th className="px-4 py-2">Enrolled</th>
                </tr>
              </thead>
              <tbody>
                {bench.length === 0 ? (
                  <tr>
                    <td colSpan={10} className="px-4 py-8 text-center text-ralph-muted">
                      No bench rows yet. Seed via <code className="text-ralph-text">bun scripts/refresh_bench.ts enroll --firm &lt;firm&gt;</code>.
                    </td>
                  </tr>
                ) : (
                  bench.map((r) => {
                    const firmColor = FIRM_COLORS[r.firm] || 'bg-gray-500/20 text-gray-400 border-gray-500/30';
                    const statusColor = STATUS_COLORS[r.status] || 'bg-gray-500/20 text-gray-400 border-gray-500/30';
                    return (
                      <tr key={r.bench_row_id} className="border-b border-ralph-border/50 hover:bg-ralph-bg/50">
                        <td className="px-4 py-2">
                          <span className={`inline-block px-2 py-0.5 text-xs font-medium rounded border ${firmColor}`}>
                            {r.firm.toUpperCase()}
                          </span>
                        </td>
                        <td className="px-4 py-2">
                          {r.winner_id ? (
                            <Link href={`/explorer/${r.winner_id}`} className="text-ralph-accent hover:underline">
                              {r.winner_name || `winner ${r.winner_id.slice(0, 8)}`}
                            </Link>
                          ) : (
                            <span className="text-ralph-muted">—</span>
                          )}
                          {r.strategy_type_id && (
                            <div className="text-xs text-ralph-muted font-mono">{r.strategy_type_id}</div>
                          )}
                        </td>
                        <td className="px-4 py-2 text-ralph-muted font-mono text-xs">
                          {r.instrument_id || '—'}
                        </td>
                        <td className="px-4 py-2">
                          <span className={`inline-block px-2 py-0.5 text-xs font-medium rounded border ${statusColor}`}>
                            {r.status}
                          </span>
                          {r.verification_pin && (
                            <span className="inline-block ml-1 px-2 py-0.5 text-xs font-medium rounded border bg-ralph-accent/20 text-ralph-accent border-ralph-accent/30">
                              PINNED
                            </span>
                          )}
                          {r.retire_reason && (
                            <div className="text-xs text-ralph-muted mt-1">{r.retire_reason}</div>
                          )}
                          {r.selection_reason && (
                            <div className="text-xs text-ralph-muted mt-1 italic">{r.selection_reason}</div>
                          )}
                        </td>
                        <td className="px-4 py-2 text-right text-ralph-text font-mono">
                          {formatScore(r.forward_score_pa)}
                        </td>
                        <td className="px-4 py-2 text-right text-ralph-text font-mono">
                          {formatScore(r.forward_score_eval)}
                        </td>
                        <td className="px-4 py-2 text-right text-ralph-text">
                          {r.sim_trade_count}
                        </td>
                        <td className="px-4 py-2 text-right text-ralph-text">
                          {r.days_on_bench}
                        </td>
                        <td className="px-4 py-2 text-ralph-muted font-mono text-xs">
                          {r.sim_account_name || `#${r.sim_account_id}`}
                        </td>
                        <td className="px-4 py-2 text-ralph-muted text-xs">
                          {formatDate(r.enrolled_at)}
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  );
}
