import { describe, expect, test } from 'bun:test';
import { CAMPAIGN_ACTIVATION_MODES, type ActivationState } from '../campaign_activation_controls.ts';
import {
  drillOutcome, evaluateArmed, evaluateBaseline, evaluateCanaryBlastRadius, evaluateRollback, type DrillStep,
} from '../campaign_activation_drill.ts';

function states(enabled: readonly string[] = ['catalog_report_only', 'controller_observe_only']): ActivationState[] {
  const armed = new Set(enabled);
  return CAMPAIGN_ACTIVATION_MODES.map((entry) => ({
    mode: entry.mode, enabled: armed.has(entry.mode), updated_at: null, updated_by: null, rollback_procedure: null,
  }));
}
const enableReceipt = { transition_id: 10, previous_enabled: false, new_enabled: true, changed: true };
// The PERSISTED campaign_activation_transitions row. set_campaign_activation_mode's
// receipt is deliberately NOT this shape — see the receipt-vs-row test below.
const rollbackRow = { id: 11, mode: 'controller_bounded_write', previous_enabled: true, new_enabled: false, rolled_back_from: 10 };
// Exactly what set_campaign_activation_mode RETURNS TABLE(...) emits for the rollback call.
const rollbackReceiptShape = { transition_id: 11, mode: 'controller_bounded_write', previous_enabled: true, new_enabled: false, changed: true };
const allOk: DrillStep[] = [
  { id: 'observe_only_baseline', ok: true, reason: 'ok', evidence: {} },
  { id: 'bounded_write_armed', ok: true, reason: 'ok', evidence: {} },
  { id: 'canary_blast_radius_verified', ok: true, reason: 'ok', evidence: {} },
  { id: 'rolled_back_to_baseline', ok: true, reason: 'ok', evidence: {} },
];

describe('#1100 campaign activation drill proof', () => {
  test('accepts only a disabled immediate-next stage as its observe-only baseline', () => {
    expect(evaluateBaseline(states(), 'controller_bounded_write')).toMatchObject({ ok: true, reason: 'ok' });
    expect(evaluateBaseline(states(['catalog_report_only', 'controller_observe_only', 'controller_bounded_write']), 'controller_bounded_write'))
      .toMatchObject({ ok: false, reason: 'drilled_mode_already_enabled' });
    expect(evaluateBaseline(states(['catalog_report_only']), 'controller_bounded_write'))
      .toMatchObject({ ok: false, reason: 'armed_stage_not_immediately_below_drilled_stage' });
    expect(evaluateBaseline(states().slice(1), 'controller_bounded_write')).toMatchObject({ ok: false, reason: 'registry_incomplete' });
  });

  test('requires an actual well-formed enable receipt and a stage advance', () => {
    const baseline = states(); const armed = states(['catalog_report_only', 'controller_observe_only', 'controller_bounded_write']);
    expect(evaluateArmed(baseline, armed, 'controller_bounded_write', { ...enableReceipt, changed: false }))
      .toMatchObject({ ok: false, reason: 'transition_not_recorded' });
    expect(evaluateArmed(baseline, armed, 'controller_bounded_write', { changed: true, previous_enabled: false, new_enabled: true }))
      .toMatchObject({ ok: false, reason: 'transition_receipt_malformed' });
    expect(evaluateArmed(baseline, baseline, 'controller_bounded_write', enableReceipt))
      .toMatchObject({ ok: false, reason: 'armed_stage_did_not_advance' });
    expect(evaluateArmed(baseline, armed, 'controller_bounded_write', enableReceipt)).toMatchObject({ ok: true, reason: 'ok' });
  });

  test('limits the canary to exactly the drilled mode and one transition', () => {
    const baseline = states(); const armed = states(['catalog_report_only', 'controller_observe_only', 'controller_bounded_write']);
    expect(evaluateCanaryBlastRadius(baseline, [...armed.map((row) => row.mode === 'controller_full_campaign' ? { ...row, enabled: true } : row)], 'controller_bounded_write', 1))
      .toMatchObject({ ok: false, reason: 'unexpected_modes_changed', evidence: { changed_modes: ['controller_bounded_write', 'controller_full_campaign'] } });
    expect(evaluateCanaryBlastRadius(baseline, states(['catalog_report_only', 'controller_observe_only', 'controller_full_campaign']), 'controller_bounded_write', 1))
      .toMatchObject({ ok: false, reason: 'drilled_mode_unchanged' });
    for (const delta of [0, 2]) expect(evaluateCanaryBlastRadius(baseline, armed, 'controller_bounded_write', delta))
      .toMatchObject({ ok: false, reason: 'unexpected_transition_count', evidence: { transition_delta: delta } });
    expect(evaluateCanaryBlastRadius(baseline, armed, 'controller_bounded_write', 1)).toMatchObject({ ok: true, reason: 'ok' });
  });

  test('requires a linked persisted rollback row and restores every registry mode', () => {
    const baseline = states(); const restored = states();
    expect(evaluateRollback(baseline, restored, null, 10)).toMatchObject({ ok: false, reason: 'rollback_transition_missing' });
    expect(evaluateRollback(baseline, restored, rollbackRow, null)).toMatchObject({ ok: false, reason: 'rollback_not_linked_to_enable' });
    expect(evaluateRollback(baseline, restored, { ...rollbackRow, rolled_back_from: 9 }, 10))
      .toMatchObject({ ok: false, reason: 'rollback_not_linked_to_enable' });
    expect(evaluateRollback(baseline, restored, { ...rollbackRow, previous_enabled: false }, 10))
      .toMatchObject({ ok: false, reason: 'rollback_transition_malformed' });
    const changedOther = restored.map((row) => row.mode === 'full_automatic_rollout' ? { ...row, enabled: true } : row);
    expect(evaluateRollback(baseline, changedOther, rollbackRow, 10))
      .toMatchObject({ ok: false, reason: 'state_not_restored', evidence: { unrestored_modes: ['full_automatic_rollout'] } });
    expect(evaluateRollback(baseline, restored, rollbackRow, 10)).toMatchObject({ ok: true, reason: 'ok', evidence: { unrestored_modes: [] } });
  });

  // The 2026-08-05 production drill failed here: the step asserted `rolled_back_from`
  // against set_campaign_activation_mode's receipt, which never carries that column, so
  // the drill could not pass for any input. Pin the receipt shape as REJECTED so a future
  // refactor cannot quietly point the proof back at the wrong object.
  test('rejects the set_campaign_activation_mode receipt shape as rollback evidence', () => {
    expect(rollbackReceiptShape).not.toHaveProperty('rolled_back_from');
    expect(evaluateRollback(states(), states(), rollbackReceiptShape, 10))
      .toMatchObject({ ok: false, reason: 'rollback_not_linked_to_enable' });
  });

  test('only passes a complete successful, reverted ledger', () => {
    expect(drillOutcome(allOk, true)).toEqual({ outcome: 'passed', failure_reason: null });
    expect(drillOutcome([], true)).toEqual({ outcome: 'failed', failure_reason: 'incomplete_step_ledger' });
    expect(drillOutcome([...allOk, allOk[0]], true)).toEqual({ outcome: 'failed', failure_reason: 'incomplete_step_ledger' });
    expect(drillOutcome([{ ...allOk[0], ok: false, reason: 'registry_incomplete' }, ...allOk.slice(1)], false))
      .toEqual({ outcome: 'failed_unreverted', failure_reason: 'unreverted:observe_only_baseline:registry_incomplete' });
  });
});
