import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import { resolve } from 'node:path';
import type { Hono } from 'hono';
import {
  computeStrategyScopeFingerprint,
  type OpportunityEvidenceRow,
} from '../../lib/opportunity-contract';

process.env.RALPH_API_INTERNAL_SECRET = 'opportunity-test-secret-32-characters';
process.env.RALPH_FINDSTRATEGY_READ_SECRET = 'findstrategy-read-test-secret-32-characters';
const auth = { authorization: `Bearer ${process.env.RALPH_API_INTERNAL_SECRET}` };
const findStrategyReadAuth = { authorization: `Bearer ${process.env.RALPH_FINDSTRATEGY_READ_SECRET}` };
const fixture = await Bun.file(
  new URL('../../../../fixtures/opportunity-contract-v1.json', import.meta.url),
).json();

let rows: OpportunityEvidenceRow[] = [];
let catalogRows: Array<Record<string, unknown>> = [];
let queryText = '';
let queryValues: unknown[] = [];
let beginMode = '';
const tx = ((strings: TemplateStringsArray, ...values: unknown[]) => {
  queryText = strings.join('?');
  queryValues = values;
  return Promise.resolve(queryText.includes('catalog_evidence') ? catalogRows : rows);
});
const sql = {
  begin: async (mode: string, callback: (transaction: typeof tx) => Promise<unknown>) => {
    beginMode = mode;
    return callback(tx);
  },
};

mock.module('../db', () => ({ sql }));
const dbPath = resolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(dbPath, () => ({ sql }));
mock.module(dbPath.replace(/\.ts$/, ''), () => ({ sql }));

let router: Hono;
beforeAll(async () => {
  router = (await import('../opportunities')).default;
});

beforeEach(() => {
  rows = structuredClone(fixture.rows);
  catalogRows = [];
  queryText = '';
  queryValues = [];
  beginMode = '';
});

function url(overrides: Record<string, string | number | null> = {}) {
  const params = new URLSearchParams();
  const request = { ...fixture.request, ...overrides };
  for (const [key, value] of Object.entries(request)) {
    if (key === 'offset' || value === null) continue;
    params.set(key, String(value));
  }
  return `/api/opportunities?${params}`;
}

function catalogUrl() {
  return '/api/opportunities/catalog';
}

function resolveUrl(overrides: Record<string, string> = {}) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(new Date()).map((part) => [part.type, part.value]));
  const purchaseDate = new Date(Date.UTC(Number(parts.year), Number(parts.month) - 1, Number(parts.day)) - 86_400_000).toISOString().slice(0, 10);
  const params = new URLSearchParams({ firm: 'apex', account_size: '50000', purchased: 'true', untouched: 'true', fee_plan: 'standard', activation_fee: '80', purchase_date: purchaseDate, ...overrides });
  return `/api/opportunities/resolve?${params}`;
}

function yesterdayNewYork(): string {
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(new Date()).map((part) => [part.type, part.value]));
  return new Date(Date.UTC(Number(parts.year), Number(parts.month) - 1, Number(parts.day)) - 86_400_000).toISOString().slice(0, 10);
}

function catalogRow(overrides: Record<string, unknown> = {}) {
  const sourceRows = fixture.rows.map((row: OpportunityEvidenceRow) => ({
    evaluation_key: row.evaluation_key,
    winner_id: row.winner_id,
  }));
  return {
    firm: fixture.request.firm,
    product: fixture.request.product,
    plan: fixture.request.plan,
    account_size: fixture.request.account_size,
    stage: fixture.request.stage,
    horizon_days: fixture.request.horizon_days,
    currency: fixture.request.currency,
    source_snapshot_id: fixture.request.snapshot_id,
    source_snapshot_hash: fixture.request.snapshot_hash,
    source_revisions: ['revision-golden'],
    model_version: fixture.request.model_version,
    cost_model_version: fixture.request.cost_model_version,
    fill_model_version: fixture.request.fill_model_version,
    rule_version: fixture.request.rule_version,
    catalog_as_of: fixture.request.as_of,
    latest_available_at: fixture.rows[0].available_at,
    latest_data_as_of: fixture.rows[0].data_as_of,
    latest_evaluated_at: fixture.rows[0].evaluated_at,
    candidate_count: sourceRows.length,
    scope_rows: sourceRows,
    purchase_date: (() => {
      const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(new Date()).map((part) => [part.type, part.value]));
      return new Date(Date.UTC(Number(parts.year), Number(parts.month) - 1, Number(parts.day)) - 86_400_000).toISOString().slice(0, 10);
    })(),
    evaluation_days_remaining: 29,
    ...overrides,
  };
}

describe('GET /api/opportunities canonical decision contract', () => {
  test('accepts the scoped FindStrategy credential and preserves the internal bearer', async () => {
    expect((await router.request(url(), { headers: findStrategyReadAuth })).status).toBe(200);
    expect((await router.request(url(), { headers: auth })).status).toBe(200);
  });

  test('returns the shared golden order from an explicitly read-only snapshot', async () => {
    const response = await router.request(url(), { headers: auth });
    expect(response.status).toBe(200);
    const body = await response.json();
    expect(body.items.map((item: { winner_id: string }) => item.winner_id)).toEqual(
      fixture.expected.ordered_winner_ids,
    );
    expect(body.items.map((item: { rank: number | null }) => item.rank)).toEqual(fixture.expected.ranks);
    expect(body.recommendation.winner_id).toBe(fixture.expected.recommendation_winner_id);
    expect(beginMode).toBe('read only isolation level repeatable read');
  });

  test('rejects missing or wrong scoped credentials on the canonical endpoint', async () => {
    expect((await router.request(url())).status).toBe(401);
    expect((await router.request(url(), { headers: { authorization: 'Bearer wrong-test-token' } })).status).toBe(401);
  });

  test('does not permit the scoped credential on subpaths or mutations', async () => {
    expect((await router.request(resolveUrl(), { headers: findStrategyReadAuth })).status).toBe(401);
    expect((await router.request(catalogUrl(), { headers: findStrategyReadAuth })).status).toBe(401);
    expect((await router.request('/api/opportunities', { method: 'POST', headers: findStrategyReadAuth })).status).toBe(401);
    expect((await router.request('/api/opportunities', { method: 'POST', headers: auth })).status).toBe(404);
    expect(queryText).toBe('');
  });

  test('uses exact immutable identities, availability time, and mode-scoped run join', async () => {
    await router.request(url(), { headers: auth });
    for (const fragment of [
      'wee.source_snapshot_id =', 'wee.source_snapshot_hash =',
      'wee.model_version =', 'wee.cost_model_version =',
      'wee.fill_model_version =', 'wee.rule_version =',
      'wee.stage =', 'wee.available_at <=', 'wee.data_as_of <=',
      'eme.data_as_of <=', 'r.optimization_mode = w.winner_mode',
      'w2.winner_mode = w.winner_mode',
      "wsh.data_end AT TIME ZONE 'UTC' <=", "wsh2.data_end AT TIME ZONE 'UTC' <=",
      "t.key_schema_version = 'archetype-key/v1'",
      "t.fingerprint_schema_version = 'execution-fingerprint/v1'",
      't.strategy_type_id = w.strategy_type_id',
      't.instrument_id = w.instrument_id',
      'COUNT(*) OVER (PARTITION BY wee.winner_id)',
      'ROW_NUMBER() OVER', 'WHERE e.evidence_ordinal = 1',
      'similar_evidence.outcome_groups AS similar_outcome_groups',
      ') similar_evidence ON TRUE',
    ]) expect(queryText).toContain(fragment);
    expect(queryText).not.toMatch(/\bsimilar\./i);
    expect(queryValues).toEqual(expect.arrayContaining([
      fixture.request.snapshot_id,
      fixture.request.snapshot_hash,
      fixture.request.stage,
      fixture.request.model_version,
      fixture.request.cost_model_version,
      fixture.request.fill_model_version,
      fixture.request.rule_version,
    ]));
    expect(queryText).not.toMatch(/\b(?:INSERT|UPDATE|DELETE|TRUNCATE)\b/i);
    expect(queryText).not.toContain('winner_firm_scores');
    expect(queryText).not.toContain('live_strategies');
    expect(queryText).not.toContain('prop_farm_accounts');
  });

  test('accepts a PostgreSQL repeatable-read snapshot identity', async () => {
    const snapshotId = '24985582:24985585:24985582,24985583';
    rows.forEach((row) => { row.source_snapshot_id = snapshotId; });

    const response = await router.request(url({ snapshot_id: snapshotId }), { headers: auth });

    expect(response.status).toBe(200);
    expect(queryValues).toContain(snapshotId);
  });

  test('fails closed when a requested stage has no compatible evidence', async () => {
    rows = [];
    const response = await router.request(url({ stage: 'new_eval_attempt', product: 'evaluation', plan: '50k-trailing-intraday' }), { headers: auth });
    expect(response.status).toBe(409);
    const body = await response.json();
    expect(body.availability).toMatchObject({
      healthy: false,
      status: 'no_compatible_evidence',
      source_available: false,
    });
    expect(body.items).toEqual([]);
  });

  test('never presents research-only evidence as actionable', async () => {
    rows = [structuredClone(fixture.rows[2])];
    const response = await router.request(url(), { headers: auth });
    expect(response.status).toBe(409);
    const body = await response.json();
    expect(body.recommendation).toBeNull();
    expect(body.items[0]).toMatchObject({ readiness: 'research_only', recommendation_eligible: false });
  });

  test('rejects invalid, future, unsupported, and contradictory identities before SQL', async () => {
    const cases: Array<Record<string, string | number | null>> = [
      { ranking_policy_version: 'latest' },
      { as_of: '2999-01-01T00:00:00Z' },
      { currency: 'usd' },
      { firm: 'tradeify' },
      { account_size: 0 },
      { stage: 'pa' },
      { stage: 'continuation' },
    ];
    for (const invalid of cases) {
      queryText = '';
      const response = await router.request(url(invalid), { headers: auth });
      expect(response.status).toBe(400);
      expect(queryText).toBe('');
    }
  });

  test('stale core data is diagnostic and does not veto a positive recommendation', async () => {
    rows[0].data_end_at = '2026-01-01T00:00:00Z';
    rows = [rows[0]];
    const response = await router.request(url({
      strategy_scope_fingerprint: computeStrategyScopeFingerprint(rows),
    }), { headers: auth });
    expect(response.status).toBe(200);
    const body = await response.json();
    expect(body.items[0].reasons).toContain('stale_market_data');
    expect(body.items[0].integrity.hard_valid).toBe(true);
  });

  test('future core data and a false strategy-scope claim are hard failures', async () => {
    rows[0].data_end_at = '2026-09-15T00:00:00Z';
    let response = await router.request(url(), { headers: auth });
    expect(response.status).toBe(200);
    let body = await response.json();
    expect(body.items[0].reasons).toContain('future_data_cutoff');
    expect(body.items[0].integrity.hard_valid).toBe(false);

    rows = structuredClone(fixture.rows);
    response = await router.request(url({ strategy_scope_fingerprint: '0'.repeat(64) }), { headers: auth });
    expect(response.status).toBe(409);
    body = await response.json();
    expect(body.availability.status).toBe('strategy_scope_fingerprint_mismatch');
    expect(body.recommendation).toBeNull();
  });

  test('round-trips a hash-bound cursor through the HTTP route', async () => {
    const first = await router.request(url({ limit: 1 }), { headers: auth });
    expect(first.status).toBe(200);
    const firstBody = await first.json();
    expect(firstBody.items.map((item: { winner_id: string }) => item.winner_id)).toEqual([
      fixture.expected.ordered_winner_ids[0],
    ]);
    expect(firstBody.pagination.next_cursor).toBeString();

    const second = await router.request(url({ limit: 1, cursor: firstBody.pagination.next_cursor }), {
      headers: auth,
    });
    expect(second.status).toBe(200);
    const secondBody = await second.json();
    expect(secondBody.items.map((item: { winner_id: string }) => item.winner_id)).toEqual([
      fixture.expected.ordered_winner_ids[1],
    ]);
  });
});

describe('GET /api/opportunities/catalog request identity discovery', () => {
  function evalCatalog(overrides: Record<string, unknown> = {}) {
    return catalogRow({
      product: 'evaluation', plan: '50k-trailing-intraday', stage: 'new_eval_attempt',
      economic_context: 'purchased_untouched', platform: 'tradovate',
      fee_plan: 'standard', activation_fee: '80', evaluation_fee: '20',
      inventory_complete: true, source_completeness: 1,
      declared_candidate_count: fixture.rows.length + 2,
      evaluated_candidate_count: fixture.rows.length, ...overrides,
    });
  }

  test('rejects contradictory stage and partially supplied account state', async () => {
    expect((await router.request(url({ stage: 'new_eval_attempt' }), { headers: auth })).status).toBe(400);
    for (const flag of ['purchased', 'untouched']) {
      const params = new URLSearchParams({ firm: 'apex', account_size: '50000', economic_context: 'purchased_untouched', [flag]: 'false' });
      const response = await router.request(`/api/opportunities/resolve?${params}`, { headers: auth });
      expect(response.status).toBe(400);
    }
    expect(queryText).toBe('');
  });

  test('binds the fee plan and refuses malformed or contradictory amounts', async () => {
    catalogRows = [evalCatalog()];
    const common = { drawdown_type: 'intraday', platform: 'tradovate' };
    for (const invalid of [{ activation_fee: 'oops' }, { activation_fee: 'Infinity' }, { evaluation_fee: 'oops' }, { evaluation_fee: 'Infinity' }, { fee_plan: 'no_activation_fee', activation_fee: '80' }] as Array<Record<string, string>>) {
      expect((await router.request(resolveUrl({ ...common, ...invalid }), { headers: auth })).status).toBe(400);
    }
    for (const wrong of [{ activation_fee: '99' }, { evaluation_fee: '40' }, { fee_plan: 'no_activation_fee', activation_fee: '0' }] as Array<Record<string, string>>) {
      expect((await router.request(resolveUrl({ ...common, ...wrong }), { headers: auth })).status).toBe(409);
    }
  });

  test('selects the newest coherent publication and preserves its closed inventory count', async () => {
    const older = evalCatalog({ latest_available_at: '2026-09-14T00:00:00Z', source_snapshot_id: 'older-snapshot' });
    const newer = evalCatalog({ latest_available_at: '2026-09-15T00:00:00Z' });
    catalogRows = [older, newer];
    const response = await router.request(resolveUrl({ drawdown_type: 'intraday', platform: 'tradovate', evaluation_fee: '20' }), { headers: auth });
    expect(response.status).toBe(200);
    const body = await response.json();
    expect(body.request.snapshot_id).toBe(newer.source_snapshot_id);
    expect(body.context).toMatchObject({ drawdown_type: 'intraday', platform: 'tradovate' });
    expect(body.context.fee_context).toMatchObject({ fee_plan: 'standard', evaluation_fee: 20, activation_fee: 80, purchase_date: yesterdayNewYork(), evaluation_days_remaining: 29 });
    expect(body.publication).toMatchObject({ complete_inventory: true, excluded_candidate_count: 2 });
    // Replay parsing accepts the resolved user request without another template.
    rows = [];
    expect((await router.request(body.canonical_url, { headers: auth })).status).toBe(409);
  });

  test('refuses scope drift after closure and does not infer a horizon', async () => {
    const userRequest = resolveUrl({ drawdown_type: 'intraday', platform: 'tradovate' });
    catalogRows = [evalCatalog({ evaluated_candidate_count: fixture.rows.length + 1 })];
    expect(await (await router.request(userRequest, { headers: auth })).json()).toMatchObject({ error: 'publication_incomplete' });
    catalogRows = [evalCatalog(), evalCatalog({ horizon_days: 180 })];
    expect(await (await router.request(userRequest, { headers: auth })).json()).toMatchObject({ error: 'ambiguous_publication' });
  });

  test('resolves a published evaluation without requiring internal identity fields', async () => {
    catalogRows = [catalogRow({ product: 'evaluation', plan: '50k-trailing-eod', stage: 'new_eval_attempt', economic_context: 'purchased_untouched', fee_plan: 'standard', activation_fee: '80', evaluation_fee: '80', inventory_complete: true, source_completeness: 1, declared_candidate_count: fixture.rows.length + 1, evaluated_candidate_count: fixture.rows.length })];
    const response = await router.request(resolveUrl({ drawdown_type: 'eod' }), { headers: auth });
    expect(response.status).toBe(200);
    const body = await response.json();
    expect(body.resolved).toBe(true);
    expect(body.request).toMatchObject({ product: 'evaluation', plan: '50k-trailing-eod', stage: 'new_eval_attempt' });
    expect(body.canonical_url).toContain('strategy_scope_fingerprint=');
    expect(body.context.evaluation_fee_treatment).toBe('sunk_cost_disclosed');
    expect(body.context.fee_context).toMatchObject({ purchase_date: expect.any(String), evaluation_days_remaining: 29 });
  });

  test('requires a valid, current purchased evaluation date and binds its remaining window', async () => {
    catalogRows = [evalCatalog()];
    let response = await router.request(resolveUrl({ purchase_date: '' }), { headers: auth });
    expect(response.status).toBe(409);
    expect(await response.json()).toMatchObject({ error: 'purchase_date_required' });
    response = await router.request(resolveUrl({ purchase_date: '2026-02-30' }), { headers: auth });
    expect(response.status).toBe(400);
    response = await router.request(resolveUrl({ purchase_date: '2999-01-01' }), { headers: auth });
    expect(response.status).toBe(400);
    response = await router.request(resolveUrl({ purchase_date: '2020-01-01' }), { headers: auth });
    expect(response.status).toBe(409);
    expect(await response.json()).toMatchObject({ error: 'evaluation_expired', evaluation_days_remaining: 0 });
    response = await router.request(resolveUrl({ drawdown_type: 'intraday', platform: 'tradovate', purchase_date: yesterdayNewYork() }), { headers: auth });
    expect(response.status).toBe(200);
    const body = await response.json();
    expect(body.context.fee_context).toMatchObject({ purchase_date: yesterdayNewYork(), evaluation_days_remaining: 29 });
  });

  test('does not accept a publication with a mismatched purchase age', async () => {
    catalogRows = [evalCatalog({ purchase_date: '2026-09-13', evaluation_days_remaining: 28 })];
    const response = await router.request(resolveUrl({ drawdown_type: 'intraday', platform: 'tradovate', purchase_date: yesterdayNewYork() }), { headers: auth });
    expect(response.status).toBe(409);
    expect(await response.json()).toMatchObject({ error: 'no_evaluation_publication' });
  });

  test('resolved intraday pin replays successfully with the same canonical winner and order', async () => {
    rows = rows.map((row, index) => ({ ...row, product: 'evaluation',
      plan: '50k-trailing-intraday', stage: 'new_eval_attempt',
      lifecycle_result: { ...(row.lifecycle_result as Record<string, unknown>), pass_rate: 0.9 - index * 0.1 },
    }));
    catalogRows = [evalCatalog({
      scope_rows: [...rows].reverse().map(({ evaluation_key, winner_id }) => ({ evaluation_key, winner_id })),
    })];
    const resolved = await router.request(resolveUrl({ drawdown_type: 'intraday', platform: 'tradovate' }), { headers: auth });
    expect(resolved.status).toBe(200);
    const pin = await resolved.json();
    const replay = await router.request(pin.canonical_url, { headers: auth });
    expect(replay.status).toBe(200);
    const canonical = await replay.json();
    expect(canonical.request.strategy_scope_fingerprint).toBe(pin.request.strategy_scope_fingerprint);
    expect(canonical.items.map((item: { winner_id: string }) => item.winner_id)).toEqual(fixture.expected.ordered_winner_ids);
    expect(canonical.recommendation.winner_id).toBe(fixture.expected.recommendation_winner_id);
  });

  test('clarifies intraday versus EOD before resolving trailing drawdown', async () => {
    catalogRows = [];
    const response = await router.request(resolveUrl(), { headers: auth });
    expect(response.status).toBe(409);
    expect(await response.json()).toMatchObject({ error: 'ambiguous_product_variant', supported_variants: ['eod', 'intraday'] });
  });

  test('requires platform metadata for intraday and binds it to publication identity', async () => {
    let response = await router.request(resolveUrl({ drawdown_type: 'intraday' }), { headers: auth });
    expect(response.status).toBe(409);
    expect(await response.json()).toMatchObject({ error: 'ambiguous_product_variant' });
    catalogRows = [catalogRow({ product: 'evaluation', plan: '50k-trailing-intraday', stage: 'new_eval_attempt', economic_context: 'purchased_untouched', platform: 'tradovate', inventory_complete: true, source_completeness: 1 })];
    response = await router.request(resolveUrl({ drawdown_type: 'intraday', platform: 'rithmic' }), { headers: auth });
    expect(response.status).toBe(409);
    expect(await response.json()).toMatchObject({ error: 'no_evaluation_publication' });
  });

  test('reports missing evaluation publication without falling back to PA', async () => {
    catalogRows = [catalogRow()];
    const response = await router.request(resolveUrl({ drawdown_type: 'eod' }), { headers: auth });
    expect(response.status).toBe(409);
    expect(await response.json()).toMatchObject({ error: 'no_evaluation_publication' });
  });

  test('requires bearer auth and performs no query when unauthenticated', async () => {
    const response = await router.request(catalogUrl());
    expect(response.status).toBe(401);
    expect(queryText).toBe('');
  });

  test('returns exact grouped identities and the canonical scope fingerprint latest-first', async () => {
    const first = catalogRow();
    const second = catalogRow({
      source_snapshot_id: 'firm-score-corrected-economics-v1:older',
      source_snapshot_hash: 'b'.repeat(64),
      catalog_as_of: '2026-09-13T20:00:00.000Z',
      latest_available_at: '2026-09-13T01:01:00Z',
      latest_data_as_of: '2026-09-12T00:00:00Z',
      latest_evaluated_at: '2026-09-13T01:00:00Z',
    });
    catalogRows = [second, first];

    const response = await router.request(catalogUrl(), { headers: auth });
    expect(response.status).toBe(200);
    const body = await response.json();
    expect(body).toMatchObject({
      contract_version: 'opportunity-contract/v1',
      ranking_policy_version: 'net-received-cash/v1',
      strategy_scope_version: 'published-strategy-session-sizing/v1',
      availability: { healthy: true, status: 'available', identity_count: 2 },
    });
    expect(body.options.map((option: { snapshot_id: string }) => option.snapshot_id)).toEqual([
      fixture.request.snapshot_id,
      'firm-score-corrected-economics-v1:older',
    ]);
    expect(body.options[0]).toMatchObject({
      firm: fixture.request.firm,
      product: fixture.request.product,
      plan: fixture.request.plan,
      account_size: fixture.request.account_size,
      stage: fixture.request.stage,
      horizon_days: fixture.request.horizon_days,
      currency: fixture.request.currency,
      snapshot_hash: fixture.request.snapshot_hash,
      model_version: fixture.request.model_version,
      candidate_count: fixture.rows.length,
    });
    expect(body.options[0].strategy_scope_fingerprint).toBe(
      computeStrategyScopeFingerprint(fixture.rows),
    );
    expect(beginMode).toBe('read only isolation level repeatable read');
  });

  test('uses a mode-scoped run join and only read SQL', async () => {
    catalogRows = [catalogRow()];
    const response = await router.request(catalogUrl(), { headers: auth });
    expect(response.status).toBe(200);
    expect(queryText).toContain('FROM winner_economic_evaluations wee');
    expect(queryText).toContain('JOIN opportunity_readable_epochs eme ON eme.id = wee.epoch_id');
    expect(queryText).toContain('JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode');
    expect(queryText).toContain("DATE_TRUNC('milliseconds', CURRENT_TIMESTAMP)");
    expect(queryText).toContain('wee.available_at <= cutoff.as_of');
    expect(queryText).toContain('GROUP BY firm, product, plan');
    expect(queryText).toContain('ORDER BY latest_available_at DESC');
    expect(queryText).not.toMatch(/\b(?:INSERT|UPDATE|DELETE|TRUNCATE)\b/i);
    expect(queryText).not.toContain('winner_firm_scores');
    expect(queryText).not.toContain('live_strategies');
    expect(queryText).not.toContain('prop_farm_accounts');
  });

  test('returns an explicit unavailable state rather than a healthy empty pool', async () => {
    catalogRows = [];
    const response = await router.request(catalogUrl(), { headers: auth });
    expect(response.status).toBe(409);
    expect(await response.json()).toMatchObject({
      availability: { healthy: false, status: 'no_available_identities', identity_count: 0 },
      options: [],
    });
  });

  test('fails closed instead of advertising malformed or incomplete identities', async () => {
    catalogRows = [catalogRow({ candidate_count: fixture.rows.length + 1 })];
    let response = await router.request(catalogUrl(), { headers: auth });
    expect(response.status).toBe(503);
    expect(await response.json()).toMatchObject({ error: 'opportunity_catalog_unavailable' });

    catalogRows = [catalogRow({ source_snapshot_hash: 'not-a-sha256' })];
    response = await router.request(catalogUrl(), { headers: auth });
    expect(response.status).toBe(503);
  });
});
