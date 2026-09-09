import Link from 'next/link';

export const dynamic = 'force-dynamic';
export const revalidate = 0;

type RecordValue = Record<string, unknown>;
type SearchParams = { page?: string | string[] };

type Campaign = {
  schema_version: string;
  generated_at: string;
  overall: 'healthy' | 'degraded' | 'blocked';
  catalog: RecordValue;
  completion: RecordValue;
  lanes: Record<string, number>;
  states: Record<string, number>;
  blockers: Record<string, number>;
  targets: { total: number; limit: number; offset: number; items: Target[] };
  fingerprint_history: RecordValue[];
  supersession: RecordValue;
  controller: RecordValue;
  reverse_audit: RecordValue;
  reverse_check: RecordValue | null;
  capacity: RecordValue;
  remediation: RecordValue;
  breadth: RecordValue;
  next_five_forecasts: Target[];
  slo: { checks: SloCheck[]; alerts: string[]; stop_conditions: string[] };
  activation_readiness: RecordValue;
};

type Target = {
  target_id: string;
  key: string;
  identity: RecordValue | null;
  lifecycle: string;
  lane: number;
  current_lanes: number;
  pooled: Record<string, number>;
  remaining_gaps: Record<string, number>;
  velocity: { per_day: number };
  forecast: { projected_days: number | null; projected_date: string | null };
  blockers: string[];
  fingerprint: string | null;
  supersession?: RecordValue;
};

type SloCheck = { id: string; ok: boolean; blocking: boolean; evidence: RecordValue };

const PAGE_SIZE = 50;

function apiBase() {
  return process.env.RALPH_API_INTERNAL_URL || 'http://127.0.0.1:4000';
}

function isRecord(value: unknown): value is RecordValue {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}

function isCampaign(value: unknown): value is Campaign {
  if (!isRecord(value) || value.schema_version !== 'evidence-velocity-campaign/v1') return false;
  const requiredObjects = ['catalog', 'completion', 'lanes', 'states', 'blockers', 'targets', 'supersession', 'controller', 'capacity', 'breadth', 'slo'];
  return requiredObjects.every((key) => isRecord(value[key]))
    && Array.isArray(value.fingerprint_history)
    && Array.isArray(value.next_five_forecasts)
    && Array.isArray((value.slo as RecordValue).checks)
    && Array.isArray((value.slo as RecordValue).alerts)
    && Array.isArray((value.slo as RecordValue).stop_conditions)
    && typeof value.overall === 'string';
}

async function loadCampaign(page: number): Promise<Campaign> {
  const secret = process.env.RALPH_API_INTERNAL_SECRET;
  if (!secret) throw new Error('RALPH_API_INTERNAL_SECRET is not configured for the dashboard service.');
  const offset = (page - 1) * PAGE_SIZE;
  const response = await fetch(`${apiBase()}/api/forward-test/campaign?limit=${PAGE_SIZE}&offset=${offset}`, {
    headers: { Authorization: `Bearer ${secret}` },
    cache: 'no-store',
  });
  if (!response.ok) throw new Error(`Campaign API returned HTTP ${response.status}.`);
  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    throw new Error('Campaign API returned invalid JSON.');
  }
  if (!isCampaign(payload)) throw new Error('Campaign API returned an invalid evidence-velocity-campaign/v1 response.');
  return payload;
}

function text(value: unknown, fallback = '—') {
  if (value === null || value === undefined || value === '') return fallback;
  if (isRecord(value) || Array.isArray(value)) {
    return JSON.stringify(value);
  }
  return String(value);
}

function fields(value: unknown, fallback = '—') {
  if (!isRecord(value)) return text(value, fallback);
  const entries = Object.entries(value);
  return entries.length ? entries.map(([key, field]) => `${key}: ${text(field)}`).join(' · ') : fallback;
}

function number(value: unknown) {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : 0;
}

function percent(value: unknown) {
  return `${(number(value) * 100).toFixed(1)}%`;
}

function dateTime(value: unknown) {
  if (!value) return '—';
  const parsed = new Date(String(value));
  return Number.isFinite(parsed.getTime()) ? parsed.toLocaleString() : String(value);
}

function Summary({ title, values }: { title: string; values: Record<string, unknown> }) {
  return <section className="bg-ralph-card border border-ralph-border rounded-lg p-4">
    <h2 className="font-semibold text-ralph-text mb-3">{title}</h2>
    <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-sm">
      {Object.entries(values).map(([label, value]) => <div key={label}>
        <dt className="text-ralph-muted">{label}</dt><dd className="text-ralph-text break-words">{text(value)}</dd>
      </div>)}
    </dl>
  </section>;
}

function CounterList({ title, values }: { title: string; values: Record<string, number> }) {
  return <section className="bg-ralph-card border border-ralph-border rounded-lg p-4">
    <h2 className="font-semibold text-ralph-text mb-3">{title}</h2>
    {Object.keys(values).length === 0 ? <p className="text-sm text-ralph-muted">None</p> : <ul className="space-y-1 text-sm">
      {Object.entries(values).map(([key, value]) => <li key={key} className="flex justify-between gap-3"><span className="text-ralph-muted break-all">{key}</span><span>{value}</span></li>)}
    </ul>}
  </section>;
}

function TargetTable({ targets }: { targets: Target[] }) {
  return <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
    <div className="overflow-x-auto"><table className="w-full text-sm">
      <thead><tr className="border-b border-ralph-border text-left text-ralph-muted">
        <th className="p-3">Exact target</th><th className="p-3">Lifecycle lane / state</th><th className="p-3">Current evidence lanes</th><th className="p-3">Evidence / gaps</th><th className="p-3">Velocity / forecast</th><th className="p-3">Blockers</th>
      </tr></thead>
      <tbody>{targets.map((target) => <tr key={target.target_id} className="border-b border-ralph-border/60 align-top">
        <td className="p-3"><div className="font-medium text-ralph-text break-all">{target.key}</div><div className="text-xs text-ralph-muted break-all">{fields(target.identity)} · {target.target_id}</div></td>
        <td className="p-3">{target.lane} / {target.lifecycle}{number(target.supersession?.predecessors) > 0 ? <span className="text-xs text-ralph-muted"> · superseded predecessor ×{number(target.supersession?.predecessors)}</span> : null}{target.supersession?.certificate_superseded === true ? <span className="text-xs text-red-300"> · certificate superseded (was {text(target.supersession?.demoted_from)}) · {text(target.supersession?.reason)}</span> : null}</td>
        <td className="p-3">{number(target.current_lanes)} / 4</td>
        <td className="p-3 text-xs"><div>{Object.entries(target.pooled || {}).map(([k, v]) => `${k}: ${v}`).join(' · ')}</div><div className="text-amber-300 mt-1">gaps: {Object.entries(target.remaining_gaps || {}).map(([k, v]) => `${k}: ${v}`).join(' · ')}</div></td>
        <td className="p-3">{number(target.velocity?.per_day).toFixed(2)}/day<br /><span className="text-xs text-ralph-muted">{target.forecast?.projected_days === null ? 'No forecast' : `${target.forecast.projected_days}d · ${dateTime(target.forecast.projected_date)}`}</span></td>
        <td className="p-3 text-xs text-red-300">{target.blockers?.length ? target.blockers.join(', ') : 'None'}</td>
      </tr>)}</tbody>
    </table></div>
  </div>;
}

export default async function CampaignPage({ searchParams }: { searchParams: Promise<SearchParams> }) {
  const resolved = await searchParams;
  const rawPage = Array.isArray(resolved.page) ? resolved.page[0] : resolved.page;
  const page = Math.max(1, Number.parseInt(rawPage || '1', 10) || 1);
  let campaign: Campaign;
  try {
    campaign = await loadCampaign(page);
  } catch (error) {
    return <div role="alert" className="border border-red-500/60 bg-red-500/10 rounded-lg p-6 text-red-200">
      <h1 className="text-xl font-bold">Forward-test campaign blocked</h1><p className="mt-2">{error instanceof Error ? error.message : 'Campaign data could not be loaded.'}</p>
      <p className="mt-2 text-sm">No healthy fallback is shown because this page is an operational control surface.</p>
    </div>;
  }
  const catalog = campaign.catalog;
  const completion = campaign.completion;
  const unresolvedSample = Array.isArray(completion.unresolved_sample) ? completion.unresolved_sample.map(String) : [];
  const unresolvedMore = Math.max(0, number(completion.unresolved_keys) - unresolvedSample.length);
  const controller = campaign.controller;
  const capacity = campaign.capacity;
  const breadth = campaign.breadth;
  const supersession = campaign.supersession;
  const supersessionSchemaVersions = Array.isArray(supersession.schema_versions) ? supersession.schema_versions : [];
  const totalPages = Math.max(1, Math.ceil(campaign.targets.total / campaign.targets.limit));
  const stop = campaign.slo.stop_conditions;
  const latest = isRecord(controller.latest) ? controller.latest : null;
  const dispositions = Array.isArray(controller.action_dispositions) ? controller.action_dispositions as RecordValue[] : [];
  const freshness = Array.isArray(controller.producer_freshness) ? controller.producer_freshness as RecordValue[] : [];
  const reverseCheck = campaign.reverse_check;

  return <div className="space-y-6">
    <header className="flex flex-wrap justify-between gap-4"><div><h1 className="text-2xl font-bold text-ralph-text">Forward-Test Evidence Campaign</h1><p className="text-sm text-ralph-muted mt-1">Read-only campaign operability projection · generated {dateTime(campaign.generated_at)}</p></div><span className={`px-3 py-1 rounded border h-fit font-semibold ${campaign.overall === 'healthy' ? 'border-ralph-success text-ralph-success' : 'border-red-500 text-red-300'}`}>{campaign.overall.toUpperCase()}</span></header>
    {stop.length > 0 && <div role="alert" className="border border-red-500/60 bg-red-500/10 rounded-lg p-4 text-red-200"><b>STOP — activation blocked:</b> {stop.join(', ')}</div>}

    <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
      <Summary title="Certification progress" values={{ 'Certified / dynamic current': `${number(catalog.certified_unique_keys)} / ${number(catalog.current)}`, 'Dynamic completion': `${number(catalog.completion_percentage).toFixed(1)}%`, 'Historical baseline': number(catalog.baseline), 'Current denominator delta': number(catalog.delta), 'Exact targets': campaign.targets.total }} />
      <Summary title="Capacity (observe-only)" values={{ Configured: number(capacity.configured_numbered_accounts), 'Available bench': number(capacity.active_bench_accounts), 'Enabled bench': number(capacity.occupied_active_bench_seats), 'Cold spares': number(capacity.cold_spares), 'Safe ceiling': text(capacity.safe_capacity_ceiling, 'MISSING — blocking') }} />
      <Summary title="Breadth" values={{ 'Strategy types': number(breadth.unique_strategy_types), Categories: number(breadth.unique_categories), Instruments: number(breadth.unique_instruments), 'Low-frequency share': `${percent(breadth.low_frequency_exact_target_share)} / 25.0%`, 'Low-frequency targets': number(breadth.low_frequency_exact_targets) }} />
      <section className="bg-ralph-card border border-ralph-border rounded-lg p-4">
        <h2 className="font-semibold text-ralph-text mb-3">Completion claim (AC-9)</h2>
        <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-sm">
          <div><dt className="text-ralph-muted">Claimable</dt><dd className={completion.claimable === true ? 'text-ralph-text' : 'text-red-300'}>{completion.claimable === true ? 'YES' : 'NO'}</dd></div>
          <div><dt className="text-ralph-muted">Reason</dt><dd className="text-ralph-text break-words">{text(completion.reason)}</dd></div>
          <div><dt className="text-ralph-muted">Candidate-backed keys</dt><dd>{number(completion.candidate_backed_keys)}</dd></div>
          <div><dt className="text-ralph-muted">Certified</dt><dd>{number(completion.certified_candidate_backed_keys)}</dd></div>
          <div><dt className="text-ralph-muted">Externally blocked</dt><dd>{number(completion.externally_blocked_keys)}</dd></div>
          <div><dt className="text-ralph-muted">Unresolved</dt><dd>{number(completion.unresolved_keys)}</dd></div>
          <div className="col-span-2"><dt className="text-ralph-muted">Candidate-backed completion</dt><dd>{number(catalog.candidate_backed_completion_percentage).toFixed(1)}%</dd></div>
        </dl>
        {unresolvedSample.length > 0 && <p className="mt-3 text-xs text-ralph-muted">Unresolved sample: {unresolvedSample.join(', ')}{completion.unresolved_truncated === true ? ` … (+${unresolvedMore} more)` : ''}</p>}
      </section>
    </div>
    <div className="grid gap-4 md:grid-cols-3"><CounterList title="Lanes" values={campaign.lanes} /><CounterList title="Lifecycle states" values={campaign.states} /><CounterList title="Blockers" values={campaign.blockers} /></div>

    <section className="bg-ralph-card border border-ralph-border rounded-lg p-4"><h2 className="font-semibold text-ralph-text mb-3">Controller plan and producer freshness</h2><div className="grid gap-4 md:grid-cols-3 text-sm"><div><span className="text-ralph-muted">Latest plan</span><p>{latest ? `${text(latest.plan_hash)} · ${text(latest.mode)} · ${dateTime(latest.generated_at)}` : 'No plan — blocked'}</p><p className="text-ralph-muted break-words">{latest ? fields(latest.body_summary) : ''}</p></div><div><span className="text-ralph-muted">Planned vs applied seat changes</span><p>{number(controller.planned_count)} planned / {number(controller.applied_count)} applied</p>{dispositions.map((row, index) => <p className="text-xs text-ralph-muted" key={index}>{text(row.disposition)}: {number(row.applied_count)}/{number(row.count)}</p>)}</div><div><span className="text-ralph-muted">Producer freshness</span>{freshness.length ? freshness.map((row, index) => <p className="text-xs" key={index}>{text(row.producer)}: {row.is_fresh === true ? 'fresh' : 'STALE'} · {dateTime(row.observed_at)}</p>) : <p>No producer evidence — blocked</p>}</div></div></section>

    <section className="bg-ralph-card border border-ralph-border rounded-lg p-4"><h2 className="font-semibold text-ralph-text mb-2">Independent reverse check</h2>{reverseCheck ? <p className={reverseCheck.status === 'healthy' ? 'text-sm text-ralph-success' : 'text-sm text-red-300'}>{text(reverseCheck.status).toUpperCase()} · {dateTime(reverseCheck.run_at)} · receipt {text(reverseCheck.receipt_hash)}</p> : <p className="text-sm text-red-300">No durable reverse-check receipt — investigate scheduler/controller liveness.</p>}</section>

    <section className="bg-ralph-card border border-ralph-border rounded-lg p-4"><h2 className="font-semibold text-ralph-text mb-3">Next five forecasts</h2>{campaign.next_five_forecasts.length ? <ol className="grid gap-2 md:grid-cols-5 text-sm">{campaign.next_five_forecasts.map((target) => <li key={target.target_id}><b className="break-all">{target.key}</b><br />{target.forecast.projected_days}d · {number(target.velocity.per_day).toFixed(2)}/day</li>)}</ol> : <p className="text-ralph-muted">No forecastable targets.</p>}</section>

    <section className="bg-ralph-card border border-ralph-border rounded-lg p-4"><h2 className="font-semibold text-ralph-text mb-3">SLO checks and activation readiness</h2><div className="space-y-2 text-sm">{campaign.slo.checks.map((check) => <div key={check.id} className={check.ok ? 'text-ralph-text' : 'text-red-300'}>{check.ok ? '✓' : '✕'} {check.id}{check.blocking ? ' (blocking)' : ''}</div>)}</div><p className="mt-3 text-sm text-ralph-muted">Alerts: {campaign.slo.alerts.length ? campaign.slo.alerts.join(', ') : 'none'} · #1097: {text(campaign.remediation.evidence)} · observe-only: {String(campaign.activation_readiness.observe_only)} · ready: {String(campaign.activation_readiness.ready)}</p></section>

    <div className="grid gap-4 md:grid-cols-2"><section className="bg-ralph-card border border-ralph-border rounded-lg p-4"><h2 className="font-semibold text-ralph-text mb-3">Fingerprint history</h2>{campaign.fingerprint_history.length ? <ul className="space-y-1 text-sm">{campaign.fingerprint_history.slice(0, 20).map((event, index) => <li key={index}>{text(event.event_type)} · {text(event.archetype_key ?? event.key)} · {dateTime(event.created_at)} · {text(event.execution_fingerprint)}{event.supersedes_fingerprint ? ` · supersedes ${text(event.supersedes_fingerprint)}` : ''}{event.historical_schema === true ? ` · [historical schema ${text(event.fingerprint_schema_version)}]` : ''}</li>)}</ul> : <p className="text-ralph-muted">No fingerprint history returned.</p>}</section>
    <section className="bg-ralph-card border border-ralph-border rounded-lg p-4"><h2 className="font-semibold text-ralph-text mb-3">Supersession</h2>{number(supersession.events_total) === 0 ? <p className="text-sm text-ralph-muted">No supersession events recorded.</p> : <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-sm"><div><dt className="text-ralph-muted">Events</dt><dd>{number(supersession.events_total)}</dd></div><div><dt className="text-ralph-muted">Historical schema events</dt><dd>{number(supersession.historical_schema_events)}</dd></div><div><dt className="text-ralph-muted">Keys with supersession</dt><dd>{number(supersession.keys_with_supersession)}</dd></div><div><dt className="text-ralph-muted">Catalog keys with superseded predecessor</dt><dd>{number(supersession.catalog_keys_with_superseded_predecessor)}</dd></div><div className="col-span-2"><dt className="text-ralph-muted">Schema versions</dt><dd className="break-words">{supersessionSchemaVersions.length ? supersessionSchemaVersions.map(String).join(', ') : '—'}</dd></div></dl>}</section></div>

    <section className="space-y-3"><div className="flex justify-between items-center"><h2 className="text-lg font-semibold text-ralph-text">Exact targets</h2><span className="text-sm text-ralph-muted">Page {page} of {totalPages} · {campaign.targets.total} total</span></div><TargetTable targets={campaign.targets.items} /><div className="flex justify-between"><Link className={`text-sm ${page <= 1 ? 'pointer-events-none text-ralph-muted' : 'text-ralph-accent'}`} href={`/forward-test/campaign?page=${page - 1}`}>Previous</Link><Link className={`text-sm ${page >= totalPages ? 'pointer-events-none text-ralph-muted' : 'text-ralph-accent'}`} href={`/forward-test/campaign?page=${page + 1}`}>Next</Link></div></section>
  </div>;
}
