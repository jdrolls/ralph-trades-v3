'use client';

import type { OpportunityResponse, RiskInstrumentConcentration, RiskStrategyTypeConcentration } from '@/lib/api';

type OpportunityRow = OpportunityResponse['items'][number];

interface OpportunityLeaderboardProps {
  response?: OpportunityResponse | null;
  loading?: boolean;
  error?: string | null;
  portfolioContext?: { fetchedAt: string; instruments: RiskInstrumentConcentration[]; strategyTypes: RiskStrategyTypeConcentration[] } | null;
}

function money(value: number | null | undefined, currency = 'USD'): string {
  if (value == null || !Number.isFinite(Number(value))) return '—';
  return new Intl.NumberFormat('en-US', { style: 'currency', currency, maximumFractionDigits: 2 }).format(Number(value));
}

function number(value: number | null | undefined, digits = 1): string {
  return value == null || !Number.isFinite(Number(value)) ? '—' : Number(value).toFixed(digits);
}

function moneyTone(value: number | null | undefined): string {
  return value == null ? 'text-ralph-muted' : Number(value) < 0 ? 'text-red-300' : Number(value) > 0 ? 'text-emerald-300' : 'text-ralph-text';
}

function objective(row: OpportunityRow, stage: string | undefined): { label: string; value: string; tone: string } {
  if (stage === 'new_eval_attempt') {
    const evaluation = row.economics.evaluation;
    const probability = evaluation?.pass_probability ?? row.objective?.value ?? row.economics.pass_probability;
    return { label: 'Eval pass probability', value: probability == null ? '—' : `${number(probability * 100)}%`, tone: 'text-ralph-text' };
  }
  return { label: 'Net received cash', value: money(row.economics.net_received, row.economics.currency), tone: moneyTone(row.economics.net_received) };
}

function State({ title, children, tone = 'muted' }: { title: string; children: React.ReactNode; tone?: 'muted' | 'error' }) {
  return (
    <div role={tone === 'error' ? 'alert' : undefined} className="rounded-lg border border-ralph-border bg-ralph-card px-5 py-10 text-center">
      <p className={tone === 'error' ? 'font-medium text-red-300' : 'font-medium text-ralph-text'}>{title}</p>
      <p className="mt-2 text-sm text-ralph-muted">{children}</p>
    </div>
  );
}

function Evidence({ row, portfolioContext }: { row: OpportunityRow; portfolioContext?: OpportunityLeaderboardProps['portfolioContext'] }) {
  const recent = row.recent_30d_evidence;
  const comparable = row.comparable_evidence;
  const proof = row.execution_proof;
  const provenance = row.provenance;
  const instrumentExposure = portfolioContext?.instruments.find((entry) => entry.instrument === row.identity.instrument);
  const strategyExposure = portfolioContext?.strategyTypes.find((entry) => entry.strategy_type === row.identity.strategy_type);
  return (
    <details className="mt-3 rounded border border-ralph-border/70 bg-ralph-bg/40 px-3 py-2">
      <summary className="cursor-pointer text-sm font-medium text-ralph-accent">Evidence and provenance</summary>
      <div className="mt-3 grid gap-3 text-xs text-ralph-muted sm:grid-cols-2">
        <div><strong className="text-ralph-text">Recent 30d:</strong> {recent?.outcome_count ?? '—'} observations, {money(recent?.net_result, row.economics.currency)} · observed {recent?.observed_at ?? 'unknown'}{recent?.reason ? ` (${recent.reason})` : ''}</div>
        <div><strong className="text-ralph-text">Comparable outcomes:</strong> {comparable?.independent_outcome_groups ?? '—'} groups; {comparable?.failure_groups ?? '—'} failures. {comparable?.dependence_treatment}</div>
        <div><strong className="text-ralph-text">Uncertainty:</strong> {row.uncertainty?.method ?? '—'}, n={row.uncertainty?.effective_sample_size ?? '—'}, censored={row.uncertainty?.censored_count ?? '—'}, P05/P95 {money(row.uncertainty?.p05, row.economics.currency)} / {money(row.uncertainty?.p95, row.economics.currency)}</div>
        <div><strong className="text-ralph-text">Incremental fees:</strong> eval {money(row.economics.fees.evaluation, row.economics.currency)} · activation {money(row.economics.fees.activation, row.economics.currency)} · renewal {money(row.economics.fees.renewal, row.economics.currency)} · payout {money(row.economics.fees.payout, row.economics.currency)} · transactions {money(row.economics.fees.transaction, row.economics.currency)}</div>
        <div><strong className="text-ralph-text">Execution diagnostics:</strong> {proof?.type ?? 'none'} · {proof?.status ?? 'unavailable'}{proof?.key ? ` · ${proof.key}` : ''} · {proof?.scope ?? 'scope unknown'} · known {proof?.known_at ?? 'unknown'}. This is operational context, not a profitability gate.</div>
        <div><strong className="text-ralph-text">Portfolio concentration:</strong> {row.exposure.annotation ?? (portfolioContext
          ? `${instrumentExposure?.enabled_count ?? 0} enabled on ${row.identity.instrument ?? 'unknown instrument'}; ${strategyExposure?.enabled_count ?? 0} enabled ${row.identity.strategy_type ?? 'unknown type'} strategies (current context fetched ${portfolioContext.fetchedAt})`
          : row.exposure.reason.replaceAll('_', ' '))}</div>
        <div><strong className="text-ralph-text">Data cutoff:</strong> {provenance?.data_end ?? '—'} · as-of {provenance?.data_as_of ?? '—'}</div>
        <div><strong className="text-ralph-text">Longer OOS:</strong> {row.longer_oos_context.trade_count ?? '—'} trades · expectancy {number(row.longer_oos_context.expectancy, 2)} · {row.longer_oos_context.window_start ?? 'unknown'} to {row.longer_oos_context.window_end ?? 'unknown'}</div>
        <div><strong className="text-ralph-text">Historical edge:</strong> {row.historical_edge.verdict ?? 'unknown'} · {row.historical_edge.model_version ?? 'model unknown'} · {row.historical_edge.window_start ?? 'unknown'} to {row.historical_edge.window_end ?? 'unknown'}</div>
        <div><strong className="text-ralph-text">Economic versions:</strong> revision {provenance.source_revision} · {provenance.model_version} · {provenance.cost_model_version} · {provenance.fill_model_version} · {provenance.rule_version}</div>
        <div><strong className="text-ralph-text">Reasons:</strong> {row.reasons?.length ? row.reasons.join(', ') : 'none reported'}</div>
      </div>
    </details>
  );
}

function Readiness({ row }: { row: OpportunityRow }) {
  const status = row.readiness === 'execution_verified' ? 'Executable order data' : 'Account-fit result';
  return <span className="rounded bg-ralph-bg px-2 py-0.5 text-xs font-medium text-ralph-text">{status}</span>;
}

function RowSummary({ row, stage, recommended = false, link = true }: { row: OpportunityRow; stage: string | undefined; recommended?: boolean; link?: boolean }) {
  const identity = row.identity;
  const economics = row.economics;
  return (
    <>
      <div className="flex min-w-0 items-center gap-2">
        <span className="shrink-0 font-mono text-sm text-ralph-muted">{row.rank ?? '—'}</span>
        {link ? <a className="truncate font-medium text-ralph-text hover:text-ralph-accent" href={row.links.explorer}>
          {identity.winner_name || identity.strategy_type || row.winner_id}
        </a> : <span className="truncate font-medium text-ralph-text">{identity.winner_name || identity.strategy_type || row.winner_id}</span>}
        {recommended && <span className="rounded bg-ralph-accent/20 px-2 py-0.5 text-xs font-medium text-ralph-accent">Recommended next account</span>}
        <Readiness row={row} />
      </div>
      <div className="text-xs text-ralph-muted">{identity.strategy_type ?? '—'} · {identity.instrument ?? '—'} · {identity.session ?? '—'}</div>
      <div className="flex flex-wrap gap-x-5 gap-y-1 font-mono text-sm">
        <span className={objective(row, stage).tone}><span className="font-sans text-xs text-ralph-muted">{objective(row, stage).label}</span> {objective(row, stage).value}</span>
        <span><span className="font-sans text-xs text-ralph-muted">Purchase outlay</span> {money(economics.expected_purchase_outlay, economics.currency)}</span>
        <span><span className="font-sans text-xs text-ralph-muted">Total fees</span> {money(economics.fees.total, economics.currency)}</span>
        <span><span className="font-sans text-xs text-ralph-muted">First payout</span> {number(economics.first_payout_probability != null ? economics.first_payout_probability * 100 : null)}%</span>
        <span><span className="font-sans text-xs text-ralph-muted">Median first cash</span> {number(economics.time_to_first_cash_days)}d</span>
      </div>
      <div className="text-xs text-ralph-muted">Modeled receipts: {money(economics.trader_received, economics.currency)} trader cash · {money(economics.gross_received, economics.currency)} gross · {money(economics.net_received, economics.currency)} net. Actual received payouts are not included in this forecast.</div>
    </>
  );
}

function OpportunityRowView({ row, stage, recommended, portfolioContext }: { row: OpportunityRow; stage: string | undefined; recommended: boolean; portfolioContext?: OpportunityLeaderboardProps['portfolioContext'] }) {
  return (
    <details className="border-b border-ralph-border/40 last:border-0">
      <summary className="list-none cursor-pointer p-4 hover:bg-ralph-bg/50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-ralph-accent">
        <RowSummary row={row} stage={stage} recommended={recommended} link={false} />
      </summary>
      <div className="px-4 pb-4"><a className="text-sm text-ralph-accent hover:underline" href={row.links.explorer}>Open in Explorer</a><Evidence row={row} portfolioContext={portfolioContext} /></div>
    </details>
  );
}

export default function OpportunityLeaderboard({ response, loading = false, error = null, portfolioContext = null }: OpportunityLeaderboardProps) {
  if (loading) return <State title="Loading opportunities…">Fetching the canonical snapshot.</State>;
  if (error) return <State title="Unable to load opportunities" tone="error">{error}</State>;
  if (!response) return <State title="Opportunities unavailable">No canonical response was received.</State>;
  if (!response.availability.source_available) return <State title="Opportunity evidence unavailable">The immutable source is unavailable; no legacy ranking was substituted.</State>;
  if (!response.availability.healthy && !response.items.length) return <State title="Opportunity snapshot unavailable">Canonical status: {response.availability.status.replaceAll('_', ' ')}. Refresh or select the snapshot again; no substitute ranking was shown.</State>;
  if (!response.items.length) return <State title="No opportunities in this snapshot">No profitable, account-compatible rows were returned for this snapshot.</State>;

  const degraded = !response.availability.healthy;
  return (
    <section aria-label="Canonical account opportunities" className="overflow-hidden rounded-lg border border-ralph-border bg-ralph-card">
      <div className="border-b border-ralph-border px-4 py-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="font-semibold text-ralph-text">Opportunities</h2>
          <span className="text-xs text-ralph-muted">Canonical account-fit profitability order · {response.request.firm} / {response.request.product} / {response.request.plan} · ${response.request.account_size.toLocaleString()} · {response.request.horizon_days}-day horizon · as of {response.snapshot.as_of}</span>
        </div>
        {degraded && <p role="status" className="mt-2 text-sm text-amber-300">Snapshot is {response.availability.status.replaceAll('_', ' ')}. Values are shown with their evidence state.</p>}
        <p className="mt-2 text-xs text-ralph-muted">
          Considered {response.availability.counts.considered} · account-compatible {response.availability.counts.recommendation_eligible} · technical exclusions {response.availability.counts.excluded}
        </p>
        {Object.keys(response.availability.reason_counts).length > 0 && (
          <p className="mt-1 text-xs text-ralph-muted">Evidence states: {Object.entries(response.availability.reason_counts).map(([reason, count]) => `${reason.replaceAll('_', ' ')} (${count})`).join(' · ')}</p>
        )}
      </div>
      <div className="hidden overflow-x-auto lg:block">
        <table className="w-full text-sm">
          <caption className="sr-only">Ranked opportunities in server-provided canonical order</caption>
          <thead><tr className="border-b border-ralph-border bg-ralph-bg/50 text-left text-xs uppercase tracking-wider text-ralph-muted">
            <th className="px-4 py-3">Rank</th><th className="px-4 py-3">Strategy / product</th><th className="px-4 py-3 text-right">{response.request.stage === 'new_eval_attempt' ? 'Eval pass probability' : 'Net received cash'}</th><th className="px-4 py-3 text-right">Outlay</th><th className="px-4 py-3 text-right">First payout</th><th className="px-4 py-3">Diagnostics</th>
          </tr></thead>
          <tbody>{response.items.map((row) => <tr key={`${row.evaluation_key}-${row.winner_id}`} className="border-b border-ralph-border/40 align-top last:border-0"><td className="px-4 py-4 font-mono text-ralph-muted">{row.rank ?? '—'}</td><td className="px-4 py-4"><RowSummary row={row} stage={response.request.stage} recommended={response.recommendation?.winner_id === row.winner_id} /></td><td className={`px-4 py-4 text-right font-mono ${objective(row, response.request.stage).tone}`}>{objective(row, response.request.stage).value}<div className="text-xs font-sans text-ralph-muted">canonical objective</div></td><td className="px-4 py-4 text-right font-mono">{money(row.economics.expected_purchase_outlay, row.economics.currency)}</td><td className="px-4 py-4 text-right font-mono">{number(row.economics.first_payout_probability != null ? row.economics.first_payout_probability * 100 : null)}%</td><td className="min-w-[220px] px-4 py-4"><Evidence row={row} portfolioContext={portfolioContext} /></td></tr>)}</tbody>
        </table>
      </div>
      <div className="divide-y divide-ralph-border lg:hidden">{response.items.map((row) => <OpportunityRowView key={`${row.evaluation_key}-${row.winner_id}`} row={row} stage={response.request.stage} recommended={response.recommendation?.winner_id === row.winner_id} portfolioContext={portfolioContext} />)}</div>
    </section>
  );
}
