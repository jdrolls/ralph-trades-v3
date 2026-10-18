import { afterEach, beforeAll, beforeEach, describe, expect, mock, setSystemTime, test } from 'bun:test';
import { resolve } from 'node:path';
import { createHash } from 'node:crypto';

process.env.RALPH_API_INTERNAL_SECRET = 'campaign-test-secret-32-characters!';
let responses: any[][] = [];
const queries: string[] = [];
const queryValues: unknown[][] = [];
const sql = ((parts: TemplateStringsArray, ...values: unknown[]) => {
  queries.push(parts.join('?'));
  queryValues.push(values);
  const next = responses.shift() ?? [];
  return next instanceof Error ? Promise.reject(next) : Promise.resolve(next);
}) as any;
mock.module('../db', () => ({ sql }));
const db = resolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(db, () => ({ sql }));
mock.module(db.replace(/\.ts$/, ''), () => ({ sql }));

let router: any;
let routeModule: any;
let catalogRouter: any;
const auth = { authorization: `Bearer ${process.env.RALPH_API_INTERNAL_SECRET}` };
const now = new Date('2026-09-08T16:00:00Z');
function target(key: string, extra: Record<string, unknown> = {}) {
  return { key, target_id: `target-${key}`, target_identity: { strategy_type_id: `s-${key}`, instrument_id: 'MNQ.v.0' },
    strategy_type_id: `s-${key}`, instrument_id: 'MNQ.v.0', strategy_category: 'breakout', identity_unavailable: false,
    execution_fingerprint: `fp-${key}`, fingerprint_schema_version: 'execution-fingerprint/v1', lifecycle_status: 'certifying', lane: 3,
    blockers: [], candidate_supply: 0, edge_validated_supply: 0, pooled_matched: 8, pooled_regimes: 2, distinct_seats: 2, verified_seats: 1,
    current_status: 'archetype_unverified', latest_event_type: 'observed', latest_event_lifecycle: 'certifying',
    velocity_per_day: 2, current_lanes: 3, certificate_evidence_current: true, certificate_granted_at: null, ...extra };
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
  const targetRows = overrides.targets ?? [target('A'), target('B', { lane: 4, lifecycle_status: 'certified', current_status: 'archetype_verified', latest_event_lifecycle: 'certified', velocity_per_day: 1, certificate_granted_at: new Date(now.getTime() - 3_600_000).toISOString() })];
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
    overrides.reverseCheck ?? [], overrides.canaryConfig ?? [], overrides.canaryEvents ?? [],
    overrides.activationModes ?? activationModes(), overrides.activationTransitions ?? [], overrides.activationDrill ?? [],
    // Session peers default to the evaluated window; tests add older rows explicitly.
    overrides.sessionPeers ?? (overrides.plans ?? [{ id: 11, mode: 'observe', input_as_of: now.toISOString(), applied_at: null }]),
    // The RTH witness runs after the batch (it is memoized; the cache resets per test).
    overrides.rthSessions ?? weekdaySessions('2026-07-01', '2026-09-08'),
  ];
}
// #1100: NY dates with RTH live_bars (the completed-session witness), as the route returns them.
function weekdaySessions(from: string, to: string, holidays: string[] = []) {
  const rows: { session_date: string }[] = [];
  for (let day = new Date(`${from}T00:00:00Z`); day <= new Date(`${to}T00:00:00Z`); day.setUTCDate(day.getUTCDate() + 1)) {
    const date = day.toISOString().slice(0, 10);
    if (day.getUTCDay() !== 0 && day.getUTCDay() !== 6 && !holidays.includes(date)) rows.push({ session_date: date });
  }
  return rows;
}
// #1240: the ten #1100 activation stages as the migration seeds them — stages 1-2
// armed, 3-10 disarmed. `armed` names the contiguous prefix that should be enabled.
const ACTIVATION_STAGES = ['catalog_report_only', 'controller_observe_only', 'controller_bounded_write', 'controller_full_campaign',
  'remediation_judge_observe_only', 'auto_file', 'auto_patch_draft_pr', 'auto_merge_classifier_infra',
  'auto_merge_sim_canary_executor', 'full_automatic_rollout'];
function activationModes(armed = 2, extraEnabled: string[] = []) {
  return ACTIVATION_STAGES.map((mode, index) => ({ mode, stage: index + 1,
    enabled: index < armed || extraEnabled.includes(mode),
    updated_at: now.toISOString(), updated_by: 'migration:#1240', rollback_procedure: 'disable via campaign_activation_controls.ts disable' }));
}
const drillSteps = (overrides: Record<string, boolean> = {}) => [
  'observe_only_baseline', 'bounded_write_armed', 'bounded_write_authority_granted',
  'canary_blast_radius_verified', 'rolled_back_to_baseline', 'bounded_write_authority_revoked',
].map((id) => ({ id, ok: overrides[id] ?? true, reason: 'ok', evidence: { observed_step: id } }));
const canaryCheck = (ok = true, extra: Record<string, unknown> = {}) => ({
  id: 'canary_expected_commit_and_canary_first_verified', blocking: true, ok,
  evidence: { result: ok ? 'pass' : 'fail', feature_name: 'exec-fidelity', expected_commit: 'abc1234def',
    affected_path: 'engine/src/live', checks: [{ id: 'running_service_exact_commit', ok }],
    reasons: ok ? [] : ['running_commit_mismatch'] },
  ...extra });
function validDrillReceipt(overrides: Record<string, unknown> = {}) {
  return {
    id: 1, actor: 'jdrolls', outcome: 'passed', drilled_mode: 'controller_bounded_write', drilled_stage: 3,
    started_at: new Date(now.getTime() - 180_000).toISOString(), finished_at: now.toISOString(), steps: drillSteps(),
    enable_transition_id: '7', rollback_transition_id: '8',
    enable_transition_mode: 'controller_bounded_write', enable_previous_enabled: false, enable_new_enabled: true,
    enable_transition_actor: 'jdrolls', enable_transitioned_at: new Date(now.getTime() - 120_000).toISOString(),
    rollback_transition_mode: 'controller_bounded_write', rollback_previous_enabled: true, rollback_new_enabled: false,
    rollback_transition_actor: 'jdrolls', rollback_transitioned_at: new Date(now.getTime() - 60_000).toISOString(),
    rollback_rolled_back_from: '7', canary_evidence: {
      id: 42, run_at: new Date(now.getTime() - 90_000).toISOString(), status: 'healthy', checks: [canaryCheck(true)],
    },
    ...overrides,
  };
}
const canaryConfigRow = { id: 1, mode: 'observe', max_actions_per_run: 1, updated_at: now.toISOString(), updated_by: 'migration:#1097-slice-4' };
// Every #1097 gate condition satisfied — the only fixture from which `available` may be true.
function remediationGreen(overrides: Record<string, any> = {}) {
  return healthyResponses({
    reverseCheck: [{ id: 3, receipt_hash: 'sha256:receipt', run_at: now.toISOString(), status: 'ok', plan_id: 11,
      checks: [canaryCheck(true)], payload: {} }],
    canaryConfig: [canaryConfigRow], canaryEvents: [], ...overrides,
  });
}
// Asserts 200 so a data-contract 500 can never make a "does not contain X" assertion pass vacuously.
const campaign = async (rows: any[]) => {
  responses = rows;
  const response = await router.request('/api/forward-test/campaign', { headers: auth });
  expect(response.status).toBe(200);
  return response.json();
};

beforeAll(async () => {
  routeModule = await import('../evidence-velocity-campaign');
  router = routeModule.default;
  catalogRouter = (await import('../forward-test')).default;
});
beforeEach(() => {
  setSystemTime(now); responses = []; queries.length = 0; queryValues.length = 0;
  routeModule.resetRthSessionCacheForTests();
});
afterEach(() => setSystemTime());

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

  test('keys controller cycles on the completed RTH session, not the Mountain calendar date', async () => {
    // Same Mountain date (2026-01-15), different sessions: 02:30 ET is Wed's session, 18:30 ET is Thu's.
    responses = healthyResponses({ rthSessions: weekdaySessions('2026-01-01', '2026-01-16'), plans: [
      { id: 11, plan_hash: 'plan-a', mode: 'observe', generated_at: '2026-01-15T23:40:00.000Z', input_as_of: '2026-01-15T23:30:00.000Z', body: {} },
      { id: 10, plan_hash: 'plan-b', mode: 'observe', generated_at: '2026-01-15T08:00:00.000Z', input_as_of: '2026-01-15T07:30:00.000Z', body: {} },
    ] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json() as any;
    expect(body.controller.cycle_runs).toEqual({ '2026-01-14': 1, '2026-01-15': 1 });
    expect(body.controller.duplicate_cycle).toBe(false);
    const check = body.slo.checks.find((check: any) => check.id === 'controller_exactly_one_plan_per_mountain_cycle');
    expect(check).toMatchObject({ ok: true, evidence: { cycle_key: 'completed_ny_rth_session', plan_sessions: { 10: '2026-01-14', 11: '2026-01-15' } } });
  });

  test('two inputs for one RTH session on different Mountain dates are a duplicate cycle', async () => {
    // Both represent Tue 2026-09-01's completed session: 00:30Z = Tue 20:30 ET / Tue 18:30 MT,
    // 06:30Z = Wed 02:30 ET / Wed 00:30 MT — different Mountain dates, one session.
    responses = healthyResponses({ plans: [
      { id: 21, mode: 'observe', input_as_of: '2026-09-02T06:30:00Z', applied_at: null, recorded_write_count: 0 },
      { id: 20, mode: 'observe', input_as_of: '2026-09-02T00:30:00Z', applied_at: null, recorded_write_count: 0 },
    ] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json() as any;
    expect(body.controller.cycle_runs).toEqual({ '2026-09-01': 2 });
    expect(body.controller.duplicate_cycle).toBe(true);
    expect(body.slo.alerts).toContain('duplicate_controller_cycle');
    expect(body.slo.stop_conditions).toContain('controller_exactly_one_plan_per_mountain_cycle');
    const check = body.slo.checks.find((check: any) => check.id === 'controller_exactly_one_plan_per_mountain_cycle');
    expect(check.evidence.duplicate_session_plan_ids).toEqual({ '2026-09-01': [21, 20] });
  });

  test('Friday post-close and Monday post-close inputs are distinct cycles across the weekend', async () => {
    responses = healthyResponses({ plans: [
      { id: 31, mode: 'observe', input_as_of: '2026-09-01T00:30:00Z', applied_at: null, recorded_write_count: 0 }, // Mon 08-31 20:30 ET
      { id: 30, mode: 'observe', input_as_of: '2026-08-29T00:30:00Z', applied_at: null, recorded_write_count: 0 }, // Fri 08-28 20:30 ET
    ] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json() as any;
    expect(body.controller.cycle_runs).toEqual({ '2026-08-28': 1, '2026-08-31': 1 });
    expect(body.slo.stop_conditions).not.toContain('controller_exactly_one_plan_per_mountain_cycle');
  });

  test('a Monday pre-close input still represents Friday and duplicates its cycle', async () => {
    responses = healthyResponses({ plans: [
      { id: 31, mode: 'observe', input_as_of: '2026-08-31T14:00:00Z', applied_at: null, recorded_write_count: 0 }, // Mon 10:00 ET
      { id: 30, mode: 'observe', input_as_of: '2026-08-29T00:30:00Z', applied_at: null, recorded_write_count: 0 },
    ] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json() as any;
    expect(body.controller.cycle_runs).toEqual({ '2026-08-28': 2 });
    expect(body.slo.stop_conditions).toContain('controller_exactly_one_plan_per_mountain_cycle');
  });

  test('finds a same-session cycle older than the 20-row display window', async () => {
    // 20 distinct post-close sessions are evaluated; plan 1 (beyond the window) re-ran the oldest session.
    const sessions = weekdaySessions('2026-08-10', '2026-09-04').map((row) => row.session_date);
    const window = sessions.map((date, index) => ({ id: 100 + index, mode: 'observe', applied_at: null, recorded_write_count: 0,
      input_as_of: new Date(`${date}T20:30:00-04:00`).toISOString() })).reverse();
    expect(window).toHaveLength(20);
    const older = { id: 1, mode: 'observe', applied_at: null, recorded_write_count: 0, input_as_of: '2026-08-11T01:00:00Z' }; // Mon 08-10 21:00 ET
    responses = healthyResponses({ plans: window, sessionPeers: [...window, older] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json() as any;
    expect(body.controller.cycle_runs['2026-08-10']).toBe(2);
    expect(body.controller.duplicate_cycle).toBe(true);
    const check = body.slo.checks.find((check: any) => check.id === 'controller_exactly_one_plan_per_mountain_cycle');
    expect(check).toMatchObject({ ok: false, evidence: { duplicate_session_plan_ids: { '2026-08-10': [100, 1] } } });
    // Without the older peer the same window is exactly one cycle per session.
    responses = healthyResponses({ plans: window });
    const clean = await (await router.request('/api/forward-test/campaign', { headers: auth })).json() as any;
    expect(clean.slo.stop_conditions).not.toContain('controller_exactly_one_plan_per_mountain_cycle');
  });

  test('a holiday observe rerun is advisory, but an unresolvable session fails closed', async () => {
    const rthSessions = weekdaySessions('2026-08-01', '2026-09-08', ['2026-09-07']);
    responses = healthyResponses({ rthSessions, plans: [
      { id: 61, mode: 'observe', input_as_of: '2026-09-08T00:30:00Z', applied_at: null, recorded_write_count: 0 }, // Labor Day 20:30 ET
      { id: 60, mode: 'observe', input_as_of: '2026-09-05T00:30:00Z', applied_at: null, recorded_write_count: 0 }, // Fri 09-04 20:30 ET
    ] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json() as any;
    const check = body.slo.checks.find((check: any) => check.id === 'controller_exactly_one_plan_per_mountain_cycle');
    expect(check).toMatchObject({ ok: true, evidence: { cycle_runs: { '2026-09-04': 1 }, weekend_observe_plan_ids: [61] } });
    routeModule.resetRthSessionCacheForTests(); // same witness key, different bar set
    responses = healthyResponses({ rthSessions: [], plans: [{ id: 60, mode: 'observe', input_as_of: '2026-09-05T00:30:00Z', applied_at: null, recorded_write_count: 0 }] });
    const unresolved = await (await router.request('/api/forward-test/campaign', { headers: auth })).json() as any;
    expect(unresolved.slo.checks.find((check: any) => check.id === 'controller_exactly_one_plan_per_mountain_cycle'))
      .toMatchObject({ ok: false, evidence: { invalid_cycle_plan_ids: [60] } });
  });

  test('memoizes the RTH session witness for the TTL and never caches an error', async () => {
    const witnessQueries = () => queries.filter((query) => query.includes('FROM live_bars')).length;
    const withoutWitness = () => healthyResponses().slice(0, -1);
    await campaign(healthyResponses());
    expect(witnessQueries()).toBe(1);
    setSystemTime(new Date(now.getTime() + routeModule.RTH_SESSION_CACHE_TTL_MS - 1));
    await campaign(withoutWitness()); // inside the TTL: served from the memo
    expect(witnessQueries()).toBe(1);
    setSystemTime(new Date(now.getTime() + routeModule.RTH_SESSION_CACHE_TTL_MS));
    await campaign(healthyResponses()); // TTL elapsed: re-queried
    expect(witnessQueries()).toBe(2);
    // A failed witness query fails closed and is not stored.
    routeModule.resetRthSessionCacheForTests();
    responses = [...withoutWitness(), new Error('live_bars timeout')];
    expect((await router.request('/api/forward-test/campaign', { headers: auth })).status).toBe(500);
    expect(witnessQueries()).toBe(3);
    await campaign(healthyResponses());
    expect(witnessQueries()).toBe(4);
  });

  test('a malformed RTH session witness row is a data-contract failure', async () => {
    responses = healthyResponses({ rthSessions: [{ session_date: '09/04/2026' }] });
    expect((await router.request('/api/forward-test/campaign', { headers: auth })).status).toBe(500);
  });

  test('keeps proven weekend observations advisory without hiding their historical records', async () => {
    responses = healthyResponses({ plans: [
      { id: 50, input_as_of: now.toISOString(), mode: 'observe', applied_at: null },
      { id: 41, input_as_of: '2026-08-30T05:28:57Z', mode: 'observe', applied_at: null, recorded_write_count: 0 },
      { id: 40, input_as_of: '2026-08-30T00:04:45Z', mode: 'observe', applied_at: null, recorded_write_count: 0 },
    ] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json() as any;
    const check = body.slo.checks.find((check: any) => check.id === 'controller_exactly_one_plan_per_mountain_cycle');
    expect(check).toMatchObject({ ok: true, evidence: { weekend_observe_plan_ids: [41, 40], invalid_cycle_plan_ids: [] } });
    expect(body.slo.stop_conditions).not.toContain('controller_exactly_one_plan_per_mountain_cycle');
  });

  for (const extra of [
    { recorded_write_count: undefined }, { recorded_write_count: null }, { recorded_write_count: '0' },
    { recorded_write_count: 1 }, { mode: 'bounded_write' }, { mode: 'campaign' },
    { applied_at: '2026-08-30T05:30:00Z' }, { applied_at: undefined },
    { input_as_of: 'invalid' },
  ]) test(`weekend plan fails closed with ${JSON.stringify(extra)}`, async () => {
    responses = healthyResponses({ plans: [
      { id: 50, input_as_of: now.toISOString(), mode: 'observe', applied_at: null },
      { id: 41, input_as_of: '2026-08-30T05:28:57Z', mode: 'observe', applied_at: null, recorded_write_count: 0, ...extra },
    ] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json() as any;
    expect(body.slo.stop_conditions).toContain('controller_exactly_one_plan_per_mountain_cycle');
  });

  test('weekend observations alone cannot prove a trading cycle ran', async () => {
    responses = healthyResponses({ plans: [
      { id: 41, input_as_of: '2026-08-30T05:28:57Z', mode: 'observe', applied_at: null, recorded_write_count: 0 },
    ] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json() as any;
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
      latest_event_lifecycle: 'certified', certificate_evidence_current: false, certificate_granted_at: new Date(now.getTime() - 3_600_000).toISOString() })] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.slo.alerts).toContain('certificate_without_current_fingerprint_evidence');
    expect(body.slo.stop_conditions).toContain('certification_current_fingerprint_evidence_provenance');
    expect(body.targets.items[0].lifecycle).toBe('certifying');
    expect(body.slo.checks.find((check: any) => check.id === 'certification_current_fingerprint_evidence_provenance')).toMatchObject({
      ok: false, evidence: { unbacked_target_ids: ['target-A'] },
    });

    responses = healthyResponses({ targets: [target('A', { lifecycle_status: 'certified', current_status: 'archetype_verified',
      latest_event_lifecycle: 'certified', certificate_evidence_current: true, certificate_granted_at: new Date(now.getTime() - 3_600_000).toISOString() })] });
    const backed = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(backed.slo.alerts).not.toContain('certificate_without_current_fingerprint_evidence');
    expect(backed.targets.items[0].lifecycle).toBe('certified');
  });

  test('reconciles equal projected and catalog certified key sets', async () => {
    responses = healthyResponses({ targets: [target('A', { lifecycle_status: 'certified', current_status: 'archetype_verified',
      latest_event_lifecycle: 'certified', certificate_evidence_current: true, certificate_granted_at: new Date(now.getTime() - 3_600_000).toISOString() })] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.catalog).toMatchObject({ certified_unique_keys: 1, catalog_certified_count: 1 });
    expect(body.slo.checks.find((check: any) => check.id === 'certified_numerator_reconciles_with_catalog')).toMatchObject({
      blocking: true, ok: true, evidence: { reason: 'ok', projected_certified_keys: 1, catalog_certified_keys: 1 },
    });
  });

  test('blocks when the projected certified numerator is ahead of the catalog', async () => {
    responses = healthyResponses({ targets: [target('ahead', { lifecycle_status: 'candidate_backed', current_status: 'archetype_verified',
      latest_event_lifecycle: 'certified', certificate_evidence_current: true, certificate_granted_at: new Date(now.getTime() - 3_600_000).toISOString() })] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    const check = body.slo.checks.find((entry: any) => entry.id === 'certified_numerator_reconciles_with_catalog');
    expect(check).toMatchObject({ ok: false, evidence: { reason: 'projection_ahead_of_catalog', only_in_projection: ['ahead'] } });
    expect(body.slo.stop_conditions).toContain('certified_numerator_reconciles_with_catalog');
  });

  test('blocks when the catalog certified numerator is ahead of the projection', async () => {
    responses = healthyResponses({ targets: [target('ahead', { lifecycle_status: 'certified', current_status: 'archetype_unverified',
      latest_event_lifecycle: 'certifying' })] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.slo.checks.find((check: any) => check.id === 'certified_numerator_reconciles_with_catalog')).toMatchObject({
      ok: false, evidence: { reason: 'catalog_ahead_of_projection', only_in_catalog: ['ahead'] },
    });
  });

  test('honestly marks truncated certified numerator divergence evidence', async () => {
    const projected = Array.from({ length: 21 }, (_, index) => target(`projected-${index}`, {
      lifecycle_status: 'candidate_backed', current_status: 'archetype_verified', latest_event_lifecycle: 'certified',
      certificate_granted_at: new Date(now.getTime() - 3_600_000).toISOString(),
    }));
    const catalog = Array.from({ length: 21 }, (_, index) => target(`catalog-${index}`, { lifecycle_status: 'certified' }));
    responses = healthyResponses({ targets: [...projected, ...catalog] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    // NOTE: assert the arrays by length directly rather than via `expect.any(Array)` inside
    // toMatchObject — Bun 1.3.x's toMatchObject overwrites the received property with the
    // matcher, so a later `toHaveLength` on the same object would read `Any<Array>`.
    const check = body.slo.checks.find((entry: any) => entry.id === 'certified_numerator_reconciles_with_catalog');
    expect(check).toMatchObject({
      ok: false, evidence: { reason: 'divergent', only_in_projection_truncated: true, only_in_catalog_truncated: true },
    });
    expect(check.evidence.only_in_projection).toHaveLength(20);
    expect(check.evidence.only_in_catalog).toHaveLength(20);
    expect(check.evidence.projected_certified_keys).toBe(21);
    expect(check.evidence.catalog_certified_keys).toBe(21);
  });

  test('evaluates the low-frequency share target with a non-blocking tolerance', async () => {
    responses = healthyResponses({
      targets: [target('A', { lifecycle_status: 'certified', current_status: 'archetype_verified', latest_event_lifecycle: 'certified', velocity_per_day: 0.5, certificate_granted_at: new Date(now.getTime() - 3_600_000).toISOString() })],
      actions: [{ plan_id: 11, disposition: 'release_certified', count: 1, applied_count: 1 }],
      dailyMutations: [{ trading_date: '2026-07-17', mutations: 11 }],
      capacity: [{ configured_numbered_accounts: 8, active_bench_accounts: 8, occupied_active_bench_seats: 2, cold_spares: 6, safe_capacity_ceiling: 8, measured_at: now.toISOString() }],
    });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.slo.thresholds).toMatchObject({ producer_max_age_hours: 26, exact_runs_per_mountain_cycle: 1,
      ledger_counters: 0, controller_mutations_per_day: 10, planned_applied_agreement: true,
      certification_current_fingerprint_validity: true, certification_current_fingerprint_evidence_provenance: true,
      certified_key_not_superseded_after_certificate: true, certified_numerator_reconciles_with_catalog: true,
      low_frequency_target_share: 0.25, low_frequency_share_tolerance: 0.05,
      simultaneous_safe_capacity_required: true, issue_1097_remediation_or_canary_required: true,
      observe_only_current_mode: true, identity_available: true, activation_stage_chain_contiguous: true,
      completion_claim_evidence_non_vacuous: true, completion_blocker_vocabulary_known: true,
      activation_reversibility_drill_proven: true });
    // 18 from #1405's completion-claim gate + `campaign_reverse_check_producer_fresh` (#1420)
    // + `activation_reversibility_drill_proven` (#1100 AC-8).
    expect(body.slo.checks).toHaveLength(20);
    expect(body.slo.checks.find((check: any) => check.id === 'campaign_reverse_check_producer_fresh'))
      .toMatchObject({ blocking: true });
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

  test('compares measured dispatch capacity with enabled seats rather than cold inventory', async () => {
    responses = healthyResponses({ capacity: [{ configured_numbered_accounts: 160, active_bench_accounts: 160,
      occupied_active_bench_seats: 90, cold_spares: 70, safe_capacity_ceiling: 90, measured_at: now.toISOString() }] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.capacity.cold_spares).toBe(70);
    expect(body.slo.checks.find((check: any) => check.id === 'safe_capacity_ceiling_exceeded')).toMatchObject({
      ok: true, evidence: { active_bench_accounts: 160, occupied_active_bench_seats: 90, demand_basis: 'enabled_bench_seats' },
    });
  });

  test.each([undefined, null, true, -1, 1.5, '2'])('fails closed on malformed enabled capacity %p', async (demand) => {
    responses = healthyResponses({ capacity: [{ active_bench_accounts: 160, occupied_active_bench_seats: demand,
      safe_capacity_ceiling: 90, measured_at: now.toISOString() }] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.slo.checks.find((check: any) => check.id === 'safe_capacity_ceiling_exceeded')).toMatchObject({
      ok: false, evidence: { reason: 'enabled_capacity_unavailable' },
    });
  });

  test('blocks campaign scaling when active benches exceed the latest proven ceiling', async () => {
    responses = healthyResponses({ capacity: [{ configured_numbered_accounts: 8, active_bench_accounts: 8,
      occupied_active_bench_seats: 8, cold_spares: 0, safe_capacity_ceiling: 7, measured_at: now.toISOString() }] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.slo.checks.find((check: any) => check.id === 'safe_capacity_ceiling_exceeded')).toMatchObject({ blocking: true, ok: false,
      evidence: { active_bench_accounts: 8, safe_capacity_ceiling: 7 } });
    expect(body.slo.stop_conditions).toContain('safe_capacity_ceiling_exceeded');
  });

  test('fails closed when a proven capacity ceiling is older than 26 hours', async () => {
    responses = healthyResponses({ capacity: [{ configured_numbered_accounts: 8, active_bench_accounts: 7,
      occupied_active_bench_seats: 7, cold_spares: 1, safe_capacity_ceiling: 8,
      measured_at: new Date(now.getTime() - 30 * 3_600_000).toISOString() }] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    const required = body.slo.checks.find((check: any) => check.id === 'simultaneous_safe_capacity_required');
    const exceeded = body.slo.checks.find((check: any) => check.id === 'safe_capacity_ceiling_exceeded');
    expect(required.ok).toBe(false);
    expect(exceeded).toMatchObject({ ok: false, evidence: { reason: 'ceiling_evidence_stale' } });
    expect(body.slo.stop_conditions).toEqual(expect.arrayContaining([
      'simultaneous_safe_capacity_required', 'safe_capacity_ceiling_exceeded',
    ]));
  });

  test('fails closed when no safe capacity ceiling has been measured', async () => {
    responses = healthyResponses({ capacity: [{ configured_numbered_accounts: 8, active_bench_accounts: 0,
      occupied_active_bench_seats: 0, cold_spares: 8, safe_capacity_ceiling: null, measured_at: null }] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    const exceeded = body.slo.checks.find((check: any) => check.id === 'safe_capacity_ceiling_exceeded');
    expect(exceeded).toMatchObject({ ok: false, evidence: { reason: 'ceiling_unmeasured' } });
    expect(body.slo.stop_conditions).toContain('safe_capacity_ceiling_exceeded');
  });

  test('passes the capacity ceiling check for fresh evidence under the ceiling', async () => {
    responses = healthyResponses({ capacity: [{ configured_numbered_accounts: 8, active_bench_accounts: 7,
      occupied_active_bench_seats: 7, cold_spares: 1, safe_capacity_ceiling: 8, measured_at: now.toISOString() }] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.slo.checks.find((check: any) => check.id === 'safe_capacity_ceiling_exceeded')).toMatchObject({
      ok: true, evidence: { reason: 'ok' },
    });
  });

  test('fails the capacity ceiling check for fresh evidence over the ceiling', async () => {
    responses = healthyResponses({ capacity: [{ configured_numbered_accounts: 8, active_bench_accounts: 8,
      occupied_active_bench_seats: 8, cold_spares: 0, safe_capacity_ceiling: 7, measured_at: now.toISOString() }] });
    const body = await (await router.request('/api/forward-test/campaign', { headers: auth })).json();
    expect(body.slo.checks.find((check: any) => check.id === 'safe_capacity_ceiling_exceeded')).toMatchObject({
      ok: false, evidence: { reason: 'ceiling_exceeded' },
    });
  });

  test('counts planned and applied mutations from only mutation dispositions while exposing all actions', async () => {
    responses = healthyResponses({
      plans: [{ id: 11, mode: 'bounded_write', generated_at: now.toISOString(), input_as_of: now.toISOString() }],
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

  test.each([
    ['observe', 2, 0, true], ['observe', 2, 2, false],
    ['bounded_write', 2, 0, false], ['bounded_write', 2, 2, true],
    ['campaign', 2, 2, true], ['unknown', 0, 0, false], [null, 0, 0, false],
    ['observe', -1, 0, false], ['observe', null, 0, false], ['observe', 2, false, false],
  ])('checks proposal accounting for mode %s counts %s/%s', async (mode, count, applied, ok) => {
    const body = await campaign(healthyResponses({
      plans: [{ id: 11, mode, generated_at: now.toISOString(), input_as_of: now.toISOString() }],
      actions: [{ plan_id: 11, disposition: 'release_certified', count, applied_count: applied }],
    }));
    expect(body.slo.checks.find((check: any) => check.id === 'planned_applied_agreement').ok).toBe(ok);
  });

  test.each(['certified_exact', 'inherited_same_fingerprint'])('allocator %s never grants or revokes certification', async (marker) => {
    const certified = { lifecycle_status: 'certified', current_status: 'archetype_verified',
      latest_event_lifecycle: 'certified', certificate_granted_at: now.toISOString(), candidate_supply: 1 };
    const body = await campaign(healthyResponses({
      targets: [target('valid', certified), target('unproven', { candidate_supply: 1 }),
        target('stale', { ...certified, certificate_evidence_current: false }),
        target('hard', certified)],
      persistedBlockers: ['valid', 'unproven', 'stale', 'hard'].map((key) => ({
        target_id: `target-${key}`, blockers: key === 'hard' ? [marker, 'blocked_data'] : [marker],
      })),
    }));
    expect(body.targets.items.map((row: any) => [row.key, row.lifecycle])).toEqual([
      ['hard', 'blocked'], ['stale', 'certifying'], ['unproven', 'certifying'], ['valid', 'certified'],
    ]);
    expect(body.completion.unknown_blockers).toEqual([]);
    expect(body.completion.external_blocker_allowlist).toEqual(['firm_unavailable']);
    expect(body.completion.unresolved_keys).toBe(3);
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
    expect(queries).toHaveLength(18);
    expect(queries[16]).toContain('FROM evidence_velocity_daily_plans p CROSS JOIN bounds');
    expect(queries[16]).not.toMatch(/LIMIT \d+`?$/);
    expect(queries[17]).toContain('SELECT DISTINCT (b.bar_start_utc AT TIME ZONE \'America/New_York\')::date::text AS session_date');
    expect(queries[17]).toContain('FROM live_bars b');
    expect(queries[17]).toContain('b.captured_at >= ?::timestamptz');
    expect(queryValues[17]).toEqual(['2026-08-17T00:00:00Z', '2026-08-17T00:00:00Z']);
    expect(queries[3]).not.toContain('America/Denver');
    expect(queries[13]).toContain('FROM campaign_activation_modes');
    expect(queries[14]).toContain('FROM campaign_activation_transitions');
    expect(queries[15]).toContain('FROM campaign_activation_drill_runs');
    expect(queries[15]).toContain('d.canary_evidence');
    expect(queries[15]).toContain('LEFT JOIN campaign_activation_transitions enable_transition');
    expect(queries[15]).toContain('LEFT JOIN campaign_activation_transitions rollback_transition');
    expect(queries[0]).toContain('FROM archetype_catalog_snapshots');
    expect(queries[1]).toContain('FROM archetype_catalog_targets');
    expect(queries[1]).toContain('t.candidate_supply,t.edge_validated_supply');
    expect(queries[2]).toContain('FROM archetype_certificate_events');
    expect(queries[3]).toContain('FROM evidence_velocity_daily_plans');
    expect(queries[4]).toContain('FROM evidence_velocity_actions');
    expect(queries[5]).toContain('FROM evidence_velocity_applied_actions');
    expect(queries[6]).toContain('FROM evidence_velocity_producer_freshness');
    expect(queries[7]).toContain('WITH latest_plan');
    expect(queries[8]).toContain('FROM forward_test_bench');
    expect(queries[9]).toContain('FROM sim_accounts');
    expect(queries[10]).toContain('FROM evidence_velocity_campaign_reverse_check_results');
    expect(queries[2]).toContain('EXISTS');
    expect(queries[2]).toContain('AS schema_version_current');
    expect(queries[2]).toContain('AS fingerprint_in_current_catalog');
    expect(queries[2]).toContain('t.execution_fingerprint=e.execution_fingerprint');
    expect(queries[2]).toContain('WHERE t.snapshot_id=? AND t.archetype_key=e.archetype_key\n        ) ORDER BY');
    expect(queries[9]).toContain("COALESCE(broker_account_name,name) ~ '^SimRalph-[0-9]+$'");
    expect(queries[9]).toContain('FROM campaign_safe_capacity_measurements');
    const sqlText = queries.join('\n');
    for (const phantom of ['evidence_velocity_controller_runs', 'evidence_velocity_ledger_audits', 'evidence_velocity_capacity', 'evidence_velocity_remediation', 'pooled_matched_trades', 'required_matched_trades', 't.velocity_per_day', 't.current_lane']) {
      expect(sqlText).not.toContain(phantom);
    }
  });

  test('surfaces a supersession event recorded at a superseded schema version', async () => {
    const history = [{ key: 'A', key_schema_version: 'archetype-key/legacy-v0', execution_fingerprint: 'fp-A-old',
      fingerprint_schema_version: 'execution-fingerprint/legacy-v0', event_type: 'superseded', resulting_lifecycle: 'superseded',
      supersedes_fingerprint: 'fp-A-older', created_at: now.toISOString(), schema_version_current: false, fingerprint_in_current_catalog: false }];
    const body = await campaign(healthyResponses({ targets: [target('A')], history }));
    expect(body.fingerprint_history).toHaveLength(1);
    expect(body.fingerprint_history[0]).toMatchObject({ historical_schema: true, is_supersession: true, supersedes_fingerprint: 'fp-A-older' });
  });

  test('labels a current-schema history event as not historical', async () => {
    const history = [{ key: 'A', execution_fingerprint: 'fp-A', event_type: 'recertified', resulting_lifecycle: 'certified',
      created_at: now.toISOString(), schema_version_current: true, fingerprint_in_current_catalog: true }];
    const body = await campaign(healthyResponses({ targets: [target('A')], history }));
    expect(body.fingerprint_history[0]).toMatchObject({ historical_schema: false, schema_version_current: true });
  });

  test('counts supersession in the top-level summary', async () => {
    const history = [
      { key: 'A', execution_fingerprint: 'fp-A-old', fingerprint_schema_version: 'execution-fingerprint/legacy-v0', event_type: 'superseded', created_at: now.toISOString(), schema_version_current: false },
      { key: 'B', execution_fingerprint: 'fp-B-old', fingerprint_schema_version: 'execution-fingerprint/v1', event_type: 'superseded', created_at: now.toISOString(), schema_version_current: true },
      { key: 'A', execution_fingerprint: 'fp-A', event_type: 'reopened', created_at: now.toISOString(), schema_version_current: true },
    ];
    const body = await campaign(healthyResponses({ history }));
    expect(body.supersession).toMatchObject({ events_total: 2, certificates_demoted: 1, historical_schema_events: 1, keys_with_supersession: 2 });
  });

  test('exposes a superseded predecessor on the target that still carries the key', async () => {
    const history = [{ key: 'A', execution_fingerprint: 'fp-A-old', event_type: 'superseded', resulting_lifecycle: 'superseded',
      created_at: now.toISOString(), schema_version_current: false }];
    const body = await campaign(healthyResponses({ targets: [target('A')], history }));
    expect(body.targets.items[0].supersession).toMatchObject({ predecessors: 1,
      latest_predecessor: { execution_fingerprint: 'fp-A-old' } });
  });

  test('does not let a legacy supersession change the current lifecycle', async () => {
    const history = [{ key: 'A', execution_fingerprint: 'fp-A-old', event_type: 'superseded', resulting_lifecycle: 'superseded',
      created_at: now.toISOString(), schema_version_current: false }];
    const body = await campaign(healthyResponses({ targets: [target('A')], history }));
    expect(body.targets.items[0].lifecycle).toBe('certifying');
  });

  test('blocks when a certified key was superseded after its certificate was granted', async () => {
    const grantedAt = new Date(now.getTime() - 3_600_000).toISOString();
    const history = [{ key: 'A', execution_fingerprint: 'fp-A-old', event_type: 'superseded', created_at: now.toISOString(), schema_version_current: false }];
    const body = await campaign(healthyResponses({ targets: [target('A', { lifecycle_status: 'certified', current_status: 'archetype_verified',
      latest_event_lifecycle: 'certified', certificate_granted_at: grantedAt })], history }));
    const check = body.slo.checks.find((entry: any) => entry.id === 'certified_key_not_superseded_after_certificate');
    expect(body.targets.items[0]).toMatchObject({ lifecycle: 'certifying', supersession: {
      certificate_superseded: true, demoted_from: 'certified', reason: 'superseded_after_certificate',
    } });
    expect(body.catalog.certified_unique_keys).toBe(0);
    expect(check).toMatchObject({ ok: false, evidence: { certified_keys: 1, demoted_keys: 1,
      violations: [{ key: 'A', reason: 'superseded_after_certificate' }] } });
    expect(body.slo.stop_conditions).toContain('certified_key_not_superseded_after_certificate');
    expect(body.slo.alerts).toContain('certified_key_superseded_after_certificate');
  });

  test('passes when the certificate post-dates the supersession', async () => {
    const supersededAt = new Date(now.getTime() - 3_600_000).toISOString();
    const history = [{ key: 'A', execution_fingerprint: 'fp-A-old', event_type: 'superseded', created_at: supersededAt, schema_version_current: false }];
    const body = await campaign(healthyResponses({ targets: [target('A', { lifecycle_status: 'certified', current_status: 'archetype_verified',
      latest_event_lifecycle: 'certified', certificate_granted_at: now.toISOString() })], history }));
    expect(body.targets.items[0]).toMatchObject({ lifecycle: 'certified', supersession: { certificate_superseded: false } });
    expect(body.slo.checks.find((entry: any) => entry.id === 'certified_key_not_superseded_after_certificate')).toMatchObject({ ok: true });
    expect(body.slo.stop_conditions).not.toContain('certified_key_not_superseded_after_certificate');
  });

  test('fails closed when a certified target has no certificate grant timestamp', async () => {
    const body = await campaign(healthyResponses({ targets: [target('A', { lifecycle_status: 'certified', current_status: 'archetype_verified',
      latest_event_lifecycle: 'certified', certificate_granted_at: null })] }));
    const check = body.slo.checks.find((entry: any) => entry.id === 'certified_key_not_superseded_after_certificate');
    expect(body.targets.items[0]).toMatchObject({ lifecycle: 'certifying', supersession: {
      certificate_superseded: true, demoted_from: 'certified', reason: 'certificate_grant_timestamp_missing',
    } });
    expect(body.catalog.certified_unique_keys).toBe(0);
    expect(check).toMatchObject({ ok: false, evidence: { certified_keys: 1, demoted_keys: 1,
      violations: [{ key: 'A', reason: 'certificate_grant_timestamp_missing' }] } });
  });

  test('keeps the supersession check non-vacuous after demotion', async () => {
    const grantedAt = new Date(now.getTime() - 3_600_000).toISOString();
    const history = [{ key: 'A', execution_fingerprint: 'fp-A-old', event_type: 'superseded', created_at: now.toISOString(), schema_version_current: false }];
    const body = await campaign(healthyResponses({ targets: [target('A', { lifecycle_status: 'certified', current_status: 'archetype_verified',
      latest_event_lifecycle: 'certified', certificate_granted_at: grantedAt })], history }));
    expect(body.targets.items.some((item: any) => item.lifecycle === 'certified')).toBe(false);
    const check = body.slo.checks.find((entry: any) => entry.id === 'certified_key_not_superseded_after_certificate');
    expect(check).toMatchObject({ ok: false, evidence: { certified_keys: 1, demoted_keys: 1 } });
    expect(check.evidence.violations).toHaveLength(1);
  });

  test('does not demote a certified target that has no supersession at all', async () => {
    const body = await campaign(healthyResponses({ targets: [target('A', { lifecycle_status: 'certified', current_status: 'archetype_verified',
      latest_event_lifecycle: 'certified', certificate_granted_at: now.toISOString() })], history: [] }));
    expect(body.targets.items[0]).toMatchObject({ lifecycle: 'certified', supersession: { certificate_superseded: false } });
    expect(body.slo.checks.find((entry: any) => entry.id === 'certified_key_not_superseded_after_certificate')).toMatchObject({ ok: true });
  });

  test('keeps the history relevance filter keyed on the archetype key only', async () => {
    await campaign(healthyResponses());
    expect(queries[2]).toContain('AS schema_version_current');
    expect(queries[2]).toContain('AS fingerprint_in_current_catalog');
    expect(queries[2]).toContain('WHERE t.snapshot_id=? AND t.archetype_key=e.archetype_key\n        ) ORDER BY');
  });
});

describe('#1100 AC-9 completion claim gate', () => {
  test('counts an uncertified candidate-backed key without an external blocker as unresolved', async () => {
    const body = await campaign(healthyResponses({ targets: [target('unresolved', { candidate_supply: 1 })] }));
    expect(body.completion).toMatchObject({ claimable: false, reason: 'unresolved_candidate_backed_keys',
      candidate_backed_keys: 1, unresolved_keys: 1, unresolved_sample: ['unresolved'] });
  });

  test('retains a fully externally blocked candidate-backed key in the completion population', async () => {
    const body = await campaign(healthyResponses({ targets: [target('external', { candidate_supply: 1, blockers: ['firm_unavailable'] })] }));
    expect(body.completion).toMatchObject({ candidate_backed_keys: 1, externally_blocked_keys: 1,
      unresolved_keys: 0, unresolved_sample: [] });
  });

  test('fails closed when only one candidate-backed target for a key carries an external blocker', async () => {
    const body = await campaign(healthyResponses({ targets: [
      target('partial', { target_id: 'target-partial-blocked', candidate_supply: 1, blockers: ['firm_unavailable'] }),
      target('partial', { target_id: 'target-partial-unblocked', candidate_supply: 1 }),
    ] }));
    expect(body.completion).toMatchObject({ candidate_backed_keys: 1, externally_blocked_keys: 0,
      unresolved_keys: 1, unresolved_sample: ['partial'] });
  });

  test('allows a completion claim when every candidate-backed key is certified', async () => {
    const grantedAt = new Date(now.getTime() - 3_600_000).toISOString();
    const body = await campaign(healthyResponses({ targets: [
      target('certified-a', { candidate_supply: 1, lifecycle_status: 'certified', current_status: 'archetype_verified', latest_event_lifecycle: 'certified', certificate_granted_at: grantedAt }),
      target('certified-b', { candidate_supply: 1, lifecycle_status: 'certified', current_status: 'archetype_verified', latest_event_lifecycle: 'certified', certificate_granted_at: grantedAt }),
    ] }));
    expect(body.completion).toMatchObject({ claimable: true, reason: 'ok', candidate_backed_keys: 2,
      certified_candidate_backed_keys: 2, unresolved_keys: 0 });
  });

  test('rejects a vacuous completion claim when there are zero candidate-backed keys', async () => {
    const body = await campaign(healthyResponses({ targets: [target('zero-supply', { candidate_supply: 0 })] }));
    expect(body.completion).toMatchObject({ claimable: false, reason: 'no_candidate_backed_keys', candidate_backed_keys: 0 });
    expect(body.slo.checks.find((check: any) => check.id === 'completion_claim_evidence_non_vacuous')).toMatchObject({ ok: false });
  });

  test('does not let a supersession-demoted certificate certify completion', async () => {
    const grantedAt = new Date(now.getTime() - 3_600_000).toISOString();
    const history = [{ key: 'demoted', execution_fingerprint: 'fp-demoted-old', event_type: 'superseded', created_at: now.toISOString(), schema_version_current: false }];
    const body = await campaign(healthyResponses({ targets: [target('demoted', { candidate_supply: 1, lifecycle_status: 'certified',
      current_status: 'archetype_verified', latest_event_lifecycle: 'certified', certificate_granted_at: grantedAt })], history }));
    expect(body.completion).toMatchObject({ certified_candidate_backed_keys: 0, unresolved_keys: 1, unresolved_sample: ['demoted'] });
  });

  test('excludes zero-supply targets from candidate-backed completion entirely', async () => {
    const body = await campaign(healthyResponses({ targets: [
      target('zero-supply', { candidate_supply: 0, blockers: ['firm_unavailable'] }),
      target('backed', { candidate_supply: 1, blockers: ['firm_unavailable'] }),
    ] }));
    expect(body.completion).toMatchObject({ candidate_backed_keys: 1, externally_blocked_keys: 1, unresolved_keys: 0 });
  });

  test('flags an unknown blocker literal and never lets it excuse a candidate-backed key', async () => {
    const body = await campaign(healthyResponses({ targets: [target('unknown', { candidate_supply: 1, blockers: ['brand_new_blocker'] })] }));
    expect(body.completion).toMatchObject({ unknown_blockers: ['brand_new_blocker'], unresolved_keys: 1, unresolved_sample: ['unknown'] });
    expect(body.slo.checks.find((check: any) => check.id === 'completion_blocker_vocabulary_known')).toMatchObject({ ok: false });
  });

  // Pins BOTH live blocker vocabularies — the catalog producer's and the allocator plan's.
  // Probed read-only against ralph-live 2026-08-02: the catalog emits 5 literals and
  // evidence_velocity_target_blockers emits 6 entirely different ones. Classifying only the
  // catalog set would have fired completion_blocker_vocabulary_known as a false stop condition
  // on the very first production response.
  test('classifies every blocker literal both live producers emit', async () => {
    const catalogLiterals = ['firm_unavailable', 'roll', 'no_supply', 'no_edge_validated', 'enrollment_guard'];
    const persistedLiterals = ['candidate_supply', 'capacity', 'research_cap', 'lane_over_capacity', 'firm_legality', 'instrument_legality',
      'session_legality', 'roll_legality', 'stop_legality', 'enrollment_legality', 'edge_legality', 'zero_valid_candidate',
      'inherited_same_fingerprint', 'certified_exact', 'blocked_data', 'lane_ledger_divergence'];
    const body = await campaign(healthyResponses({
      targets: [target('vocab', { candidate_supply: 1, identity_unavailable: false, blockers: catalogLiterals })],
      persistedBlockers: [{ target_id: 'target-vocab', blockers: persistedLiterals }],
    }));
    expect(body.targets.items[0].blockers).toEqual(expect.arrayContaining([...catalogLiterals, ...persistedLiterals]));
    expect(body.completion.unknown_blockers).toEqual([]);
    expect(body.slo.checks.find((check: any) => check.id === 'completion_blocker_vocabulary_known')).toMatchObject({ ok: true });
    // Classified-as-known is not classified-as-external: only firm_unavailable excuses a key,
    // and here it does so because every candidate-backed target of the key carries it.
    expect(body.completion.external_blocker_allowlist).toEqual(['firm_unavailable']);
  });

  test('reconciles candidate-backed completion percentage to the certified candidate-backed numerator', async () => {
    const grantedAt = new Date(now.getTime() - 3_600_000).toISOString();
    const body = await campaign(healthyResponses({ targets: [
      target('certified', { candidate_supply: 1, lifecycle_status: 'certified', current_status: 'archetype_verified', latest_event_lifecycle: 'certified', certificate_granted_at: grantedAt }),
      target('unresolved', { candidate_supply: 1 }),
    ] }));
    expect(body.catalog).toMatchObject({ candidate_backed_keys: 2, candidate_backed_certified_keys: 1,
      candidate_backed_completion_percentage: 50 });
  });
});

// #1100: the #1097 gate was a hardcoded `ok:false` / `unavailable_by_dependency` placeholder,
// which made activation_readiness structurally unreachable. It now reads real evidence, fail-closed.
describe('#1097 remediation/canary gate reads real evidence and fails closed', () => {
  test('queries the canary actuator config and its latest rollout event', async () => {
    await campaign(remediationGreen());
    expect(queries[11]).toContain('FROM canary_rollout_config');
    expect(queries[12]).toContain('FROM canary_rollout_events');
    expect(queries[12]).toContain('DISTINCT ON (feature_name)');
  });

  test('passes only when the actuator is wired and a fresh receipt verifies canary-first deploy', async () => {
    const body = await campaign(remediationGreen());
    const check = body.slo.checks.find((entry: any) => entry.id === 'issue_1097_remediation_or_canary_required');
    expect(check.ok).toBe(true);
    expect(body.remediation).toMatchObject({ issue: 1097, available: true, reasons: [] });
    expect(body.remediation.actuator).toMatchObject({ wired: true, mode: 'observe', max_actions_per_run: 1 });
    expect(body.remediation.deploy_verification).toMatchObject({ present: true, ok: true, receipt_fresh: true, matching_checks: 1, evidence_result: 'pass' });
    expect(body.slo.stop_conditions).not.toContain('issue_1097_remediation_or_canary_required');
    expect(body.slo.alerts).not.toContain('issue_1097_remediation_or_canary_unavailable');
  });

  test('fails closed when the canary actuator config is absent', async () => {
    const body = await campaign(remediationGreen({ canaryConfig: [] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toContain('actuator_not_wired');
    expect(body.remediation.actuator).toMatchObject({ wired: false, mode: null });
    expect(body.slo.stop_conditions).toContain('issue_1097_remediation_or_canary_required');
  });

  test('fails closed when no reverse-check receipt exists', async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toEqual(['reverse_check_receipt_missing', 'canary_deploy_verification_missing']);
  });

  test('fails closed when the receipt is older than the 26h freshness ceiling', async () => {
    const stale = new Date(now.getTime() - 27 * 3_600_000).toISOString();
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: stale, status: 'ok', plan_id: 11, checks: [canaryCheck(true)], payload: {} }] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toContain('reverse_check_receipt_stale');
    expect(body.remediation.deploy_verification).toMatchObject({ present: true, ok: true, receipt_fresh: false });
  });

  test('fails closed when the receipt reports a failed canary deploy verification', async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: now.toISOString(), status: 'degraded', plan_id: 11, checks: [canaryCheck(false)], payload: {} }] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toContain('canary_deploy_verification_failed');
    expect(body.remediation.deploy_verification.evidence).toMatchObject({ result: 'fail' });
  });

  // Plumbing-correct-but-payload-broken: a receipt row exists and parses, yet carries no canary verdict.
  test.each([
    ['receipt with unrelated checks only', [{ id: 'allocator_planned_writes_equal_applied_writes', ok: true }]],
    ['receipt with an empty checks array', []],
    ['receipt whose checks column is unparseable text', '{not-json'],
    ['receipt whose checks column is a scalar', 42],
  ])('fails closed for a %s', async (_label, checks) => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: now.toISOString(), status: 'ok', plan_id: 11, checks, payload: {} }] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toContain('canary_deploy_verification_missing');
    expect(body.remediation.deploy_verification).toMatchObject({ present: false, ok: false, evidence: null });
  });

  test('accepts a JSON-encoded checks column from a text-typed receipt', async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: now.toISOString(), status: 'ok', plan_id: 11, checks: JSON.stringify([canaryCheck(true)]), payload: {} }] }));
    expect(body.remediation.available).toBe(true);
  });

  test.each(['slo_fail', 'rollback'])("fails closed while a feature's latest rollout event is %s", async (action) => {
    const body = await campaign(remediationGreen({ canaryEvents: [{ id: 42, event_hash: 'sha256:e', feature_name: 'exec-fidelity', action, from_phase: 'canary', to_phase: 'disabled', target_commit: 'abc1234', rollback_to_commit: 'def5678', created_at: now.toISOString() }] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toContain('canary_rollout_in_failed_state');
    expect(body.remediation.unresolved_rollouts).toMatchObject([{ feature_name: 'exec-fidelity', action, target_commit: 'abc1234', rollback_to_commit: 'def5678' }]);
  });

  // Per-feature latest, not globally-newest: a newer green event on ANOTHER feature must not
  // mask an unresolved rollback. The route's DISTINCT ON (feature_name) supplies one row per feature.
  test('does not let a newer event on another feature mask an unresolved rollback', async () => {
    const body = await campaign(remediationGreen({ canaryEvents: [
      { id: 51, feature_name: 'router-kill-switch', action: 'promote_stable', to_phase: 'stable', target_commit: 'aaa1111', rollback_to_commit: 'bbb2222', created_at: now.toISOString() },
      { id: 50, feature_name: 'exec-fidelity', action: 'rollback', from_phase: 'canary', to_phase: 'disabled', target_commit: 'ccc3333', rollback_to_commit: 'ddd4444', created_at: new Date(now.getTime() - 3_600_000).toISOString() },
    ] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toContain('canary_rollout_in_failed_state');
    expect(body.remediation.unresolved_rollouts).toHaveLength(1);
    expect(body.remediation.latest_events_by_feature).toHaveLength(2);
  });

  test('treats a successful promotion event as resolved, not a failure', async () => {
    const body = await campaign(remediationGreen({ canaryEvents: [{ id: 43, feature_name: 'exec-fidelity', action: 'promote_stable', from_phase: 'canary', to_phase: 'stable', target_commit: 'abc1234', rollback_to_commit: 'def5678', created_at: now.toISOString() }] }));
    expect(body.remediation.available).toBe(true);
    expect(body.remediation.reasons).toEqual([]);
    expect(body.remediation.unresolved_rollouts).toEqual([]);
  });

  // Cross-vendor review findings (PR #1140): each of these was a false-PASS path.
  test('rejects a bare ok:true check with no evidence payload', async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: now.toISOString(), status: 'ok', plan_id: 11,
      checks: [{ id: 'canary_expected_commit_and_canary_first_verified', blocking: true, ok: true }], payload: {} }] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toContain('canary_deploy_verification_failed');
    expect(body.remediation.deploy_verification).toMatchObject({ present: true, ok: false, evidence_result: null });
  });

  test('rejects a check whose evidence result is not a verified verdict', async () => {
    for (const evidence of [{ result: 'inconclusive' }, { result: 'fail' }, { result: 'not_applicable', reasons: ['deploy_evidence_load_failed'] }]) {
      const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: now.toISOString(), status: 'ok', plan_id: 11,
        checks: [{ id: 'canary_expected_commit_and_canary_first_verified', blocking: true, ok: true, evidence }], payload: {} }] }));
      expect(body.remediation.available).toBe(false);
      expect(body.remediation.reasons).toContain('canary_deploy_verification_failed');
    }
  });

  test("accepts the producer's not_applicable no-promotion verdict", async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: now.toISOString(), status: 'ok', plan_id: 11,
      checks: [{ id: 'canary_expected_commit_and_canary_first_verified', blocking: true, ok: true,
        evidence: { result: 'not_applicable', reasons: ['no_promoted_canary_rollout'] } }], payload: {} }] }));
    expect(body.remediation.available).toBe(true);
  });

  test('rejects a non-blocking check masquerading as the blocking canary verdict', async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: now.toISOString(), status: 'ok', plan_id: 11,
      checks: [canaryCheck(true, { blocking: false })], payload: {} }] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toContain('canary_deploy_verification_failed');
  });

  // Evidence is validated per ENTRY, not just on the first match — a green first duplicate
  // must not carry a contradictory second one through (cross-vendor review round 2).
  test.each([
    ['a failing duplicate', canaryCheck(false)],
    ['a duplicate with no evidence', { id: 'canary_expected_commit_and_canary_first_verified', blocking: true, ok: true }],
    ['a duplicate with an inconclusive verdict', canaryCheck(true, { evidence: { result: 'inconclusive' } })],
    ['a non-blocking duplicate', canaryCheck(true, { blocking: false })],
  ])('requires ALL duplicate canary entries to agree — rejects %s after a green first', async (_label, second) => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: now.toISOString(), status: 'ok', plan_id: 11,
      checks: [canaryCheck(true), second], payload: {} }] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toContain('canary_deploy_verification_failed');
    expect(body.remediation.deploy_verification.matching_checks).toBe(2);
  });

  test('accepts genuinely-agreeing duplicate entries', async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: now.toISOString(), status: 'ok', plan_id: 11,
      checks: [canaryCheck(true), canaryCheck(true)], payload: {} }] }));
    expect(body.remediation.available).toBe(true);
    expect(body.remediation.deploy_verification.matching_checks).toBe(2);
  });

  test('rejects a future-dated receipt beyond clock skew instead of treating it as fresh', async () => {
    const future = new Date(now.getTime() + 24 * 3_600_000).toISOString();
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: future, status: 'ok', plan_id: 11, checks: [canaryCheck(true)], payload: {} }] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toContain('reverse_check_receipt_stale');
  });

  test('still accepts a receipt inside the allowed clock-skew window', async () => {
    const skewed = new Date(now.getTime() + 60_000).toISOString();
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: skewed, status: 'ok', plan_id: 11, checks: [canaryCheck(true)], payload: {} }] }));
    expect(body.remediation.available).toBe(true);
  });

  // Property: across a cross-product of degenerate inputs, `available` is true ONLY when the
  // canonical green shape is present. Guards against a future edit re-opening a fail-open path.
  test('never reports available on any degenerate input shape', async () => {
    const receipts = [undefined, null, {}, { run_at: null }, { run_at: 'not-a-date', checks: [canaryCheck(true)] },
      { run_at: now.toISOString() }, { run_at: now.toISOString(), checks: null },
      { run_at: now.toISOString(), checks: {} }, { run_at: now.toISOString(), checks: [null] },
      { run_at: now.toISOString(), checks: [canaryCheck(true, { evidence: null })] },
      { run_at: now.toISOString(), checks: [canaryCheck(true, { evidence: [] })] },
      { run_at: now.toISOString(), checks: [canaryCheck(true, { ok: 'true' })] },
      { run_at: new Date(now.getTime() + 86_400_000).toISOString(), checks: [canaryCheck(true)] }];
    const configs = [undefined, null, {}, { mode: '' }, { mode: '   ' }, { mode: null }, { mode: 42 }];
    for (const receipt of receipts) {
      for (const config of configs) {
        const body = await campaign(remediationGreen({
          reverseCheck: receipt === undefined ? [] : [receipt], canaryConfig: config === undefined ? [] : [config],
        }));
        expect(body.remediation.available).toBe(false);
        expect(body.remediation.reasons.length).toBeGreaterThan(0);
      }
    }
  });

  // A 'pass' verdict must carry the producer's proof fields; a shape-only pass proves nothing.
  test.each([
    ['no feature_name', { result: 'pass', expected_commit: 'abc1234def', checks: [{ ok: true }] }],
    ['no expected_commit', { result: 'pass', feature_name: 'exec-fidelity', checks: [{ ok: true }] }],
    ['a non-commit-shaped expected_commit', { result: 'pass', feature_name: 'exec-fidelity', expected_commit: 'HEAD', checks: [{ ok: true }] }],
    ['no checks', { result: 'pass', feature_name: 'exec-fidelity', expected_commit: 'abc1234def' }],
    ['an empty checks list', { result: 'pass', feature_name: 'exec-fidelity', expected_commit: 'abc1234def', checks: [] }],
    ['nothing but a result', { result: 'pass' }],
  ])('rejects a pass verdict with %s', async (_label, evidence) => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: now.toISOString(), status: 'ok', plan_id: 11,
      checks: [canaryCheck(true, { evidence })], payload: {} }] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toContain('canary_deploy_verification_failed');
  });

  // An event we cannot classify must not read as resolved.
  test.each([
    ['an unknown action', { id: 60, feature_name: 'exec-fidelity', action: 'teleport', created_at: now.toISOString() }],
    ['a null action', { id: 61, feature_name: 'exec-fidelity', action: null, created_at: now.toISOString() }],
    ['no feature identity', { id: 62, feature_name: null, action: 'promote_stable', created_at: now.toISOString() }],
  ])('fails closed for a rollout event with %s', async (_label, event) => {
    const body = await campaign(remediationGreen({ canaryEvents: [event] }));
    expect(body.remediation.available).toBe(false);
    expect(body.remediation.reasons).toContain('canary_rollout_event_indeterminate');
    expect(body.remediation.indeterminate_events).toHaveLength(1);
  });

  test.each(['slo_pass', 'closure_ready', 'closure_blocked'])('treats the known non-failure action %s as resolved', async (action) => {
    const body = await campaign(remediationGreen({ canaryEvents: [{ id: 63, feature_name: 'exec-fidelity', action, created_at: now.toISOString() }] }));
    expect(body.remediation.available).toBe(true);
    expect(body.remediation.indeterminate_events).toEqual([]);
  });

  test('never emits the retired unavailable_by_dependency placeholder on any path', async () => {
    for (const rows of [remediationGreen(), remediationGreen({ canaryConfig: [], reverseCheck: [] }), healthyResponses()]) {
      const body = await campaign(rows);
      expect(JSON.stringify(body)).not.toContain('unavailable_by_dependency');
    }
  });

  // #1240: activation is a ten-stage registry, not one derived observe-only boolean.
  test('projects all ten activation stages with the armed contiguous prefix', async () => {
    const body = await campaign(healthyResponses());
    expect(body.activation_readiness.modes).toHaveLength(10);
    expect(body.activation_readiness.modes.map((mode: any) => mode.mode)).toEqual(ACTIVATION_STAGES);
    expect(body.activation_readiness).toMatchObject({ registry_complete: true, armed_stage: 2,
      armed_mode: 'controller_observe_only', out_of_order: [], unknown_modes: [] });
    expect(body.slo.stop_conditions).not.toContain('activation_stage_chain_contiguous');
  });

  test('blocks when a stage is armed above its prerequisite prefix', async () => {
    const body = await campaign(healthyResponses({ activationModes: activationModes(2, ['auto_merge_sim_canary_executor']) }));
    expect(body.activation_readiness).toMatchObject({ armed_stage: 2, out_of_order: ['auto_merge_sim_canary_executor'] });
    expect(body.slo.stop_conditions).toContain('activation_stage_chain_contiguous');
    expect(body.slo.alerts).toContain('activation_stage_armed_above_prerequisite');
    expect(body.overall).toBe('blocked');
  });

  test('never reports a partial or unknown-keyed registry as a complete all-off default', async () => {
    const partial = await campaign(healthyResponses({ activationModes: activationModes().slice(0, 4) }));
    expect(partial.activation_readiness.registry_complete).toBe(false);
    expect(partial.activation_readiness.armed_stage).toBe(0);
    expect(partial.activation_readiness.modes.filter((mode: any) => !mode.present)).toHaveLength(6);
    expect(partial.activation_readiness.modes.every((mode: any) => mode.present || mode.enabled === null)).toBe(true);

    const unknown = await campaign(healthyResponses({ activationModes: [...activationModes(), { mode: 'rogue_mode', stage: 11, enabled: true }] }));
    expect(unknown.activation_readiness).toMatchObject({ registry_complete: false, unknown_modes: ['rogue_mode'] });
  });

  test('surfaces the append-only transition receipts alongside the current state', async () => {
    const transition = { id: 5, mode: 'controller_bounded_write', previous_enabled: false, new_enabled: true,
      actor: 'jdrolls', reason: 'shadow gate met', rollback_procedure: 'disable controller_bounded_write',
      transitioned_at: now.toISOString(), rolled_back_from: null };
    const body = await campaign(healthyResponses({ activationModes: activationModes(3), activationTransitions: [transition] }));
    expect(body.activation_readiness.armed_stage).toBe(3);
    expect(body.activation_readiness.recent_transitions).toEqual([transition]);
  });

  test('blocks by default until an append-only reversibility drill receipt exists', async () => {
    const body = await campaign(healthyResponses());
    const check = body.slo.checks.find((entry: any) => entry.id === 'activation_reversibility_drill_proven');
    expect(check).toMatchObject({ blocking: true, ok: false, evidence: { reason: 'drill_never_run', present: false } });
    expect(body.slo.stop_conditions).toContain('activation_reversibility_drill_proven');
    expect(body.slo.alerts).toContain('activation_reversibility_unproven');
    expect(body.activation_readiness.ready).toBe(false);
  });

  test('accepts a fresh passed drill that proves at least the armed stage', async () => {
    // PostgreSQL bigint values arrive as strings through this route.
    const receipt = validDrillReceipt();
    const body = await campaign(healthyResponses({ activationDrill: [receipt] }));
    expect(body.slo.checks.find((entry: any) => entry.id === 'activation_reversibility_drill_proven')).toMatchObject({ ok: true,
      evidence: { reason: 'ok', proven_stage: 3, armed_stage: 2 } });
    expect(body.slo.alerts).not.toContain('activation_reversibility_unproven');
  });

  test.each([2, 30, 90, 91])('expires historical drill proof at 90 days, not 26 hours: %s days', async (days) => {
    setSystemTime(now);
    try {
      const receipt = validDrillReceipt();
      const shift = (value: string) => new Date(new Date(value).getTime() - days * 86_400_000).toISOString();
      for (const key of ['started_at', 'finished_at', 'enable_transitioned_at', 'rollback_transitioned_at'] as const)
        receipt[key] = shift(receipt[key]);
      receipt.canary_evidence.run_at = shift(receipt.canary_evidence.run_at);
      const body = await campaign(healthyResponses({ activationDrill: [receipt] }));
      expect(body.activation_readiness.drill).toMatchObject({ ok: days <= 90,
        reason: days <= 90 ? 'ok' : 'drill_receipt_stale' });
    } finally { setSystemTime(); }
  });

  test('rejects canaries outside the enable-to-rollback interval regardless of freshness', async () => {
    const receipt = validDrillReceipt();
    for (const run_at of [new Date(now.getTime() - 121_000).toISOString(),
      new Date(now.getTime() - 59_000).toISOString(), 'invalid']) {
      const body = await campaign(healthyResponses({ activationDrill: [{ ...receipt,
        canary_evidence: { ...receipt.canary_evidence, run_at } }] }));
      expect(body.activation_readiness.drill).toMatchObject({ ok: false, reason: 'drill_canary_execution_unproven' });
    }
  });

  test('fails closed for stale, unreverted, under-proven, and future drill receipts', async () => {
    const passed = validDrillReceipt({ enable_transition_id: 7, rollback_transition_id: 8, rollback_rolled_back_from: 7 });
    const stale = await campaign(healthyResponses({ activationDrill: [{ ...passed, finished_at: new Date(now.getTime() - 91 * 86_400_000).toISOString() }] }));
    expect(stale.slo.checks.find((entry: any) => entry.id === 'activation_reversibility_drill_proven')).toMatchObject({ ok: false, evidence: { reason: 'drill_receipt_stale' } });
    expect(stale.slo.stop_conditions).toContain('activation_reversibility_drill_proven');

    const unreverted = await campaign(healthyResponses({ activationDrill: [{ id: 2, outcome: 'failed_unreverted', drilled_stage: 3, finished_at: now.toISOString() }, passed] }));
    expect(unreverted.slo.checks.find((entry: any) => entry.id === 'activation_reversibility_drill_proven')).toMatchObject({ ok: false, evidence: { reason: 'drill_unreverted' } });

    const underProvenReceipt = validDrillReceipt({ drilled_mode: 'controller_observe_only', drilled_stage: 2,
      enable_transition_mode: 'controller_observe_only', rollback_transition_mode: 'controller_observe_only' });
    const underProven = await campaign(healthyResponses({ activationModes: activationModes(3), activationDrill: [underProvenReceipt] }));
    expect(underProven.slo.checks.find((entry: any) => entry.id === 'activation_reversibility_drill_proven')).toMatchObject({ ok: false, evidence: { reason: 'drill_proof_below_armed_stage' } });

    const future = await campaign(healthyResponses({ activationDrill: [{ ...passed, finished_at: new Date(now.getTime() + 10 * 60_000).toISOString() }] }));
    const futureCheck = future.slo.checks.find((entry: any) => entry.id === 'activation_reversibility_drill_proven');
    expect(futureCheck).toMatchObject({ ok: false, evidence: { reason: 'drill_finished_at_in_future' } });
    expect(futureCheck.evidence.reason).not.toBe('drill_receipt_stale');
  });

  test('requires the six successful capability-ledger claims from a passed drill receipt', async () => {
    const base = { ...validDrillReceipt(), steps: undefined };
    const legacy = await campaign(healthyResponses({ activationDrill: [base] }));
    const legacyCheck = legacy.slo.checks.find((entry: any) => entry.id === 'activation_reversibility_drill_proven');
    expect(legacyCheck).toMatchObject({ ok: false, evidence: { reason: 'drill_proof_missing_capability_steps' } });
    expect(legacyCheck.evidence.unproven_steps.length).toBeGreaterThan(0);
    expect(legacy.slo.stop_conditions).toContain('activation_reversibility_drill_proven');

    const empty = await campaign(healthyResponses({ activationDrill: [{ ...base, steps: [] }] }));
    expect(empty.slo.checks.find((entry: any) => entry.id === 'activation_reversibility_drill_proven'))
      .toMatchObject({ ok: false, evidence: { reason: 'drill_proof_missing_capability_steps' } });

    const failedRevocation = await campaign(healthyResponses({ activationDrill: [{ ...base, steps: drillSteps({ bounded_write_authority_revoked: false }) }] }));
    expect(failedRevocation.slo.checks.find((entry: any) => entry.id === 'activation_reversibility_drill_proven'))
      .toMatchObject({ ok: false, evidence: { reason: 'drill_proof_missing_capability_steps' } });

    const duplicatedStep = await campaign(healthyResponses({ activationDrill: [{ ...base, steps: [...drillSteps(), { id: 'bounded_write_authority_revoked', ok: true, reason: 'ok', evidence: {} }] }] }));
    expect(duplicatedStep.slo.checks.find((entry: any) => entry.id === 'activation_reversibility_drill_proven'))
      .toMatchObject({ ok: false, evidence: { reason: 'drill_proof_missing_capability_steps', unproven_steps: ['bounded_write_authority_revoked'] } });
  });

  test('rejects forged mode, transition, step-evidence, and canary claims at the read boundary', async () => {
    const modeStage = await campaign(healthyResponses({ activationDrill: [validDrillReceipt({ drilled_stage: 4 })] }));
    expect(modeStage.activation_readiness.drill).toMatchObject({ ok: false, reason: 'drill_mode_stage_mismatch' });

    const transition = await campaign(healthyResponses({ activationDrill: [validDrillReceipt({ rollback_rolled_back_from: '999' })] }));
    expect(transition.activation_readiness.drill).toMatchObject({ ok: false, reason: 'drill_receipt_missing_transition_link' });
    const historicalTransition = await campaign(healthyResponses({ activationDrill: [validDrillReceipt({
      enable_transitioned_at: new Date(now.getTime() - 86_400_000).toISOString(),
    })] }));
    expect(historicalTransition.activation_readiness.drill).toMatchObject({ ok: false, reason: 'drill_receipt_missing_transition_link' });

    const steps = drillSteps(); steps[0] = { ...steps[0], evidence: {} };
    const emptyEvidence = await campaign(healthyResponses({ activationDrill: [validDrillReceipt({ steps })] }));
    expect(emptyEvidence.activation_readiness.drill).toMatchObject({ ok: false, reason: 'drill_proof_missing_capability_steps' });

    const canary = await campaign(healthyResponses({ activationDrill: [validDrillReceipt({
      canary_evidence: { id: 42, run_at: now.toISOString(), status: 'healthy', checks: [canaryCheck(false)] },
    })] }));
    expect(canary.activation_readiness.drill).toMatchObject({ ok: false, reason: 'drill_canary_execution_unproven' });
  });

  test.each([
    ['a null enable link', { enable_transition_id: null, rollback_transition_id: 8 }],
    ['equal links', { enable_transition_id: 7, rollback_transition_id: 7 }],
    ['a zero link', { enable_transition_id: 0, rollback_transition_id: 8 }],
    ['a negative link', { enable_transition_id: -1, rollback_transition_id: 8 }],
    ['a non-numeric link', { enable_transition_id: 'abc', rollback_transition_id: 8 }],
  ])('blocks a passed receipt with %s', async (_label, links) => {
    const receipt = validDrillReceipt(links);
    const body = await campaign(healthyResponses({ activationDrill: [receipt] }));
    expect(body.slo.checks.find((entry: any) => entry.id === 'activation_reversibility_drill_proven'))
      .toMatchObject({ ok: false, evidence: { reason: 'drill_receipt_missing_transition_link', ...links } });
  });
});

// #1100: the reverse-check producer is an independent watchdog, so an absent receipt
// must be a named blocking condition rather than being misattributed to #1097 evidence.
describe('#1100 campaign reverse-check producer liveness', () => {
  const livenessCheck = (body: any) => body.slo.checks.find((check: any) => check.id === 'campaign_reverse_check_producer_fresh');

  test('passes for a fresh receipt with a non-empty checks array', async () => {
    const body = await campaign(remediationGreen());
    expect(livenessCheck(body)).toMatchObject({ blocking: true, ok: true, evidence: { reason: 'ok', check_count: 1 } });
    expect(body.slo.stop_conditions).not.toContain('campaign_reverse_check_producer_fresh');
    expect(body.slo.alerts).not.toContain('campaign_reverse_check_producer_silent');
  });

  // Fifth #1100 empty-input-set trap: a missing row is never proof the suite ran.
  test('blocks and alerts when no reverse-check receipt exists', async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [] }));
    expect(livenessCheck(body)).toMatchObject({ blocking: true, ok: false, evidence: { reason: 'receipt_missing' } });
    expect(body.slo.stop_conditions).toContain('campaign_reverse_check_producer_fresh');
    expect(body.slo.alerts).toContain('campaign_reverse_check_producer_silent');
  });

  test('blocks the live-prod regression shape after 12 days of reverse-check producer silence', async () => {
    setSystemTime(new Date('2026-08-04T06:46:00Z'));
    try {
      const body = await campaign(remediationGreen({ reverseCheck: [{ id: 8, receipt_hash: 'sha256:receipt',
        run_at: '2026-07-23T15:01:06.112Z', status: 'ok', plan_id: 11, checks: [canaryCheck(true)], payload: {} }] }));
      expect(livenessCheck(body)).toMatchObject({ blocking: true, ok: false, evidence: { reason: 'receipt_stale' } });
      expect(livenessCheck(body).evidence.age_hours).toBeCloseTo(279.8, 0);
      expect(body.slo.stop_conditions).toContain('campaign_reverse_check_producer_fresh');
      expect(body.slo.alerts).toContain('campaign_reverse_check_producer_silent');
    } finally {
      setSystemTime();
    }
  });

  test('blocks an unparseable receipt run_at', async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: 'not-a-date', status: 'ok', checks: [canaryCheck(true)] }] }));
    expect(livenessCheck(body)).toMatchObject({ blocking: true, ok: false, evidence: { reason: 'receipt_run_at_unparseable', age_hours: null } });
  });

  // A future-dated receipt must not be reported as merely "stale": ageIsFresh bounds both
  // directions, so the negative-age case gets its own reason instead of a misleading label.
  test('blocks a future-dated receipt run_at as corrupt rather than stale', async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: '2036-08-04T00:00:00Z', status: 'ok', checks: [canaryCheck(true)] }] }));
    const check = livenessCheck(body);
    expect(check).toMatchObject({ blocking: true, ok: false, evidence: { reason: 'receipt_run_at_in_future' } });
    expect(check.evidence.age_hours).toBeLessThan(0);
    expect(body.slo.stop_conditions).toContain('campaign_reverse_check_producer_fresh');
    expect(body.slo.alerts).toContain('campaign_reverse_check_producer_silent');
  });

  // Within DB/API clock skew a slightly future-dated receipt is a live run, not corruption.
  test('accepts a receipt dated inside the allowed clock skew', async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: new Date(now.getTime() + 120_000).toISOString(), status: 'ok', checks: [canaryCheck(true)] }] }));
    expect(livenessCheck(body)).toMatchObject({ ok: true, evidence: { reason: 'ok' } });
  });

  test('blocks a fresh receipt with an empty checks array', async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: now.toISOString(), status: 'ok', checks: [] }] }));
    expect(livenessCheck(body)).toMatchObject({ blocking: true, ok: false, evidence: { reason: 'receipt_checks_unreadable', check_count: 0 } });
  });

  test('blocks a fresh receipt with an unparseable string checks payload', async () => {
    const body = await campaign(remediationGreen({ reverseCheck: [{ id: 3, run_at: now.toISOString(), status: 'ok', checks: '{not-json' }] }));
    expect(livenessCheck(body)).toMatchObject({ blocking: true, ok: false, evidence: { reason: 'receipt_checks_unreadable', check_count: null } });
  });

  test('keeps a degraded reverse-check receipt live while preserving the run', async () => {
    const receipt = { id: 3, run_at: now.toISOString(), status: 'degraded', checks: [canaryCheck(false)] };
    const body = await campaign(remediationGreen({ reverseCheck: [receipt] }));
    expect(livenessCheck(body)).toMatchObject({ blocking: true, ok: true, evidence: { producer_status: 'degraded', reason: 'ok' } });
    expect(body.reverse_check).toMatchObject({ id: 3, status: 'degraded' });
  });

  test('exposes reverse_check_liveness with the same verdict as its SLO check', async () => {
    const body = await campaign(remediationGreen());
    const check = livenessCheck(body);
    expect(body.reverse_check_liveness).toMatchObject({ ok: check.ok, reason: check.evidence.reason });
  });
});
