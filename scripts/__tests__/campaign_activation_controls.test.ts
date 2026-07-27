import { describe, expect, test } from 'bun:test';
import {
  CAMPAIGN_ACTIVATION_MODES, PLANNER_MODE_ACTIVATION, activationStateMap, armedStage, assertActivationEnabled,
  assertKnownActivationMode, assertPlannerModeActivated, evaluateActivationTransition, type ActivationState,
} from '../campaign_activation_controls.ts';

function states(enabled: readonly string[] = ['catalog_report_only', 'controller_observe_only']): ActivationState[] {
  const armed = new Set(enabled);
  return CAMPAIGN_ACTIVATION_MODES.map((entry) => ({
    mode: entry.mode, enabled: armed.has(entry.mode), updated_at: null, updated_by: null, rollback_procedure: null,
  }));
}

describe('#1240 campaign activation controls', () => {
  test('defines all ten contiguous stages with the exact prerequisite chain', () => {
    expect(CAMPAIGN_ACTIVATION_MODES).toHaveLength(10);
    expect(CAMPAIGN_ACTIVATION_MODES.map((entry) => entry.stage)).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10]);
    expect(new Set(CAMPAIGN_ACTIVATION_MODES.map((entry) => entry.stage)).size).toBe(10);
    expect(CAMPAIGN_ACTIVATION_MODES.map((entry) => entry.requires)).toEqual([
      null, ...CAMPAIGN_ACTIVATION_MODES.slice(0, -1).map((entry) => entry.mode),
    ]);
  });

  test('maps every planner write scope to its controller activation stage', () => {
    expect(PLANNER_MODE_ACTIVATION).toEqual({
      observe: 'controller_observe_only', bounded_write: 'controller_bounded_write', campaign: 'controller_full_campaign',
    });
  });

  test('rejects partial and unknown registries rather than treating them as healthy defaults', () => {
    expect(() => activationStateMap(states().slice(1))).toThrow('missing activation mode catalog_report_only');
    expect(() => activationStateMap([
      ...states(), { mode: 'not_a_mode' as any, enabled: false, updated_at: null, updated_by: null, rollback_procedure: null },
    ])).toThrow('unknown activation mode not_a_mode');
  });

  test('refuses enable while a lower stage is disabled', () => {
    const result = evaluateActivationTransition(states(['catalog_report_only']), 'controller_bounded_write', true);
    expect(result).toEqual({ mode: 'controller_bounded_write', allowed: false, changed: true,
      blockers: ['prerequisite_stage_disabled:controller_observe_only'] });
  });

  test('refuses disable while a higher stage remains enabled', () => {
    const result = evaluateActivationTransition(states([
      'catalog_report_only', 'controller_observe_only', 'controller_bounded_write',
    ]), 'controller_observe_only', false);
    expect(result).toEqual({ mode: 'controller_observe_only', allowed: false, changed: true,
      blockers: ['dependent_stage_enabled:controller_bounded_write'] });
  });

  test('reports idempotent transitions as allowed no-ops', () => {
    expect(evaluateActivationTransition(states(), 'controller_observe_only', true)).toEqual({
      mode: 'controller_observe_only', allowed: true, changed: false, blockers: [],
    });
  });

  test('asserts enabled activation modes and explains disabled ones', () => {
    expect(() => assertActivationEnabled(states(), 'controller_bounded_write')).toThrow(
      'activation mode controller_bounded_write is disabled; enable it via scripts/campaign_activation_controls.ts enable',
    );
    expect(() => assertActivationEnabled(states(), 'controller_observe_only')).not.toThrow();
  });

  test('gates planner modes through their controller activation modes', () => {
    expect(() => assertPlannerModeActivated(states(), 'campaign')).toThrow(
      'activation mode controller_full_campaign is disabled',
    );
    expect(() => assertPlannerModeActivated(states([
      'catalog_report_only', 'controller_observe_only', 'controller_bounded_write', 'controller_full_campaign',
    ]), 'campaign')).not.toThrow();
  });

  test('rejects unknown activation keys', () => {
    expect(() => assertKnownActivationMode('unknown_mode')).toThrow('unknown activation mode unknown_mode');
  });
});

test('armedStage reports the contiguous enabled prefix, never the highest enabled stage', () => {
  const map = new Map(CAMPAIGN_ACTIVATION_MODES.map((entry) => [entry.mode, entry.stage <= 2] as const));
  expect(armedStage(map)).toBe(2);
  // A stage armed above a disabled prerequisite must not advertise its own stage.
  map.set('auto_merge_sim_canary_executor', true);
  expect(armedStage(map)).toBe(2);
  expect(armedStage(new Map(CAMPAIGN_ACTIVATION_MODES.map((entry) => [entry.mode, false] as const)))).toBe(0);
  expect(armedStage(new Map(CAMPAIGN_ACTIVATION_MODES.map((entry) => [entry.mode, true] as const)))).toBe(10);
});
