import { beforeAll, beforeEach, describe, expect, mock, test } from 'bun:test';
import { resolve } from 'node:path';
import { createHash } from 'node:crypto';

process.env.RALPH_API_INTERNAL_SECRET = 'campaign-test-secret-32-characters!';
let responses: any[][] = [];
const queries: string[] = [];
const queryValues: unknown[][] = [];
const sql = ((parts: TemplateStringsArray, ...values: unknown[]) => {
  queries.push(parts.join('?'));
  queryValues.push(values);
  return Promise.resolve(responses.shift() ?? []);
}) as any;
mock.module('../db', () => ({ sql }));
const db = resolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(db, () => ({ sql }));
mock.module(db.replace(/\.ts$/, ''), () => ({ sql }));

let router: any;
let catalogRouter: any;
const auth = { authorization: `Bearer ${process.env.RALPH_API_INTERNAL_SECRET}` };
const now = new Date();
function target(key: string, extra: Record<string, unknown> = {}) {
  return { key, target_id: `target-${key}`, target_identity: { strategy_type_id: `s-${key}`, instrument_id: 'MNQ.v.0' },
    strategy_type_id: `s-${key}`, instrument_id: 'MNQ.v.0', strategy_category: 'breakout', identity_unavailable: false,
    execution_fingerprint: `fp-${key}`, fingerprint_schema_version: 'execution-fingerprint/v1', lifecycle_status: 'certifying', lane: 3,
    blockers: [], pooled_matched: 8, pooled_regimes: 2, distinct_seats: 2, verified_seats: 1,
    current_status: 'archetype_unverified', latest_event_type: 'observed', latest_event_lifecycle: 'certifying',
    velocity_per_day: 2, current_lanes: 3, certificate_evidence_current: true, ...extra };
}
function catalogTarget(key: string, extra: Record<string, unknown> = {}) {
  const target_identity = { strategy_type_id: `s-${key}`, instrument_id: 'MNQ.v.0', contract_scale: 'micro', bracket_band: 'tight' };
  const target_id = `sha256:${createHash('sha256').update(JSON.stringify({ bracket_band: 'tight', contract_scale: 'micro', instrument_id: 'MNQ.v.0', strategy_type_id: `s-${key}` })).digest('hex')}`;
  return { key, key_schema_version: 'archetype-key/v1', execution_fingerprint: `fp-${key}`,
    fingerprint_schema_version: 'execution-fingerprint/v1', strategy_types: ['orb'], instrument_ids: ['MNQ.v.0'],
    lifecycle_status: 'certifying', lane: 3, primary_blocker: null, blockers: [], candidate_supply: 0, edge_validated_supply: 0,
    target_id, target_identity, strategy_type_id: `s-${key}`, instrument_id: 'MNQ.v.0', contract_scale: 'micro', bracket_band: 'tight',
    candidate_winner_ids: [], edge_candidate_winner_ids: [], identity_unavailable: false, current_status: null,
    latest_event_type: 'observed', latest_event_lifecycle: 'certifying', ...extra };
}
function healthyResponses(overrides: Record<string, any> = {}) {
  const targetRows = overrides.targets ?? [target('A'), target('B', { lane: 4, lifecycle_status: 'certified', current_status: 'archetype_verified', latest_event_lifecycle: 'certified', velocity_per_day: 1 })];
  return [
    [{ id: 7, snapshot_hash: 'sha256:current', baseline_denominator: 136, current_denominator: new Set(targetRows.map((row: any) => row.key)).size, denominator_delta: -134, ...overrides.snapshot }],
    targetRows, overrides.history ?? [],
    overrides.plans ?? [{ id: 11, plan_hash: 'plan-1', mode: 'observe', generated_at: now.toISOString(), input_as_of: now.toISOString(), body: { summary: 'observe' }, applied_at: null }],
    overrides.actions ?? [{ plan_id: 11, disposition: 'keep', count: 0, applied_count: 0 }],
    overrides.dailyMutations ?? [{ trading_date: '2026-07-17', mutations: 0 }],
    overrides.freshness ?? ['catalog', 'archetype_verifier', 'seat_evidence'].map((producer) => ({ plan_id: 11, producer, observed_at: now.toISOString(), is_fresh: true, blockers: [] })),
    overrides.persistedBlockers ?? [],
    overrides.audit ?? [{ duplicate_bench_winners: 0, bench_multi_occupancy: 0, duplicate_live_winners: 0, live_multi_occupancy: 0, bench_without_live: 0, live_without_bench: 0, ledger_divergence: 0 }],
    overrides.capacity ?? [{ configured_numbered_accounts: 8, active_bench_accounts: 8, occupied_active_bench_seats: 2, cold_spares: 6, safe_capacity_ceiling: null, measured_at: null }],
  ];
}

beforeAll(async () => {
  router = (await import('../evidence-velocity-campaign')).default;
  catalogRouter = (await import('../forward-test')).default;
});
beforeEach(() => { responses = []; queries.length = 0; queryValues.length = 0; });

describe('authenticated evidence-velocity campaign projection', () => {
  test('requires bearer authentication', async () => expect((await router.request('/api/forward-test/campaign')).status).toBe(401));

  test('reconciles unique keys to the dynamic snapshot denominator and exposes exact-target completion', async () => {
    responses = healthyResponses();
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.catalog).toMatchObject({ baseline: 136, current: 2, unique_keys: 2, exact_targets: 2, certified_unique_keys: 1, completion_percentage: 50 });
    expect(body.overall).toBe('blocked'); // #1097 and simultaneous-safe capacity remain explicit stop conditions.
  });

  test('reconciles campaign numerator and denominator against the catalog API contract', async () => {
    const catalogRows = [
      catalogTarget('A'),
      catalogTarget('B', { lifecycle_status: 'certified', lane: 4, current_status: 'archetype_verified', latest_event_lifecycle: 'certified' }),
    ];
    responses = [[{ id: 7, snapshot_hash: 'sha256:current', catalog_schema_version: 'archetype-catalog/v3', key_schema_version: 'archetype-key/v1',
      fingerprint_schema_version: 'execution-fingerprint/v1', baseline_version: 'baseline', baseline_denominator: 136, current_denominator: 2,
      denominator_delta: -134, reconciliation: [], source_versions: {}, drift: [] }], catalogRows, []];
    const catalog = await (await catalogRouter.request('/api/forward-test/archetype-catalog', { headers: auth })).json();

    responses = healthyResponses();
    const campaign = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(campaign.catalog.current).toBe(catalog.denominator.current);
    expect(campaign.catalog.certified_unique_keys).toBe(catalog.certified_exact_keys.length);

    // A target loss after the catalog response is a data-contract failure, not a soft warning.
    responses = healthyResponses({ snapshot: { current_denominator: 2 }, targets: [target('A')] });
    expect((await router.request('/api/forward-test/campaign', { headers: auth })).status).toBe(500);
  });

  test('paginates enriched exact targets and returns five-or-fewer ordered forecasts', async () => {
    responses = healthyResponses({ targets: ['A', 'B', 'C', 'D', 'E', 'F'].map((key, index) => target(key, { velocity_per_day: index + 1 })) });
    const body = await (await router.request('/api/forward-test/campaign?limit=2&offset=1', { headers: auth })).json();
    expect(body.targets).toMatchObject({ total: 6, limit: 2, offset: 1 });
    expect(body.targets.items[0]).toMatchObject({ identity: { strategy_type_id: 's-B' }, pooled: { matched_trades: 8 }, remaining_gaps: { matched_trades: 12 }, velocity: { per_day: 2 }, current_lanes: 3 });
    expect(body.next_five_forecasts).toHaveLength(5);
  });

  test('filters history to a validated Mountain date without a global history limit', async () => {
    responses = healthyResponses();
    expect((await router.request('/api/forward-test/campaign?history_date=2026-07-10', { headers: auth })).status).toBe(200);
    expect(queries[2]).toContain("(e.created_at AT TIME ZONE 'America/Denver')::date");
    expect(queries[2]).not.toContain('LIMIT 200');
    expect(queryValues[2]).toContain('2026-07-10');
  });

  test('rejects an invalid history date before querying the data contract', async () => {
    const response = await router.request('/api/forward-test/campaign?history_date=2026-02-30', { headers: auth });
    expect(response.status).toBe(400);
    expect(await response.json()).toEqual({ error: 'history_date must be a valid YYYY-MM-DD date' });
    expect(queries).toHaveLength(0);
  });

  test('does not certify a reopened or stale exact fingerprint', async () => {
    responses = healthyResponses({ targets: [target('old', { lifecycle_status: 'certified', current_status: 'archetype_verified', latest_event_type: 'reopened', latest_event_lifecycle: 'certifying' })] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.targets.items[0].lifecycle).toBe('certifying');
    expect(body.catalog.certified_unique_keys).toBe(0);
  });

  test('keeps a firm-unavailable eligible target in its catalog lifecycle and lane', async () => {
    responses = healthyResponses({ targets: [target('research', {
      lifecycle_status: 'eligible', lane: 2, blockers: ['firm_unavailable'],
      current_status: null, latest_event_type: null, latest_event_lifecycle: null,
    })] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.targets.items[0]).toMatchObject({ lifecycle: 'eligible', lane: 2, blockers: ['firm_unavailable'] });
    expect(body).toMatchObject({ lanes: { '2': 1 }, states: { eligible: 1 }, blockers: { firm_unavailable: 1 } });
  });

  test('never counts a superseded fingerprint as certified current evidence', async () => {
    responses = healthyResponses({ targets: [target('old', { lifecycle_status: 'certified', current_status: 'archetype_verified', latest_event_lifecycle: 'superseded' })] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.targets.items[0].lifecycle).toBe('superseded');
    expect(body.catalog.certified_unique_keys).toBe(0);
  });

  test('fails closed for stale producer evidence and duplicate controller cycles', async () => {
    responses = healthyResponses({ plans: [
      { id: 11, plan_hash: 'plan-1', mode: 'observe', generated_at: now.toISOString(), input_as_of: now.toISOString(), body: {} },
      { id: 10, plan_hash: 'plan-0', mode: 'observe', generated_at: new Date(now.getTime() - 27 * 3_600_000).toISOString(), input_as_of: now.toISOString(), body: {} },
    ], freshness: ['catalog', 'archetype_verifier', 'seat_evidence'].map((producer) => ({ plan_id: 11, producer, observed_at: new Date(now.getTime() - 27 * 3_600_000).toISOString(), is_fresh: true })) });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.slo.alerts).toEqual(expect.arrayContaining(['stale_or_missing_producer_evidence', 'duplicate_controller_cycle']));
    expect(body.slo.stop_conditions).toEqual(expect.arrayContaining([
      'producer_freshness_max_age_26h', 'controller_exactly_one_plan_per_mountain_cycle',
    ]));
  });

  test('derives controller cycles in Mountain time instead of comparing exact timestamps', async () => {
    responses = healthyResponses({ plans: [
      { id: 11, plan_hash: 'plan-a', mode: 'observe', generated_at: '2026-01-15T08:00:00.000Z', input_as_of: '2026-01-15T07:30:00.000Z', body: {} },
      { id: 10, plan_hash: 'plan-b', mode: 'observe', generated_at: '2026-01-15T23:40:00.000Z', input_as_of: '2026-01-15T23:30:00.000Z', body: {} },
    ] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.controller.cycle_runs).toEqual({ '2026-01-15': 2 });
    expect(body.slo.stop_conditions).toContain('controller_exactly_one_plan_per_mountain_cycle');
  });

  test('merges persisted hard blockers before lifecycle classification while retaining soft blockers', async () => {
    responses = healthyResponses({ targets: [
      target('hard', { lifecycle_status: 'certified', current_status: 'archetype_verified', latest_event_lifecycle: 'certified' }),
      target('soft', { blockers: ['no_supply'], lifecycle_status: 'certifying' }),
    ], persistedBlockers: [
      { target_id: 'target-hard', blockers: ['blocked_data'] },
      { target_id: 'target-soft', blockers: ['no_edge_validated'] },
    ] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.targets.items).toEqual(expect.arrayContaining([
      expect.objectContaining({ key: 'hard', lifecycle: 'blocked', blockers: ['blocked_data'] }),
      expect.objectContaining({ key: 'soft', lifecycle: 'certifying', blockers: ['no_edge_validated', 'no_supply'] }),
    ]));
  });

  test('retains the research-cap blocker in target detail and the blockers histogram', async () => {
    responses = healthyResponses({ targets: [target('research', { lifecycle_status: 'eligible', blockers: ['firm_unavailable'] })],
      persistedBlockers: [{ target_id: 'target-research', blockers: ['research_cap'] }] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.targets.items[0]).toMatchObject({ lifecycle: 'blocked', blockers: ['firm_unavailable', 'research_cap'] });
    expect(body.blockers).toMatchObject({ firm_unavailable: 1, research_cap: 1 });
  });

  test('fails closed for identity-unavailable targets and exposes blocking SLO evidence', async () => {
    responses = healthyResponses({ targets: [target('unknown', { identity_unavailable: true })] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.targets.items[0]).toMatchObject({ lifecycle: 'blocked', blockers: ['identity_unavailable'] });
    const identityCheck = body.slo.checks.find((check: any) => check.id === 'identity_available');
    expect(identityCheck).toMatchObject({ blocking: true, ok: false, evidence: { unavailable_target_ids: ['target-unknown'] } });
    expect(body.slo.stop_conditions).toContain('identity_available');
  });

  test('flags a current certified certificate without exact immutable evidence provenance', async () => {
    responses = healthyResponses({ targets: [target('A', { lifecycle_status: 'certified', current_status: 'archetype_verified',
      latest_event_lifecycle: 'certified', certificate_evidence_current: false })] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.slo.alerts).toContain('certificate_without_current_fingerprint_evidence');
    expect(body.slo.stop_conditions).toContain('certification_current_fingerprint_evidence_provenance');
    expect(body.targets.items[0].lifecycle).toBe('certifying');
    expect(body.slo.checks.find((check: any) => check.id === 'certification_current_fingerprint_evidence_provenance')).toMatchObject({
      ok: false, evidence: { unbacked_target_ids: ['target-A'] },
    });

    responses = healthyResponses({ targets: [target('A', { lifecycle_status: 'certified', current_status: 'archetype_verified',
      latest_event_lifecycle: 'certified', certificate_evidence_current: true })] });
    const backed = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(backed.slo.alerts).not.toContain('certificate_without_current_fingerprint_evidence');
    expect(backed.targets.items[0].lifecycle).toBe('certified');
  });

  test('evaluates the low-frequency share target with a non-blocking tolerance', async () => {
    responses = healthyResponses({
      targets: [target('A', { lifecycle_status: 'certified', current_status: 'archetype_verified', latest_event_lifecycle: 'certified', velocity_per_day: 0.5 })],
      actions: [{ plan_id: 11, disposition: 'release_certified', count: 1, applied_count: 1 }],
      dailyMutations: [{ trading_date: '2026-07-17', mutations: 11 }],
      capacity: [{ configured_numbered_accounts: 8, active_bench_accounts: 8, occupied_active_bench_seats: 2, cold_spares: 6, safe_capacity_ceiling: 8, measured_at: now.toISOString() }],
    });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.slo.thresholds).toMatchObject({ producer_max_age_hours: 26, exact_runs_per_mountain_cycle: 1,
      ledger_counters: 0, controller_mutations_per_day: 10, planned_applied_agreement: true,
      certification_current_fingerprint_validity: true, certification_current_fingerprint_evidence_provenance: true,
      low_frequency_target_share: 0.25, low_frequency_share_tolerance: 0.05,
      simultaneous_safe_capacity_required: true, issue_1097_remediation_or_canary_required: true,
      observe_only_current_mode: true, identity_available: true });
    expect(body.slo.checks).toHaveLength(13);
    expect(body.slo.checks.every((check: any) => typeof check.id === 'string' && typeof check.blocking === 'boolean' && 'ok' in check && 'evidence' in check)).toBe(true);
    expect(body.slo.stop_conditions).toEqual(expect.arrayContaining([
      'controller_mutations_per_day_at_most_10',
      'issue_1097_remediation_or_canary_required',
    ]));
    expect(body.slo.stop_conditions).not.toContain('low_frequency_target_share_25_percent');
    expect(body.slo.checks.find((check: any) => check.id === 'low_frequency_target_share_25_percent')).toMatchObject({
      blocking: false, ok: false, evidence: { share: 1, target: 0.25, delta: 0.75, tolerance: 0.05 },
    });
    expect(body.capacity).toMatchObject({ safe_capacity_ceiling: 8, measured_at: now.toISOString() });
  });

  test('uses the latest proven capacity fixture while unproven or absent measurements remain fail-closed', async () => {
    responses = healthyResponses({ capacity: [{ configured_numbered_accounts: 8, active_bench_accounts: 8,
      occupied_active_bench_seats: 2, cold_spares: 6, safe_capacity_ceiling: 8, measured_at: now.toISOString() }] });
    const proven = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(proven.capacity).toMatchObject({ safe_capacity_ceiling: 8, measured_at: now.toISOString() });
    expect(proven.slo.checks.find((check: any) => check.id === 'simultaneous_safe_capacity_required')).toMatchObject({ ok: true });

    responses = healthyResponses({ capacity: [{ configured_numbered_accounts: 8, active_bench_accounts: 8,
      occupied_active_bench_seats: 2, cold_spares: 6, safe_capacity_ceiling: null, measured_at: null }] });
    const unproven = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(unproven.capacity).toMatchObject({ safe_capacity_ceiling: null, measured_at: null });
    expect(unproven.slo.stop_conditions).toContain('simultaneous_safe_capacity_required');
  });

  test('blocks campaign scaling when active benches exceed the latest proven ceiling', async () => {
    responses = healthyResponses({ capacity: [{ configured_numbered_accounts: 8, active_bench_accounts: 8,
      occupied_active_bench_seats: 8, cold_spares: 0, safe_capacity_ceiling: 7, measured_at: now.toISOString() }] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.slo.checks.find((check: any) => check.id === 'safe_capacity_ceiling_exceeded')).toMatchObject({ blocking: true, ok: false,
      evidence: { active_bench_accounts: 8, safe_capacity_ceiling: 7 } });
    expect(body.slo.stop_conditions).toContain('safe_capacity_ceiling_exceeded');
  });

  test('counts planned and applied mutations from only mutation dispositions while exposing all actions', async () => {
    responses = healthyResponses({
      actions: [
        { plan_id: 11, disposition: 'release_certified', count: 2, applied_count: 2 },
        { plan_id: 11, disposition: 'keep', count: 45, applied_count: 45 },
        { plan_id: 11, disposition: 'blocked', count: 45, applied_count: 45 },
      ],
      dailyMutations: [],
    });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.controller).toMatchObject({
      action_dispositions: expect.arrayContaining([
        { plan_id: 11, disposition: 'release_certified', count: 2, applied_count: 2 },
        { plan_id: 11, disposition: 'keep', count: 45, applied_count: 45 },
        { plan_id: 11, disposition: 'blocked', count: 45, applied_count: 45 },
      ]),
      planned_count: 2,
      applied_count: 2,
    });
    expect(body.slo.checks.find((check: any) => check.id === 'planned_applied_agreement')).toMatchObject({ ok: true });
    expect(body.slo.checks.find((check: any) => check.id === 'controller_mutations_per_day_at_most_10')).toMatchObject({
      ok: true, evidence: { daily_mutations: [], max: 10 },
    });
  });

  test('returns on-demand reverse-audit counters and explicit capacity/#1097 stops', async () => {
    responses = healthyResponses({ audit: [{ duplicate_bench_winners: 1, bench_multi_occupancy: 0, duplicate_live_winners: 0, live_multi_occupancy: 0, bench_without_live: 0, live_without_bench: 0, ledger_divergence: 0 }], capacity: [] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.reverse_audit).toMatchObject({ fresh_at_response_time: true, counters: { duplicate_bench_winners: 1 } });
    expect(body.slo.alerts).toEqual(expect.arrayContaining(['ledger_audit_divergence', 'safe_capacity_ceiling_unmeasured', 'issue_1097_remediation_or_canary_unavailable']));
  });

  test('fails loud unless exactly one current snapshot exists', async () => {
    responses = [[], ...healthyResponses()];
    expect((await router.request('/api/forward-test/campaign', { headers: auth })).status).toBe(500);
  });

  test('does not contain phantom controller, audit, capacity, remediation, or target columns', async () => {
    responses = healthyResponses();
    expect((await router.request('/api/forward-test/campaign', { headers: auth })).status).toBe(200);
    expect(queries).toHaveLength(11);
    expect(queries[0]).toContain('FROM archetype_catalog_snapshots');
    expect(queries[1]).toContain('FROM archetype_catalog_targets');
    expect(queries[2]).toContain('FROM archetype_certificate_events');
    expect(queries[3]).toContain('FROM evidence_velocity_plans');
    expect(queries[4]).toContain('FROM evidence_velocity_actions');
    expect(queries[5]).toContain('FROM evidence_velocity_applied_actions');
    expect(queries[6]).toContain('FROM evidence_velocity_producer_freshness');
    expect(queries[7]).toContain('WITH latest_plan');
    expect(queries[8]).toContain('FROM forward_test_bench');
    expect(queries[9]).toContain('FROM sim_accounts');
    expect(queries[10]).toContain('FROM evidence_velocity_campaign_reverse_check_results');
    expect(queries[2]).toContain('EXISTS');
    expect(queries[2]).not.toContain('t.execution_fingerprint=e.execution_fingerprint');
    expect(queries[2]).toContain('t.fingerprint_schema_version=e.fingerprint_schema_version');
    expect(queries[3]).toContain("((input_as_of AT TIME ZONE 'America/Denver')::date)::text AS cycle_date");
    expect(queries[9]).toContain("COALESCE(broker_account_name,name) ~ '^SimRalph-[0-9]+$'");
    expect(queries[9]).toContain('FROM campaign_safe_capacity_measurements');
    const sqlText = queries.join('\n');
    for (const phantom of ['evidence_velocity_controller_runs', 'evidence_velocity_ledger_audits', 'evidence_velocity_capacity', 'evidence_velocity_remediation', 'pooled_matched_trades', 'required_matched_trades', 't.velocity_per_day', 't.current_lane']) {
      expect(sqlText).not.toContain(phantom);
    }
  });
});
