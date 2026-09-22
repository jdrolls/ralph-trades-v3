import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import type { Hono } from 'hono';

process.env.RALPH_API_INTERNAL_SECRET = 'discovery-test-secret-32-characters';
process.env.RALPH_FINDSTRATEGY_READ_SECRET = 'findstrategy-read-test-secret-32-characters';
const auth = { authorization: `Bearer ${process.env.RALPH_API_INTERNAL_SECRET}` };
const findStrategyReadAuth = { authorization: `Bearer ${process.env.RALPH_FINDSTRATEGY_READ_SECRET}` };
const policy = { version: 'account-fit-profitability/v1', validation_status: 'validated', validation_report_hash: 'b'.repeat(64), thresholds: { min_recent_trades: 10, max_source_age_days: 7, max_failure_probability: 0.5, max_drawdown: 1000, min_blocks: 1 } };
const item = (id: string, product: Record<string, unknown> = {}) => ({ candidate_id: id, diversity_key: id, strategy: { instrument: 'NQ', session: 'RTH' }, research: { recommendation_eligible: true, status: 'qualified', source_age_days: 1, recent: { status: 'observed_positive', net_profit: 100, max_drawdown: 10, trades: 20, strength: 80 }, forward: { status: 'measured', total_pass_probability: 0.8, pass_probability_5_sessions: 0.8, failure_probability: 0.1, blocks: 2 } }, product: { goal: 'evaluation', product: 'apex', firm: 'apex', plan: '50k', account_type: 'evaluation', account_size: 50000, ...product }, execution: { status: 'research_only' }, economic: { status: 'unknown', costs: null } });
const payload = () => ({ contract_version: 'discovery-evidence/v1', publication_id: '11111111-1111-4111-8111-111111111111', as_of: new Date().toISOString(), source: { snapshot_id: 'snapshot-1', snapshot_hash: 'a'.repeat(64), revision: 'r1' }, policy: { ...policy, thresholds: { ...policy.thresholds } }, population: { candidate_count: 2 }, items: [item('a'), item('b')] });
let rows: unknown[] = [];
let rowQueue: unknown[][] | null = null;
const tx = ((_strings: TemplateStringsArray, ..._values: unknown[]) => Promise.resolve(rowQueue?.shift() ?? rows)) as unknown as { (...args: unknown[]): Promise<unknown[]> };
const sql = { begin: async (_mode: string, callback: (transaction: typeof tx) => Promise<unknown>) => callback(tx) };
mock.module('../../db', () => ({ sql }));
let router: Hono;
beforeAll(async () => { router = (await import('../discovery')).default; });
beforeEach(() => { rowQueue = null; rows = [{ publication_id: '11111111-1111-4111-8111-111111111111', payload: payload() }]; });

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
  test.serial('accepts the scoped FindStrategy credential and preserves the internal bearer', async () => {
    expect((await router.request('/api/discovery/shortlist', { headers: findStrategyReadAuth })).status).toBe(200);
    expect((await router.request('/api/discovery/shortlist', { headers: auth })).status).toBe(200);
  });
  test.serial('rejects missing or wrong scoped credentials and rejects non-GET requests', async () => {
    expect((await router.request('/api/discovery/shortlist')).status).toBe(401);
    expect((await router.request('/api/discovery/shortlist', { headers: { authorization: 'Bearer wrong-test-token' } })).status).toBe(401);
    expect((await router.request('/api/discovery/shortlist', { method: 'POST', headers: findStrategyReadAuth })).status).toBe(401);
  });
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
  test.serial('rejects account sizes outside the PostgreSQL integer range before querying', async () => {
    expect((await router.request('/api/discovery/shortlist?account_size=2147483648', { headers: auth })).status).toBe(400);
  });
  test.serial('rejects pagination offsets beyond the bounded full-universe envelope', async () => {
    expect((await router.request('/api/discovery/shortlist?offset=500001', { headers: auth })).status).toBe(400);
  });
  test.serial('keeps normal no-fee discovery explicit and filters supported product identity', async () => {
    const response = await router.request('/api/discovery/shortlist?firm=apex&plan=50k&account_type=evaluation', { headers: auth });
    const body = await response.json();
    expect(response.status).toBe(200);
    expect(body.items).toHaveLength(2);
    expect(body.economic_overlay).toMatchObject({ status: 'unknown', compatibility: 'unknown', costs: { evaluation_fee: null, activation_fee: null }, cost_status: 'unknown', affects_ranking: false });
  });
  test.serial('filters mixed-firm publication in server order and reports product availability', async () => {
    (rows[0] as any).payload.items = [
      { ...item('apex-a', { plan: '50k', drawdown_type: 'intraday', platform: 'tradovate', rule_version: 'a1' }), winner_id: 'a' },
      { ...item('goat-a', { firm: 'goat', product: 'evaluation', plan: 'eod-challenge', drawdown_type: 'eod', platform: 'tradovate', rule_version: 'g1' }), winner_id: 'a' },
      { ...item('apex-b', { plan: '50k', drawdown_type: 'intraday', platform: 'tradovate', rule_version: 'a1' }), winner_id: 'b' },
      { ...item('goat-b', { firm: 'goat', product: 'evaluation', plan: 'eod-challenge', drawdown_type: 'eod', platform: 'tradovate', rule_version: 'g1' }), winner_id: 'b' },
    ];
    const products = [(rows[0] as any).payload.items[0].product, (rows[0] as any).payload.items[1].product];
    (rows[0] as any).payload.population = { candidate_count: 4, winner_inventory_count: 2,
      published_winner_count: 2, winner_excluded_count: 0, winner_exclusions: [],
      scenario_excluded_count: 0, scenario_exclusions: [], product_availability: [
        { product: products[0], status: 'available', candidate_count: 2 },
        { product: products[1], status: 'available', candidate_count: 2 },
      ] };
    const response = await router.request('/api/discovery/shortlist?firm=goat&account_size=50000', { headers: auth });
    const body = await response.json();
    expect(response.status).toBe(200);
    expect(body.items.map((entry: { candidate_id: string }) => entry.candidate_id)).toEqual(['goat-a', 'goat-b']);
    expect(body.population).toMatchObject({ filtered_candidate_count: 2, filter_status: 'available' });
    expect(body.population.requested_product_availability).toHaveLength(1);
  });
  test.serial('distinguishes a cataloged unavailable firm from Apex rows filtered to zero', async () => {
    (rows[0] as any).payload.population.product_availability = [
      { product: { firm: 'apex', account_size: 50000 }, status: 'available', candidate_count: 2 },
      { product: { firm: 'goat', account_size: 50000 }, status: 'unavailable', candidate_count: 0, reasons: ['unsupported_instrument'] },
    ];
    const response = await router.request('/api/discovery/shortlist?firm=goat', { headers: auth });
    const body = await response.json();
    expect(response.status).toBe(200);
    expect(body.items).toEqual([]);
    expect(body.population).toMatchObject({ filtered_candidate_count: 0, filter_status: 'unavailable' });
    expect(body.population.requested_product_availability[0]).toMatchObject({ status: 'unavailable', candidate_count: 0 });
  });
  test.serial('distinguishes no matching strategy from unavailable product', async () => {
    (rows[0] as any).payload.population.product_availability = [
      { product: { firm: 'apex', account_size: 50000 }, status: 'available', candidate_count: 2 },
    ];
    const response = await router.request('/api/discovery/shortlist?firm=apex&instrument=ES', { headers: auth });
    const body = await response.json();
    expect(body.population).toMatchObject({ filtered_candidate_count: 0, filter_status: 'no_matching_candidates' });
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
    expect(body.economic_overlay).toMatchObject({ status: 'supplied', compatibility: 'compatible', costs: { activation_fee: 0, evaluation_fee: null }, affects_ranking: false });
  });
  test.serial('pages normalized full-universe publications without loading a giant payload', async () => {
    const publication = { ...payload(), contract_version: 'discovery-evidence/v2',
      policy: { ...policy, objective: 'eval_pass_probability', validation_status: 'not_required' },
      population: { candidate_count: 43785, winner_inventory_count: 46934,
        published_winner_count: 5000, winner_excluded_count: 41934,
        accounted_winner_count: 46934, scenario_excluded_count: 1215,
        product_catalog_count: 9, product_candidate_counts: { apex: 43785 }, unprocessed_count: 0, failed_count: 0 },
      storage: { kind: 'normalized_rows/v1', manifest_hash: 'c'.repeat(64) } } as any;
    delete publication.items;
    const normalized = { ...item('normalized-1'), winner_id: 'normalized-1', objective: { name: 'eval_pass_probability', value: 0.8, positive: true } };
    const selectedAttemptId = '33333333-3333-4333-8333-333333333333';
    rowQueue = [
      [{ publication_id: publication.publication_id, payload: publication, committed_attempt_id: selectedAttemptId,
        committed_item_count: 43785, committed_manifest_hash: 'c'.repeat(64) }],
      [{ attempt_id: '22222222-2222-4222-8222-222222222222', status: 'failed' }],
      [{ failure_id: '55555555-5555-4555-8555-555555555555', stage: 'publish', failure_code: 'temporary_db', retryable: true }],
      [{ attempt_id: selectedAttemptId, status: 'committed' }],
      [{ total: '43785' }], [{ total: '12' }],
      [{ item: normalized, rank: 123456 }], [],
      [{ item: normalized, rank: 1 }],
    ];
    const response = await router.request('/api/discovery/shortlist?offset=123455&limit=1&firm=apex', { headers: auth });
    const body = await response.json();
    expect(response.status).toBe(200);
    expect(body.contract_version).toBe('discovery-evidence/v2');
    expect(body.items[0]).toMatchObject({ candidate_id: 'normalized-1', rank: 123456 });
    expect(body.pagination.total).toBe(43785);
    expect(body.pagination.result_set_hash).toMatch(/^sha256:[a-f0-9]{64}$/);
    expect(body.research_pagination.total).toBe(12);
    expect(body.latest_refresh_status.attempt.status).toBe('failed');
    expect(body.latest_refresh_status.failure.failure_code).toBe('temporary_db');
    expect(body.selected_publication_status.status).toBe('committed');
  });
  test.serial('reports an explicitly archived pinned v2 publication without returning an empty list', async () => {
    const publication = { ...payload(), contract_version: 'discovery-evidence/v2',
      policy: { ...policy, objective: 'eval_pass_probability', validation_status: 'not_required' },
      population: { candidate_count: 9, winner_inventory_count: 1,
        published_winner_count: 1, winner_excluded_count: 0,
        accounted_winner_count: 1, scenario_excluded_count: 0,
        product_catalog_count: 9, product_candidate_counts: { apex: 9 }, unprocessed_count: 0, failed_count: 0 },
      storage: { kind: 'normalized_rows/v1', manifest_hash: 'c'.repeat(64) } } as any;
    delete publication.items;
    rows = [{ publication_id: publication.publication_id, payload: publication,
      committed_attempt_id: '44444444-4444-4444-8444-444444444444', committed_item_count: 9,
      committed_manifest_hash: 'c'.repeat(64),
      archived_at: '2026-09-20T00:00:00Z', artifact_sha256: 'd'.repeat(64),
      archived_item_count: 9 }];
    const response = await router.request(`/api/discovery/shortlist?publication_id=${publication.publication_id}`, { headers: auth });
    expect(response.status).toBe(410);
    expect(await response.json()).toMatchObject({ error: 'discovery_publication_archived',
      candidate_count: 9, artifact_sha256: 'd'.repeat(64) });
  });
});
