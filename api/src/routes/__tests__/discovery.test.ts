import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import type { Hono } from 'hono';

process.env.RALPH_API_INTERNAL_SECRET = 'discovery-test-secret-32-characters';
const auth = { authorization: `Bearer ${process.env.RALPH_API_INTERNAL_SECRET}` };
const policy = { version: 'account-fit-profitability/v1', validation_status: 'validated', validation_report_hash: 'b'.repeat(64), thresholds: { min_recent_trades: 10, max_source_age_days: 7, max_failure_probability: 0.5, max_drawdown: 1000, min_blocks: 1 } };
const item = (id: string) => ({ candidate_id: id, diversity_key: id, strategy: { instrument: 'NQ', session: 'RTH' }, research: { recommendation_eligible: true, status: 'qualified', source_age_days: 1, recent: { status: 'observed_positive', net_profit: 100, max_drawdown: 10, trades: 20, strength: 80 }, forward: { status: 'measured', total_pass_probability: 0.8, pass_probability_5_sessions: 0.8, failure_probability: 0.1, blocks: 2 } }, product: { goal: 'evaluation', product: 'apex', firm: 'apex', plan: '50k', account_type: 'evaluation' }, execution: { status: 'research_only' }, economic: { status: 'unknown', costs: null } });
const payload = () => ({ contract_version: 'discovery-evidence/v1', publication_id: '11111111-1111-4111-8111-111111111111', as_of: new Date().toISOString(), source: { snapshot_id: 'snapshot-1', snapshot_hash: 'a'.repeat(64), revision: 'r1' }, policy: { ...policy, thresholds: { ...policy.thresholds } }, population: { candidate_count: 2 }, items: [item('a'), item('b')] });
let rows: unknown[] = [];
const sql = ((strings: TemplateStringsArray, ...values: unknown[]) => Promise.resolve(rows)) as unknown as { (...args: unknown[]): Promise<unknown[]> };
mock.module('../../db', () => ({ sql }));
let router: Hono;
beforeAll(async () => { router = (await import('../discovery')).default; });
beforeEach(() => { rows = [{ publication_id: '11111111-1111-4111-8111-111111111111', payload: payload() }]; });

describe('GET /api/discovery/shortlist', () => {
  test.serial('keeps stale evidence visible as diagnostics for latest and pinned replay', async () => {
    (rows[0] as any).payload.as_of = '2000-01-01T00:00:00Z';
    const latest = await router.request('/api/discovery/shortlist', { headers: auth });
    expect(latest.status).toBe(200);
    expect((await latest.json()).replay_context).toEqual({ mode: 'current_discovery', refreshed: false });
    const pinned = await router.request('/api/discovery/shortlist?publication_id=11111111-1111-4111-8111-111111111111', { headers: auth });
    expect(pinned.status).toBe(200);
    const body = await pinned.json();
    expect(body.replay_context).toEqual({ mode: 'pinned_snapshot', refreshed: false });
    expect(body.items.map((entry: { candidate_id: string }) => entry.candidate_id)).toEqual(['a', 'b']);
  });
  test.serial('requires bearer authentication', async () => { expect((await router.request('/api/discovery/shortlist')).status).toBe(401); });
  test.serial('reports absent publication as unavailable', async () => { rows = []; expect((await router.request('/api/discovery/shortlist', { headers: auth })).status).toBe(503); });
  test.serial('does not turn historical policy thresholds into an approval veto', async () => { (rows[0] as any).payload.policy.thresholds.max_failure_probability = 2; expect((await router.request('/api/discovery/shortlist', { headers: auth })).status).toBe(200); });
  test.serial('pins pagination and applies supported filters without changing rank', async () => {
    const response = await router.request('/api/discovery/shortlist?limit=1&offset=1&goal=evaluation&instrument=NQ&session=RTH', { headers: auth });
    const body = await response.json();
    expect(response.status).toBe(200);
    expect(body.items.map((entry: { candidate_id: string }) => entry.candidate_id)).toEqual(['b']);
    expect(body.pagination).toMatchObject({ limit: 1, offset: 1, total: 2 });
  });
  test.serial('rejects unsupported fee/account query keys and keeps supplied overlay out of rank', async () => {
    expect((await router.request('/api/discovery/shortlist?foo=bar', { headers: auth })).status).toBe(400);
    const response = await router.request('/api/discovery/shortlist?account_size=50000&evaluation_fee=20&activation_fee=80', { headers: auth });
    const body = await response.json();
    expect(body.economic_overlay).toMatchObject({ status: 'supplied', affects_ranking: false, account_size: 50000, costs: { evaluation_fee: 20, activation_fee: 80 } });
  });
  test.serial('keeps normal no-fee discovery explicit and filters supported product identity', async () => {
    const response = await router.request('/api/discovery/shortlist?firm=apex&plan=50k&account_type=evaluation', { headers: auth });
    const body = await response.json();
    expect(response.status).toBe(200);
    expect(body.items).toHaveLength(2);
    expect(body.economic_overlay).toMatchObject({ status: 'unknown', compatibility: 'unknown', costs: { evaluation_fee: null, activation_fee: null }, cost_status: 'unknown', affects_ranking: false });
  });
  test.serial('returns research without recommendation when an unknown product filter matches nothing', async () => {
    const response = await router.request('/api/discovery/shortlist?product=unknown-product', { headers: auth });
    const body = await response.json();
    expect(response.status).toBe(200);
    expect(body.items).toEqual([]);
    expect(body.research_only).toEqual([]);
    expect(body.economic_overlay.status).toBe('unknown');
  });
  test.serial('reports supplied account size compatibility without changing rank', async () => {
    const response = await router.request('/api/discovery/shortlist?account_size=50000&activation_fee=0', { headers: auth });
    const body = await response.json();
    expect(body.economic_overlay).toMatchObject({ status: 'supplied', compatibility: 'unknown', costs: { activation_fee: 0, evaluation_fee: null }, affects_ranking: false });
  });
});
