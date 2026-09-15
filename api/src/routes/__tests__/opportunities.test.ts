import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import { resolve } from 'node:path';
import type { Hono } from 'hono';
import type { OpportunityEvidenceRow } from '../../lib/opportunity-contract';

process.env.RALPH_API_INTERNAL_SECRET = 'opportunity-test-secret-32-characters';
const auth = { authorization: `Bearer ${process.env.RALPH_API_INTERNAL_SECRET}` };
const fixture = await Bun.file(
  new URL('../../../../fixtures/opportunity-contract-v1.json', import.meta.url),
).json();

let rows: OpportunityEvidenceRow[] = [];
let queryText = '';
let queryValues: unknown[] = [];
let beginMode = '';
const tx = ((strings: TemplateStringsArray, ...values: unknown[]) => {
  queryText = strings.join('?');
  queryValues = values;
  return Promise.resolve(rows);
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

describe('GET /api/opportunities canonical decision contract', () => {
  test('requires bearer auth even though it is read-only', async () => {
    expect((await router.request(url())).status).toBe(401);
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
    const response = await router.request(url({ stage: 'new_eval_attempt' }), { headers: auth });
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

  test('stale core data is diagnostic and cannot return a healthy recommendation', async () => {
    rows[0].data_end_at = '2026-01-01T00:00:00Z';
    rows = [rows[0]];
    const response = await router.request(url(), { headers: auth });
    expect(response.status).toBe(409);
    const body = await response.json();
    expect(body.items[0].reasons).toContain('stale_market_data');
    expect(body.items[0].integrity.hard_valid).toBe(false);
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
