import { expect, test } from 'bun:test';
import { evaluatePlan, evaluateShadowGate, resolveSessionDate, type PersistedPlan } from '../evidence_velocity_shadow_gate.ts';

const rth = new Set(['2026-07-15', '2026-07-16', '2026-07-17']);
const postFriday = '2026-07-18T00:00:00.000Z'; // Friday 20:00 ET

function plan(extra: Partial<PersistedPlan> = {}): PersistedPlan {
  return {
    id: 1, plan_hash: 'plan-1', mode: 'observe', input_as_of: postFriday, applied_at: null,
    body: {
      schema_version: 'evidence-velocity-plan/v2', freshness: { fresh: true, blockers: [] }, max_changes: 1,
      actions: [{ key: 'keep:1', disposition: 'keep', classification: 'healthy_accruing', live_strategy_id: 1, winner_id: 'seat-winner' }],
      summary: { keep: 1, repair: 0, replace_candidate: 0, release_certified: 0, blocked: 0 },
      target_allocations: [{ lanes: [{ winner_id: 'allocated-winner', sim_account_id: 'account-1', blocker: null }] }],
    },
    ...extra,
  };
}
function bodyOf(value: PersistedPlan): Record<string, any> { return value.body as Record<string, any>; }
function plansFor(inputs: string[]): PersistedPlan[] { return inputs.map((input_as_of, index) => plan({ id: index + 1, plan_hash: `plan-${index + 1}`, input_as_of })); }

test('#1099 resolves completed NY RTH sessions without local timezone dependence', () => {
  expect(resolveSessionDate(postFriday, rth)).toBe('2026-07-17');
  expect(resolveSessionDate('2026-07-19T00:00:00.000Z', rth)).toBe('2026-07-17'); // Saturday 20:00 ET
  expect(resolveSessionDate('2026-07-20T00:00:00.000Z', rth)).toBe('2026-07-17'); // Sunday 20:00 ET
  expect(resolveSessionDate('2026-07-17T14:13:00.000Z', rth)).toBe('2026-07-16'); // Friday 10:13 ET
  expect(resolveSessionDate(postFriday, new Set())).toBeNull();
});

test('#1099 accepts a fresh, well-formed observe plan', () => {
  const result = evaluatePlan(plan(), rth);
  expect(result).toMatchObject({ clean: true, session_date: '2026-07-17', violations: [] });
});

test('#1099 names degraded freshness producers', () => {
  const candidate = plan();
  bodyOf(candidate).freshness = { fresh: false, blockers: ['seat_evidence_stale', 'catalog_stale'] };
  expect(evaluatePlan(candidate, rth)).toMatchObject({ clean: false, violations: [
    'freshness_degraded', 'freshness_degraded:catalog_stale', 'freshness_degraded:seat_evidence_stale',
  ] });
});

test('#1099: bench-refresh guard degradation makes a shadow session unclean', () => {
  const candidate = plan();
  bodyOf(candidate).freshness = { fresh: false, blockers: ['bench_refresh_degraded'] };
  expect(evaluatePlan(candidate, rth)).toMatchObject({ clean: false, violations: [
    'freshness_degraded', 'freshness_degraded:bench_refresh_degraded',
  ] });
});

test('#1099 rejects a plan carrying lane ledger divergence without over-matching', () => {
  const divergent = plan();
  bodyOf(divergent).target_allocations[0].blockers = ['lane_ledger_divergence', 'lane_ledger_divergence', 1];
  expect(evaluatePlan(divergent, rth)).toMatchObject({ clean: false, violations: ['lane_ledger_divergence'] });
  expect(evaluatePlan(plan(), rth)).toMatchObject({ clean: true, violations: [] });
});

test('#1099 emits each proposed structural-invariant violation', () => {
  const cases: Array<[string, (candidate: PersistedPlan) => void]> = [
    ['change_cap_exceeded', (candidate) => {
      const body = bodyOf(candidate); body.max_changes = 0;
      body.actions[0] = { ...body.actions[0], disposition: 'release_certified' };
      body.summary = { keep: 0, repair: 0, replace_candidate: 0, release_certified: 1, blocked: 0 };
    }],
    ['duplicate_action_key:keep:1', (candidate) => {
      const body = bodyOf(candidate); body.actions.push({ ...body.actions[0], live_strategy_id: 2 }); body.summary.keep = 2;
    }],
    ['duplicate_seat_action:1', (candidate) => {
      const body = bodyOf(candidate); body.actions.push({ ...body.actions[0], key: 'keep:2' }); body.summary.keep = 2;
    }],
    ['summary_mismatch', (candidate) => { bodyOf(candidate).summary.keep = 99; }],
    ['lane_inconsistent', (candidate) => { bodyOf(candidate).target_allocations[0].lanes[0].blocker = 'capacity'; }],
    ['duplicate_allocated_winner:allocated-winner', (candidate) => {
      bodyOf(candidate).target_allocations[0].lanes.push({ winner_id: 'allocated-winner', sim_account_id: 'account-2', blocker: null });
    }],
    ['duplicate_allocated_account:account-1', (candidate) => {
      bodyOf(candidate).target_allocations[0].lanes.push({ winner_id: 'allocated-winner-2', sim_account_id: 'account-1', blocker: null });
    }],
    ['unknown_disposition:invented', (candidate) => { bodyOf(candidate).actions[0].disposition = 'invented'; }],
    ['unknown_classification:invented', (candidate) => { bodyOf(candidate).actions[0].classification = 'invented'; }],
    ['replacement_reuses_seat_winner', (candidate) => {
      const body = bodyOf(candidate); body.actions[0] = { ...body.actions[0], disposition: 'replace_candidate', candidate_winner_id: 'seat-winner' };
      body.summary = { keep: 0, repair: 0, replace_candidate: 1, release_certified: 0, blocked: 0 };
    }],
  ];
  for (const [violation, mutate] of cases) {
    const candidate = structuredClone(plan()); mutate(candidate);
    expect(evaluatePlan(candidate, rth).violations).toContain(violation);
  }
});

test('#1099 counts clean completed sessions, not plan rows', () => {
  // 18:00 ET on each of three consecutive completed sessions — past the 16:15 settle margin.
  const distinct = plansFor(['2026-07-15T22:00:00.000Z', '2026-07-16T22:00:00.000Z', '2026-07-17T22:00:00.000Z']);
  const distinctVerdict = evaluateShadowGate(distinct, rth, postFriday);
  expect(distinctVerdict).toMatchObject({ gate_met: true, clean_sessions: ['2026-07-15', '2026-07-16', '2026-07-17'], blockers: [] });

  const sameSession = plansFor([postFriday, '2026-07-19T00:00:00.000Z', '2026-07-20T00:00:00.000Z']);
  const sameVerdict = evaluateShadowGate(sameSession, rth, postFriday);
  expect(sameVerdict).toMatchObject({ gate_met: false, clean_sessions: ['2026-07-17'] });
  expect(sameVerdict.blockers).toContain('insufficient_clean_sessions:1/3');
});

test('#1099 never counts bounded-write or applied plans clean', () => {
  expect(evaluatePlan(plan({ mode: 'bounded_write' }), rth)).toMatchObject({ clean: false, violations: ['mode_not_observe'] });
  expect(evaluatePlan(plan({ applied_at: '2026-07-18T01:00:00.000Z' }), rth)).toMatchObject({ clean: false, violations: ['plan_applied'] });
});

test('#1099 serializes identical evaluations byte-for-byte', () => {
  const input = plansFor([postFriday, '2026-07-19T00:00:00.000Z']);
  expect(JSON.stringify(evaluateShadowGate(input, rth, postFriday))).toBe(JSON.stringify(evaluateShadowGate(input, rth, postFriday)));
});
