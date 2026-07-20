import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import { resolve } from 'node:path';
import { createHash } from 'node:crypto';

process.env.RALPH_API_INTERNAL_SECRET = 'catalog-test-secret-32-characters!!';
let responses: any[][] = [];
const sql = ((_: TemplateStringsArray) => Promise.resolve(responses.shift() ?? [])) as any;
mock.module('../db', () => ({ sql }));
const db = resolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(db, () => ({ sql }));
mock.module(db.replace(/\.ts$/, ''), () => ({ sql }));
let router: any;
const auth = { authorization: `Bearer ${process.env.RALPH_API_INTERNAL_SECRET}` };

function snapshot(current = 0, overrides: Record<string, unknown> = {}) {
  return [{
    id: 1,
    snapshot_hash: 'sha256:snapshot',
    catalog_schema_version: 'archetype-catalog/v3',
    key_schema_version: 'archetype-key/v1',
    fingerprint_schema_version: 'execution-fingerprint/v1',
    baseline_version: 'issue-1095-planning-count/2026-07-15',
    baseline_denominator: 136,
    current_denominator: current,
    denominator_delta: current - 136,
    reconciliation: [{ kind: 'planning_baseline', delta: -136 }],
    source_versions: { strategy_roster: 'campaign-strategies/v1' },
    drift: [],
    ...overrides,
  }];
}

function target(key: string, lifecycle: string, lane: number, extra: Record<string, unknown> = {}) {
  const target_identity = {
    strategy_type_id: `strategy-${key}`, instrument_id: 'MNQ.v.0', contract_scale: 'micro', bracket_band: 'tight',
  };
  const target_id = `sha256:${createHash('sha256').update(JSON.stringify({
    bracket_band: target_identity.bracket_band, contract_scale: target_identity.contract_scale,
    instrument_id: target_identity.instrument_id, strategy_type_id: target_identity.strategy_type_id,
  })).digest('hex')}`;
  const candidate_winner_ids = lane > 0 ? ['11111111-1111-4111-8111-111111111111'] : [];
  const edge_candidate_winner_ids = lane > 1 ? ['11111111-1111-4111-8111-111111111111'] : [];
  return {
    key,
    key_schema_version: 'archetype-key/v1',
    execution_fingerprint: `sha256:${key}`,
    fingerprint_schema_version: 'execution-fingerprint/v1',
    strategy_types: ['orb'],
    instrument_ids: ['MNQ.v.0'],
    lifecycle_status: lifecycle,
    lane,
    primary_blocker: null,
    blockers: [],
    candidate_supply: candidate_winner_ids.length,
    edge_validated_supply: edge_candidate_winner_ids.length,
    target_id, target_identity, strategy_type_id: target_identity.strategy_type_id,
    instrument_id: target_identity.instrument_id, contract_scale: target_identity.contract_scale,
    bracket_band: target_identity.bracket_band, candidate_winner_ids, edge_candidate_winner_ids,
    identity_unavailable: false,
    current_status: null,
    latest_event_type: null,
    latest_event_lifecycle: null,
    ...extra,
  };
}

beforeAll(async () => {
  router = (await import('../forward-test')).default;
});

beforeEach(() => {
  responses = [];
});

describe('authenticated archetype catalog read model', () => {
  test('requires bearer auth for confidential campaign data', async () => {
    const res = await router.request('/api/forward-test/archetype-catalog');
    expect(res.status).toBe(401);
  });

  test('returns denominator, all lanes, blockers and exact current certificates', async () => {
    responses = [
      snapshot(5),
      [
        target('A', 'theoretical', 0, { blockers: ['no_supply'], primary_blocker: 'no_supply' }),
        target('B', 'candidate_backed', 1, { blockers: ['no_edge_validated'], primary_blocker: 'no_edge_validated' }),
        target('C', 'eligible', 2),
        target('D', 'certifying', 3, { latest_event_lifecycle: 'certifying' }),
        target('E', 'certified', 4, { current_status: 'archetype_verified', latest_event_lifecycle: 'certified' }),
      ],
      [{ key: 'E', key_schema_version: 'archetype-key/v1', execution_fingerprint: 'sha256:old',
        fingerprint_schema_version: 'execution-fingerprint/v1', event_type: 'superseded', resulting_lifecycle: 'superseded' }],
    ];
    const res = await router.request('/api/forward-test/archetype-catalog', { headers: auth });
    expect(res.status).toBe(200);
    const body = await res.json();
    expect(body.denominator).toEqual({ baseline: 136, current: 5, delta: -131 });
    expect(body.counts.lanes).toEqual({ '0': 1, '1': 1, '2': 1, '3': 1, '4': 1 });
    expect(body.certified_exact_keys).toEqual(['E']);
    expect(body.blockers).toEqual({
      unknown_schema: 0, instrument_unavailable: 0, roll: 0, no_supply: 1,
      no_edge_validated: 1, firm_unavailable: 0, enrollment_guard: 0, capacity: 0, other: 0,
    });
    expect(body.history[0].event_type).toBe('superseded');
    expect(body.entries[2].targets[0]).toMatchObject({
      target_identity: { strategy_type_id: 'strategy-C', instrument_id: 'MNQ.v.0' },
      candidate_winner_ids: ['11111111-1111-4111-8111-111111111111'],
    });
  });

  test('returns a deterministic valid empty snapshot', async () => {
    responses = [snapshot(0), [], []];
    const res = await router.request('/api/forward-test/archetype-catalog', { headers: auth });
    expect(res.status).toBe(200);
    const body = await res.json();
    expect(body.entries).toEqual([]);
    expect(body.counts.lanes).toEqual({ '0': 0, '1': 0, '2': 0, '3': 0, '4': 0 });
  });

  test('hard blockers dominate older certified evidence', async () => {
    responses = [snapshot(1), [target('A', 'blocked', 0, {
      blockers: ['roll'], primary_blocker: 'roll', current_status: 'archetype_verified',
      latest_event_lifecycle: 'certified',
    })], []];
    const body = await (await router.request('/api/forward-test/archetype-catalog', { headers: auth })).json();
    expect(body.entries[0].lifecycle_status).toBe('blocked');
    expect(body.entries[0].lane).toBe(0);
    expect(body.certified_exact_keys).toEqual([]);
  });

  test('preserves eligible firm-unavailable targets and matching lane/state histograms', async () => {
    responses = [snapshot(1), [target('A', 'eligible', 2, {
      blockers: ['firm_unavailable'], primary_blocker: 'firm_unavailable',
    })], []];
    const body = await (await router.request('/api/forward-test/archetype-catalog', { headers: auth })).json();
    expect(body.entries[0]).toMatchObject({ lifecycle_status: 'eligible', lane: 2 });
    expect(body.entries[0].targets[0]).toMatchObject({ lifecycle_status: 'eligible', lane: 2 });
    expect(body.counts).toMatchObject({ lanes: { '2': 1, '0': 0 }, states: { eligible: 1 } });
  });

  test('snapshot certification without exact current proof becomes certifying', async () => {
    responses = [snapshot(1), [target('A', 'certified', 4)], []];
    const body = await (await router.request('/api/forward-test/archetype-catalog', { headers: auth })).json();
    expect(body.entries[0].lifecycle_status).toBe('certifying');
    expect(body.entries[0].lane).toBe(3);
  });

  test('unknown history schema fails loud', async () => {
    responses = [snapshot(1), [target('A', 'eligible', 2)], [{
      key: 'A', key_schema_version: 'unknown/v9', execution_fingerprint: 'sha256:old',
      fingerprint_schema_version: 'execution-fingerprint/v1', event_type: 'superseded',
    }]];
    expect((await router.request('/api/forward-test/archetype-catalog', { headers: auth })).status).toBe(500);
  });

  test('unknown schemas fail loud rather than returning an empty catalog', async () => {
    responses = [snapshot(0, { catalog_schema_version: 'unknown/v9' })];
    expect((await router.request('/api/forward-test/archetype-catalog', { headers: auth })).status).toBe(500);
  });

  test('contradictory same-key projections fail loud', async () => {
    responses = [snapshot(1), [target('A', 'eligible', 2), target('A', 'certifying', 3)], []];
    expect((await router.request('/api/forward-test/archetype-catalog', { headers: auth })).status).toBe(500);
  });

  test('invalid exact target hash or empty positive candidate map fails loud', async () => {
    responses = [snapshot(1), [target('A', 'eligible', 2, { target_id: 'sha256:not-the-canonical-hash' })], []];
    expect((await router.request('/api/forward-test/archetype-catalog', { headers: auth })).status).toBe(500);

    responses = [snapshot(1), [target('A', 'eligible', 2, { candidate_winner_ids: [] })], []];
    expect((await router.request('/api/forward-test/archetype-catalog', { headers: auth })).status).toBe(500);
  });
});
