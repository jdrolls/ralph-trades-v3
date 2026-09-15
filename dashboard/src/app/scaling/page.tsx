'use client';

import { useEffect, useState, useCallback } from 'react';

// Issue #36: Capital scaling planner. Surfaces monthly burn, payout run-rate,
// net cashflow, firm cost-to-funded scenarios, and a budget-cap allocation
// optimizer. Replaces the manual spreadsheet for "should I add a Tradeify
// account or a Lucid eval next?" decisions.

type CashflowResp = {
  monthly_burn: number;
  monthly_run_rate: number;
  net_monthly_cashflow: number;
  months_to_breakeven: number | null;
};

type RunRateResp = {
  window_days: number;
  total_60d: number;
  monthly_run_rate: number;
  payout_count: number;
  distinct_accounts: number;
};

type Scenario = {
  firm: string;
  account_size: number;
  eval_cost: number;
  eval_cost_list: number;
  promo_eval_cost: number | null;
  is_monthly: boolean;
  activation_fee: number;
  avg_eval_days: number;
  avg_days_source: 'winner_firm_scores' | 'estimate';
  scored_count: number;
  months_to_funded: number;
  cost_to_funded: number;
};

type ScenariosResp = { scenarios: Scenario[]; promo: boolean };

type OptimizePick = {
  firm: string;
  account_size: number;
  cost: number;
  avg_eval_days: number;
};

type OptimizeResp = {
  budget: number;
  promo: boolean;
  total_allocated: number;
  remaining: number;
  pick_count: number;
  expected_avg_days_to_pass: number;
  picks: OptimizePick[];
  note: string;
};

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

function fmtUSD(n: number): string {
  return `$${n.toLocaleString(undefined, { minimumFractionDigits: 0, maximumFractionDigits: 2 })}`;
}

function StatCard({ label, value, subValue, color }: {
  label: string; value: string; subValue?: string; color?: string;
}) {
  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <div className="text-ralph-muted text-xs uppercase tracking-wide">{label}</div>
      <div className={`text-2xl font-bold mt-1 ${color || 'text-ralph-text'}`}>{value}</div>
      {subValue && <div className="text-ralph-muted text-sm mt-1">{subValue}</div>}
    </div>
  );
}

function FirmBadge({ firm }: { firm: string }) {
  const cls = FIRM_COLORS[firm] || 'bg-gray-500/20 text-gray-400 border-gray-500/30';
  return (
    <span className={`inline-block px-2 py-0.5 text-xs font-medium rounded border ${cls}`}>
      {firm.toUpperCase()}
    </span>
  );
}

export default function ScalingPage() {
  const [cashflow, setCashflow] = useState<CashflowResp | null>(null);
  const [runrate, setRunrate] = useState<RunRateResp | null>(null);
  const [scenarios, setScenarios] = useState<Scenario[]>([]);
  const [optimize, setOptimize] = useState<OptimizeResp | null>(null);
  const [budget, setBudget] = useState<string>('500');
  const [promo, setPromo] = useState<boolean>(false);
  const [loading, setLoading] = useState(true);
  const [optimizing, setOptimizing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadOverview = useCallback(async () => {
    try {
      setError(null);
      const [cashRes, rateRes, scenRes] = await Promise.all([
        fetch('/api/scaling/cashflow').then((r) => r.json()),
        fetch('/api/scaling/runrate').then((r) => r.json()),
        fetch(`/api/scaling/scenarios?promo=${promo ? '1' : '0'}`).then((r) => r.json()),
      ]);
      setCashflow(cashRes);
      setRunrate(rateRes);
      setScenarios((scenRes as ScenariosResp).scenarios);
    } catch (e: unknown) {
      setError(`Failed to load scaling data: ${String(e)}`);
    } finally {
      setLoading(false);
    }
  }, [promo]);

  const runOptimizer = useCallback(async () => {
    const b = parseFloat(budget);
    if (!isFinite(b) || b <= 0) {
      setError('Budget must be a positive number.');
      return;
    }
    setOptimizing(true);
    setError(null);
    try {
      const res = await fetch(
        `/api/scaling/optimize?budget=${encodeURIComponent(b)}&promo=${promo ? '1' : '0'}`,
      );
      const data = await res.json();
      if (!res.ok) {
        setError(data?.error ?? `Optimizer failed (${res.status})`);
        setOptimize(null);
      } else {
        setOptimize(data as OptimizeResp);
      }
    } catch (e: unknown) {
      setError(`Optimizer failed: ${String(e)}`);
    } finally {
      setOptimizing(false);
    }
  }, [budget, promo]);

  useEffect(() => {
    loadOverview();
  }, [loadOverview]);

  // Auto-run optimizer once on first overview load.
  useEffect(() => {
    if (!loading && !optimize && !optimizing) {
      runOptimizer();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loading]);

  if (loading) {
    return <div className="text-ralph-muted">Loading scaling data...</div>;
  }

  const netColor = (cashflow?.net_monthly_cashflow ?? 0) >= 0 ? 'text-ralph-success' : 'text-red-400';

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between gap-4 flex-wrap">
        <div>
          <h1 className="text-2xl font-bold text-ralph-text">Capital Scaling Planner</h1>
          <p className="text-ralph-muted text-sm mt-1">
            Burn vs. payouts, firm cost-to-funded matrix, and a budget-cap allocation optimizer.
          </p>
        </div>
        <label className="flex items-center gap-2 text-sm text-ralph-muted">
          <input
            type="checkbox"
            checked={promo}
            onChange={(e) => setPromo(e.target.checked)}
            className="rounded border-ralph-border"
          />
          Use promo eval prices
        </label>
      </div>

      {error && (
        <div className="bg-red-500/10 border border-red-500/30 text-red-400 rounded p-3 text-sm">
          {error}
        </div>
      )}

      {/* Top stat cards */}
      <div className="grid grid-cols-1 md:grid-cols-4 gap-4">
        <StatCard
          label="Monthly Burn"
          value={fmtUSD(cashflow?.monthly_burn ?? 0)}
          subValue="Subscription fees on active accounts"
          color="text-red-400"
        />
        <StatCard
          label="Payout Run-Rate"
          value={fmtUSD(cashflow?.monthly_run_rate ?? 0)}
          subValue={`${runrate?.payout_count ?? 0} payouts in last 60d`}
          color="text-ralph-success"
        />
        <StatCard
          label="Net Monthly Cashflow"
          value={fmtUSD(cashflow?.net_monthly_cashflow ?? 0)}
          subValue={
            cashflow?.months_to_breakeven != null
              ? `${cashflow.months_to_breakeven.toFixed(1)} months to break even`
              : 'No payouts to project break-even'
          }
          color={netColor}
        />
        <StatCard
          label="60-Day Payouts"
          value={fmtUSD(runrate?.total_60d ?? 0)}
          subValue={`${runrate?.distinct_accounts ?? 0} distinct account(s)`}
        />
      </div>

      {/* Scenarios — firm cost matrix */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border">
          <h2 className="text-lg font-semibold text-ralph-text">
            Cost-to-Funded Scenarios
          </h2>
          <p className="text-ralph-muted text-xs mt-1">
            Per firm × account size. Monthly firms multiply by ceil(avg_eval_days / 30) months.
            Avg days from <code>winner_firm_scores</code> (eval_score ≥ 80) where available.
          </p>
        </div>
        <div className="hidden lg:block">
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="bg-ralph-bg text-ralph-muted text-xs uppercase">
                <tr>
                  <th className="px-4 py-2 text-left">Firm</th>
                  <th className="px-4 py-2 text-right">Size</th>
                  <th className="px-4 py-2 text-right">Eval Cost</th>
                  <th className="px-4 py-2 text-center">Cycle</th>
                  <th className="px-4 py-2 text-right">Activation</th>
                  <th className="px-4 py-2 text-right">Avg Days</th>
                  <th className="px-4 py-2 text-right">Months</th>
                  <th className="px-4 py-2 text-right">Cost to Funded</th>
                </tr>
              </thead>
              <tbody>
                {[...scenarios]
                  .sort((a, b) => a.cost_to_funded - b.cost_to_funded)
                  .map((s) => (
                  <tr key={`${s.firm}-${s.account_size}`} className="border-t border-ralph-border hover:bg-ralph-bg">
                    <td className="px-4 py-2"><FirmBadge firm={s.firm} /></td>
                    <td className="px-4 py-2 text-right text-ralph-text">${(s.account_size / 1000).toFixed(0)}K</td>
                    <td className="px-4 py-2 text-right text-ralph-text">
                      {fmtUSD(s.eval_cost)}
                      {promo && s.promo_eval_cost && (
                        <span className="text-xs text-ralph-muted ml-1">
                          (promo, list {fmtUSD(s.eval_cost_list)})
                        </span>
                      )}
                    </td>
                    <td className="px-4 py-2 text-center text-ralph-muted text-xs">
                      {s.is_monthly ? 'monthly' : 'one-time'}
                    </td>
                    <td className="px-4 py-2 text-right text-ralph-text">
                      {s.activation_fee > 0 ? fmtUSD(s.activation_fee) : '—'}
                    </td>
                    <td className="px-4 py-2 text-right text-ralph-text">
                      {s.avg_eval_days.toFixed(1)}
                      <span className="text-xs text-ralph-muted ml-1">
                        {s.avg_days_source === 'winner_firm_scores'
                          ? `(n=${s.scored_count})`
                          : '(est)'}
                      </span>
                    </td>
                    <td className="px-4 py-2 text-right text-ralph-text">{s.months_to_funded}</td>
                    <td className="px-4 py-2 text-right font-bold text-ralph-text">
                      {fmtUSD(s.cost_to_funded)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
        <div className="lg:hidden divide-y divide-ralph-border">
          {[...scenarios]
            .sort((a, b) => a.cost_to_funded - b.cost_to_funded)
            .map((s) => (
              <div key={`${s.firm}-${s.account_size}`} className="p-4">
                <div className="flex items-start justify-between gap-3 mb-3">
                  <FirmBadge firm={s.firm} />
                  <div className="text-right text-xs text-ralph-muted">
                    ${(s.account_size / 1000).toFixed(0)}K · {s.is_monthly ? 'monthly' : 'one-time'}
                  </div>
                </div>
                <div className="space-y-2">
                  <div className="flex items-start justify-between gap-3">
                    <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Eval Cost</div>
                    <div className="text-sm min-w-0 break-words text-right">
                      <div className="text-ralph-text">
                        {fmtUSD(s.eval_cost)}
                        {promo && s.promo_eval_cost && (
                          <span className="text-xs text-ralph-muted ml-1">(promo, list {fmtUSD(s.eval_cost_list)})</span>
                        )}
                      </div>
                    </div>
                  </div>
                  <div className="flex items-start justify-between gap-3">
                    <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Activation</div>
                    <div className="text-sm min-w-0 break-words text-right">
                      <span className="text-ralph-text">{s.activation_fee > 0 ? fmtUSD(s.activation_fee) : '—'}</span>
                    </div>
                  </div>
                  <div className="flex items-start justify-between gap-3">
                    <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Avg Days</div>
                    <div className="text-sm min-w-0 break-words text-right">
                      <div className="text-ralph-text">
                        {s.avg_eval_days.toFixed(1)} <span className="text-xs text-ralph-muted ml-1">{s.avg_days_source === 'winner_firm_scores' ? `(n=${s.scored_count})` : '(est)'}</span>
                      </div>
                    </div>
                  </div>
                  <div className="flex items-start justify-between gap-3">
                    <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Months</div>
                    <div className="text-sm min-w-0 break-words text-right">
                      <span className="text-ralph-text">{s.months_to_funded}</span>
                    </div>
                  </div>
                </div>
                <div className="flex items-center justify-between gap-3 mt-4 pt-3 border-t border-ralph-border">
                  <div className="text-xs uppercase tracking-wider text-ralph-muted">Cost to Funded</div>
                  <div className="text-lg font-bold text-ralph-text">{fmtUSD(s.cost_to_funded)}</div>
                </div>
              </div>
            ))}
        </div>
      </div>

      {/* Descriptive legacy scenario planner. Purchase advice lives in the canonical contract. */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-lg font-semibold text-ralph-text">Descriptive Cost/Speed Scenarios</h2>
            <p className="text-ralph-muted text-xs mt-1">
              Legacy what-if metric only: sorts by average evaluation days, then cost. It is not purchase advice and does not estimate net received cash.
            </p>
          </div>
          <a href="/leaderboard?view=opportunities" className="rounded bg-ralph-accent px-3 py-2 text-sm font-medium text-white hover:bg-ralph-accent/80">
            Open canonical Opportunities
          </a>
        </div>
        <p className="text-ralph-muted text-xs mt-1">
          Greedy: sort by avg_eval_days ASC then cost ASC, fit within budget,
          cap each firm at 5 picks.
        </p>

        <div className="flex items-end gap-3 mt-4 flex-wrap">
          <div>
            <label className="block text-xs text-ralph-muted mb-1">Budget (USD)</label>
            <input
              type="number"
              min={1}
              step={1}
              value={budget}
              onChange={(e) => setBudget(e.target.value)}
              className="bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text w-40"
            />
          </div>
          <button
            onClick={runOptimizer}
            disabled={optimizing}
            className="px-4 py-2 bg-ralph-accent text-white rounded hover:bg-ralph-accent/80 disabled:opacity-50"
          >
            {optimizing ? 'Calculating…' : 'Compare cost/speed mix'}
          </button>
        </div>

        {optimize && (
          <div className="mt-4 space-y-3">
            <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-sm">
              <div>
                <div className="text-ralph-muted text-xs">Picks</div>
                <div className="text-ralph-text font-bold">{optimize.pick_count}</div>
              </div>
              <div>
                <div className="text-ralph-muted text-xs">Allocated</div>
                <div className="text-ralph-text font-bold">{fmtUSD(optimize.total_allocated)}</div>
              </div>
              <div>
                <div className="text-ralph-muted text-xs">Remaining</div>
                <div className="text-ralph-text font-bold">{fmtUSD(optimize.remaining)}</div>
              </div>
              <div>
                <div className="text-ralph-muted text-xs">Avg Days/Pick</div>
                <div className="text-ralph-text font-bold">
                  {optimize.expected_avg_days_to_pass.toFixed(1)}d
                </div>
              </div>
            </div>

            {optimize.pick_count === 0 ? (
              <div className="text-ralph-muted text-sm">
                Budget too small for any single firm option. Lowest cost-to-funded is{' '}
                {fmtUSD(Math.min(...scenarios.map((s) => s.cost_to_funded)))}.
              </div>
            ) : (
              <>
                <div className="hidden lg:block">
                  <table className="w-full text-sm">
                    <thead className="bg-ralph-bg text-ralph-muted text-xs uppercase">
                      <tr>
                        <th className="px-4 py-2 text-left">#</th>
                        <th className="px-4 py-2 text-left">Firm</th>
                        <th className="px-4 py-2 text-right">Size</th>
                        <th className="px-4 py-2 text-right">Avg Days</th>
                        <th className="px-4 py-2 text-right">Cost</th>
                      </tr>
                    </thead>
                    <tbody>
                      {optimize.picks.map((p, i) => (
                        <tr
                          key={`${i}-${p.firm}-${p.account_size}`}
                          className="border-t border-ralph-border"
                        >
                          <td className="px-4 py-2 text-ralph-muted">{i + 1}</td>
                          <td className="px-4 py-2"><FirmBadge firm={p.firm} /></td>
                          <td className="px-4 py-2 text-right">${(p.account_size / 1000).toFixed(0)}K</td>
                          <td className="px-4 py-2 text-right">{p.avg_eval_days.toFixed(1)}</td>
                          <td className="px-4 py-2 text-right font-medium">{fmtUSD(p.cost)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <div className="lg:hidden divide-y divide-ralph-border bg-ralph-bg/40 rounded">
                  {optimize.picks.map((p, i) => (
                    <div key={`${i}-${p.firm}-${p.account_size}`} className="p-3">
                      <div className="flex items-center gap-2 mb-2">
                        <span className="text-ralph-muted text-xs font-mono">#{i + 1}</span>
                        <FirmBadge firm={p.firm} />
                      </div>
                      <div className="space-y-1.5">
                        <div className="flex items-start justify-between gap-3">
                          <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Size</div>
                          <div className="text-sm min-w-0 break-words text-right">
                            <span className="text-ralph-text">${(p.account_size / 1000).toFixed(0)}K</span>
                          </div>
                        </div>
                        <div className="flex items-start justify-between gap-3">
                          <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Avg Days</div>
                          <div className="text-sm min-w-0 break-words text-right">
                            <span className="text-ralph-text">{p.avg_eval_days.toFixed(1)}</span>
                          </div>
                        </div>
                        <div className="flex items-start justify-between gap-3">
                          <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Cost</div>
                          <div className="text-sm min-w-0 break-words text-right">
                            <span className="text-ralph-text font-medium">{fmtUSD(p.cost)}</span>
                          </div>
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              </>
            )}

            <p className="text-ralph-muted text-xs italic">{optimize.note}</p>
          </div>
        )}
      </div>
    </div>
  );
}
