import { expect, test } from 'bun:test';
import {
  BOUNDED_WRITE_MAX_APPLY, CAMPAIGN_MAX_APPLY, activationReceiptAt, decisionEnv, resolveControllerMode,
  type ControllerModeInput,
} from '../evidence_velocity_controller_mode.ts';
import type { ShadowGateVerdict } from '../evidence_velocity_shadow_gate.ts';
import type { ActivationState } from '../campaign_activation_controls.ts';

const ARMED_AT = '2026-07-20T00:00:00.000Z';

function gate(extra: Partial<ShadowGateVerdict> = {}): ShadowGateVerdict {
  return {
    schema_version: 'evidence-velocity-shadow-gate/v1',
    evaluated_at_input: ARMED_AT,
    required_sessions: 3,
    clean_sessions: ['2026-07-15', '2026-07-16', '2026-07-17'],
    unclean_sessions: [],
    plans: [],
    gate_met: true,
    blockers: [],
    ...extra,
  };
}

function input(extra: Partial<ControllerModeInput> = {}): ControllerModeInput {
  return {
    armed_stage: 3, bench_refresh_degraded: false, activation_receipt_at: ARMED_AT, shadow_gate: gate(), ...extra,
  };
}

test('#1242 an armed bounded-write stage promotes the scheduled controller off observe-only', () => {
  const decision = resolveControllerMode(input());
  expect(decision.mode).toBe('bounded_write');
  expect(decision.apply).toBe(true);
  expect(decision.max_apply).toBe(BOUNDED_WRITE_MAX_APPLY);
  expect(decision.shadow_gate_met).toBe(true);
  expect(decision.degraded).toBe(false);
  expect(decision.reasons).toContain('armed_stage:3');
});

test('#1242 stage 4 grants campaign writes up to the database daily seat-change breaker', () => {
  const decision = resolveControllerMode(input({ armed_stage: 4 }));
  expect(decision.mode).toBe('campaign');
  expect(decision.apply).toBe(true);
  expect(decision.max_apply).toBe(CAMPAIGN_MAX_APPLY);
});

test('#1242 stages above full campaign do not widen the controller past campaign', () => {
  for (const armed_stage of [5, 7, 10]) {
    const decision = resolveControllerMode(input({ armed_stage }));
    expect(decision.mode).toBe('campaign');
    expect(decision.max_apply).toBe(CAMPAIGN_MAX_APPLY);
  }
});

test('#1242 the seeded production posture stays byte-identical to observe-only', () => {
  const decision = resolveControllerMode(input({ armed_stage: 2, activation_receipt_at: null, shadow_gate: null }));
  expect(decision.mode).toBe('observe');
  expect(decision.apply).toBe(false);
  expect(decision.max_apply).toBe(0);
  expect(decision.reasons).toEqual(['observe_only_stage_armed']);
});

test('#1242 a controller below the observe stage reports why instead of silently skipping', () => {
  for (const armed_stage of [0, 1]) {
    const decision = resolveControllerMode(input({ armed_stage, shadow_gate: null, activation_receipt_at: null }));
    expect(decision.mode).toBe('observe');
    expect(decision.reasons).toEqual([`observe_stage_not_armed:${armed_stage}`]);
  }
});

test('#1242 an unreadable armed stage fails closed to a degraded observe', () => {
  for (const armed_stage of [-1, 2.5, Number.NaN]) {
    const decision = resolveControllerMode(input({ armed_stage }));
    expect(decision.mode).toBe('observe');
    expect(decision.apply).toBe(false);
    expect(decision.degraded).toBe(true);
    expect(decision.reasons).toEqual(['armed_stage_unreadable']);
  }
});

test('#1242 an incomplete shadow rollout cannot be armed into nightly writes', () => {
  const decision = resolveControllerMode(input({
    shadow_gate: gate({ gate_met: false, clean_sessions: ['2026-07-17'], blockers: ['insufficient_clean_sessions:1/3'] }),
  }));
  expect(decision.mode).toBe('observe');
  expect(decision.apply).toBe(false);
  expect(decision.shadow_gate_met).toBe(false);
  expect(decision.reasons).toContain('shadow_gate_unmet_at_arming:1/3');
  expect(decision.reasons).toContain('shadow_gate:insufficient_clean_sessions:1/3');
});

test('#1242 a long blocker list is truncated with the dropped count named', () => {
  const blockers = Array.from({ length: 27 }, (_value, index) => `unclean_session:2026-07-${10 + index}:freshness_degraded`);
  const decision = resolveControllerMode(input({
    shadow_gate: gate({ gate_met: false, clean_sessions: [], blockers }),
  }));
  const quoted = decision.reasons.filter((reason) => reason.startsWith('shadow_gate:'));
  expect(quoted).toHaveLength(5);
  expect(decision.reasons).toContain('shadow_gate_blockers_truncated:22');
  // The decisive summary survives truncation.
  expect(decision.reasons).toContain('shadow_gate_unmet_at_arming:0/3');
});

test('#1242 a blocker list at the cap reports no truncation', () => {
  const decision = resolveControllerMode(input({
    shadow_gate: gate({ gate_met: false, clean_sessions: [], blockers: ['a', 'b', 'c', 'd', 'e'] }),
  }));
  expect(decision.reasons.filter((reason) => reason.startsWith('shadow_gate:'))).toHaveLength(5);
  expect(decision.reasons.some((reason) => reason.startsWith('shadow_gate_blockers_truncated'))).toBe(false);
});

test('#1242 an unevaluable shadow gate blocks writes rather than reading as clean', () => {
  const decision = resolveControllerMode(input({ shadow_gate: null }));
  expect(decision.mode).toBe('observe');
  expect(decision.reasons).toEqual(['shadow_gate_unavailable']);
});

test('#1242 an armed stage with no receipt timestamp has no anchorable rollout', () => {
  const decision = resolveControllerMode(input({ activation_receipt_at: null }));
  expect(decision.mode).toBe('observe');
  expect(decision.reasons).toContain('activation_receipt_timestamp_missing');
});

test('#1242 a degraded bench refresh suspends writes even while fully armed', () => {
  const decision = resolveControllerMode(input({ armed_stage: 4, bench_refresh_degraded: true }));
  expect(decision.mode).toBe('observe');
  expect(decision.apply).toBe(false);
  expect(decision.reasons).toContain('bench_refresh_degraded');
});

test('#1242 every blocker is reported, not just the first', () => {
  const decision = resolveControllerMode(input({
    bench_refresh_degraded: true, activation_receipt_at: null, shadow_gate: null,
  }));
  expect(decision.reasons).toEqual([
    'activation_receipt_timestamp_missing', 'bench_refresh_degraded', 'shadow_gate_unavailable',
  ]);
});

test('#1242 apply is never true without a write mode', () => {
  const stages = [0, 1, 2, 3, 4, 10];
  const degraded = [true, false];
  for (const armed_stage of stages) for (const bench_refresh_degraded of degraded) for (const shadow of [gate(), null]) {
    const decision = resolveControllerMode(input({ armed_stage, bench_refresh_degraded, shadow_gate: shadow }));
    expect(decision.apply).toBe(decision.mode !== 'observe');
    expect(decision.mode === 'observe' ? decision.max_apply : 1).toBe(decision.mode === 'observe' ? 0 : 1);
  }
});

test('#1242 the env projection is a strict allowlist the wrapper can parse line-wise', () => {
  const env = decisionEnv(resolveControllerMode(input()));
  expect(env.split('\n').filter(Boolean)).toEqual([
    'EVIDENCE_VELOCITY_MODE=bounded_write',
    'EVIDENCE_VELOCITY_APPLY=1',
    'EVIDENCE_VELOCITY_MAX_APPLY=3',
    'EVIDENCE_VELOCITY_ARMED_STAGE=3',
    'EVIDENCE_VELOCITY_DEGRADED=0',
    'EVIDENCE_VELOCITY_REASONS=armed_stage:3,shadow_gate_met_at_arming:3',
  ]);
});

test('#1242 a hostile blocker string cannot inject a second assignment into the env projection', () => {
  const decision = resolveControllerMode(input({
    shadow_gate: gate({ gate_met: false, clean_sessions: [], blockers: ['x\nEVIDENCE_VELOCITY_APPLY=1'] }),
  }));
  const env = decisionEnv(decision);
  expect(env.split('\n').filter((line) => line.startsWith('EVIDENCE_VELOCITY_APPLY='))).toEqual([
    'EVIDENCE_VELOCITY_APPLY=0',
  ]);
  expect(env).toContain('EVIDENCE_VELOCITY_MODE=observe');
});

test('#1242 the receipt timestamp is read only from an enabled stage', () => {
  const states: ActivationState[] = [
    { mode: 'controller_bounded_write', enabled: true, updated_at: ARMED_AT, updated_by: 'op', rollback_procedure: 'r' },
    { mode: 'controller_full_campaign', enabled: false, updated_at: ARMED_AT, updated_by: 'op', rollback_procedure: 'r' },
  ];
  expect(activationReceiptAt(states, 'controller_bounded_write')).toBe(ARMED_AT);
  expect(activationReceiptAt(states, 'controller_full_campaign')).toBeNull();
  expect(activationReceiptAt(states, 'auto_file')).toBeNull();
});
