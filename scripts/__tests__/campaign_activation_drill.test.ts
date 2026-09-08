import { describe, expect, test } from 'bun:test';
import { CAMPAIGN_ACTIVATION_MODES, activationEvidenceGaps, type ActivationState } from '../campaign_activation_controls.ts';
import {
  activationStatesMatch, backfillAbortedSteps, drillOutcome, evaluateArmed, evaluateAuthorityGranted, evaluateAuthorityRevoked, evaluateBaseline,
  evaluateCanaryBlastRadius, evaluateRollback, expectedRefusalMessage, probeActivationCapability, type DrillStep,
  assertWarningPageDelivered, pageBeforePersistingReceipt, validateActualCanaryEvidence, waitForIndependentCanary,
  setActivationMode,
} from '../campaign_activation_drill.ts';

function states(enabled: readonly string[] = ['catalog_report_only', 'controller_observe_only']): ActivationState[] {
  const armed = new Set(enabled);
  return CAMPAIGN_ACTIVATION_MODES.map((entry) => ({
    mode: entry.mode, enabled: armed.has(entry.mode), updated_at: null, updated_by: null, rollback_procedure: null,
  }));
}
const enableReceipt = { transition_id: 10, previous_enabled: false, new_enabled: true, changed: true };

describe('drill transitions preserve the activation evidence contract', () => {
  function fixture(enabled = false, unhealthy = false, brokenReads = false) {
    const before = states(enabled ? ['catalog_report_only', 'controller_observe_only', 'controller_bounded_write'] : undefined);
    const written: unknown[][] = [];
    const sql = (async (parts: TemplateStringsArray, ...values: unknown[]) => {
      const query = parts.join('?');
      if (query.includes('FROM campaign_activation_modes')) return before;
      if (query.includes('FROM evidence_velocity_campaign_reverse_check_results')) {
        if (brokenReads) throw new Error('receipt source unavailable');
        return [{ id: 42, run_at: new Date().toISOString(), status: unhealthy ? 'degraded' : 'healthy',
          checks: [{ id: 'capacity', blocking: true, ok: !unhealthy }] }];
      }
      if (query.includes('FROM evidence_velocity_plans')) {
        if (brokenReads) throw new Error('plan source unavailable');
        return [];
      }
      if (query.includes('set_campaign_activation_mode')) {
        written.push(values);
        return [{ ...enableReceipt, mode: 'controller_bounded_write', previous_enabled: enabled, new_enabled: !enabled }];
      }
      throw new Error(`unexpected query: ${query}`);
    }) as any;
    sql.json = (value: unknown) => value;
    return { sql, before, written };
  }

  test('records fresh complete evidence plus the session nonce for arm and rollback', async () => {
    for (const enabled of [false, true]) {
      const { sql, before, written } = fixture(enabled);
      await setActivationMode(sql, 'controller_bounded_write', !enabled, 'operator', 'drill', 'revoke',
        { drill: true, drill_session_token: 'server-nonce', states_before: [], slo_snapshot: { forged: true } }, enabled ? 10 : null);
      const evidence = written[0][5] as any;
      expect(activationEvidenceGaps(evidence)).toEqual([]);
      expect(evidence.states_before).toEqual(before);
      expect(evidence.slo_snapshot.receipt_id).toBe(42);
      expect(evidence.drill_session_token).toBe('server-nonce');
      expect(written[0][6]).toBe(enabled ? 10 : null);
    }
  });

  test('refuses to arm the drill on degraded SLO evidence', async () => {
    const { sql, written } = fixture(false, true);
    await expect(setActivationMode(sql, 'controller_bounded_write', true, 'operator', 'drill', 'revoke',
      { drill_session_token: 'server-nonce' }, null)).rejects.toThrow('activation arm refused');
    expect(written).toHaveLength(0);
  });

  test('rollback remains possible when receipt and plan evidence reads fail', async () => {
    const { sql, written } = fixture(true, false, true);
    await setActivationMode(sql, 'controller_bounded_write', false, 'operator', 'rollback', 'restore',
      { drill_session_token: 'server-nonce' }, 10);
    const evidence = written[0][5] as any;
    expect(activationEvidenceGaps(evidence)).toEqual([]);
    expect(evidence.slo_snapshot).toMatchObject({ available: false, reason: 'reverse_check_receipt_read_failed' });
    expect(evidence.campaign_health).toBeNull();
  });
});
// The PERSISTED campaign_activation_transitions row. set_campaign_activation_mode's
// receipt is deliberately NOT this shape — see the receipt-vs-row test below.
const rollbackRow = { id: 11, mode: 'controller_bounded_write', previous_enabled: true, new_enabled: false, rolled_back_from: 10 };
// Exactly what set_campaign_activation_mode RETURNS TABLE(...) emits for the rollback call.
const rollbackReceiptShape = { transition_id: 11, mode: 'controller_bounded_write', previous_enabled: true, new_enabled: false, changed: true };
const higherRefused = { granted: false, error: expectedRefusalMessage('controller_full_campaign') };
const actualCanary = { ok: true, reason: 'ok', evidence: { reverse_check_id: 42 } };
const allOk: DrillStep[] = [
  { id: 'observe_only_baseline', ok: true, reason: 'ok', evidence: {} },
  { id: 'bounded_write_armed', ok: true, reason: 'ok', evidence: {} },
  { id: 'bounded_write_authority_granted', ok: true, reason: 'ok', evidence: {} },
  { id: 'canary_blast_radius_verified', ok: true, reason: 'ok', evidence: {} },
  { id: 'rolled_back_to_baseline', ok: true, reason: 'ok', evidence: {} },
  { id: 'bounded_write_authority_revoked', ok: true, reason: 'ok', evidence: {} },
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
    expect(evaluateCanaryBlastRadius(baseline, [...armed.map((row) => row.mode === 'controller_full_campaign' ? { ...row, enabled: true } : row)], 'controller_bounded_write', 1, higherRefused, actualCanary))
      .toMatchObject({ ok: false, reason: 'unexpected_modes_changed', evidence: { changed_modes: ['controller_bounded_write', 'controller_full_campaign'] } });
    expect(evaluateCanaryBlastRadius(baseline, states(['catalog_report_only', 'controller_observe_only', 'controller_full_campaign']), 'controller_bounded_write', 1, higherRefused, actualCanary))
      .toMatchObject({ ok: false, reason: 'drilled_mode_unchanged' });
    for (const delta of [0, 2]) expect(evaluateCanaryBlastRadius(baseline, armed, 'controller_bounded_write', delta, higherRefused, actualCanary))
      .toMatchObject({ ok: false, reason: 'unexpected_transition_count', evidence: { transition_delta: delta } });
    expect(evaluateCanaryBlastRadius(baseline, armed, 'controller_bounded_write', 1, { granted: true, error: null }, actualCanary))
      .toMatchObject({ ok: false, reason: 'canary_blast_radius_exceeded' });
    expect(evaluateCanaryBlastRadius(baseline, armed, 'controller_bounded_write', 1, { granted: false, error: 'missing activation mode controller_full_campaign' }, actualCanary))
      .toMatchObject({ ok: false, reason: 'higher_stage_refusal_misattributed' });
    expect(evaluateCanaryBlastRadius(baseline, armed, 'controller_bounded_write', 1, higherRefused,
      { ok: false, reason: 'canary_execution_not_proven', evidence: {} }))
      .toMatchObject({ ok: false, reason: 'canary_execution_not_proven' });
    expect(evaluateCanaryBlastRadius(baseline, armed, 'controller_bounded_write', 1, higherRefused, actualCanary)).toMatchObject({ ok: true, reason: 'ok' });
  });

  test('accepts only fresh authoritative evidence that proves the actual canary execution', () => {
    const now = new Date('2026-08-17T12:00:00.000Z');
    const receipt = {
      id: 42, run_at: '2026-08-17T11:00:00.000Z', status: 'healthy',
      checks: [{
        id: 'canary_expected_commit_and_canary_first_verified', ok: true, blocking: true,
        evidence: {
          result: 'pass', feature_name: 'bounded-controller', expected_commit: 'abcdef1', affected_path: 'scripts/evidence_velocity_allocator.ts',
          checks: [{ id: 'deploy_commit_matches', ok: true }], reasons: [],
        },
      }],
    };
    expect(validateActualCanaryEvidence(receipt, now)).toMatchObject({ ok: true, reason: 'ok' });
    expect(validateActualCanaryEvidence({ ...receipt, status: 'degraded' }, now))
      .toMatchObject({ ok: false, reason: 'canary_reverse_check_not_healthy' });
    expect(validateActualCanaryEvidence({ ...receipt, run_at: '2099-01-01T00:00:00.000Z' }, now))
      .toMatchObject({ ok: false, reason: 'canary_receipt_in_future' });
    expect(validateActualCanaryEvidence({ ...receipt, checks: [{ ...receipt.checks[0], blocking: false }] }, now))
      .toMatchObject({ ok: false, reason: 'canary_execution_not_proven' });
    expect(validateActualCanaryEvidence({ ...receipt, checks: [{ ...receipt.checks[0], evidence: { ...receipt.checks[0].evidence, expected_commit: 'not-a-commit' } }] }, now))
      .toMatchObject({ ok: false, reason: 'canary_execution_not_proven' });
  });

  test('waits for an independently acknowledged canary and fails closed on timeout', async () => {
    let attempts = 0;
    await expect(waitForIndependentCanary(async () => (++attempts === 2 ? { id: 42 } : null), {
      timeoutMs: 100, pollMs: 1, sleep: async () => {},
    })).resolves.toEqual({ id: 42 });
    await expect(waitForIndependentCanary(async () => null, {
      timeoutMs: 0, pollMs: 1, sleep: async () => {},
    })).rejects.toThrow('independent drill canary acknowledgement timed out');
  });

  test('fails accurately when the drilled mode has no higher planner capability to probe', () => {
    const baseline = states(['catalog_report_only', 'controller_observe_only', 'controller_bounded_write']);
    const armed = states(['catalog_report_only', 'controller_observe_only', 'controller_bounded_write', 'controller_full_campaign']);
    const result = evaluateCanaryBlastRadius(baseline, armed, 'controller_full_campaign', 1, { granted: false, error: null } as any, actualCanary);
    expect(result).toMatchObject({ ok: false, reason: 'no_higher_stage_capability_probe' });
    expect(result.reason).not.toBe('higher_stage_refusal_misattributed');
  });

  test('requires authority to be granted while armed and revoked by the gate after rollback', () => {
    const armed = states(['catalog_report_only', 'controller_observe_only', 'controller_bounded_write']);
    const refusal = expectedRefusalMessage('controller_bounded_write');
    expect(evaluateAuthorityGranted(armed, 'controller_bounded_write', { granted: true, error: null })).toMatchObject({ ok: true, reason: 'ok' });
    expect(evaluateAuthorityGranted(armed, 'controller_bounded_write', { granted: false, error: refusal })).toMatchObject({ ok: false, reason: 'authority_not_granted_while_armed' });
    expect(evaluateAuthorityGranted(armed, 'controller_bounded_write', { granted: true, error: 'unexpected' })).toMatchObject({ ok: false, reason: 'authority_probe_inconsistent' });
    expect(evaluateAuthorityGranted(armed, 'auto_file', { granted: true, error: null })).toMatchObject({ ok: false, reason: 'no_capability_probe_for_mode' });
    expect(evaluateAuthorityRevoked(states(), 'controller_bounded_write', { granted: false, error: refusal }, refusal)).toMatchObject({ ok: true, reason: 'ok' });
    expect(evaluateAuthorityRevoked(states(), 'controller_bounded_write', { granted: true, error: null }, refusal)).toMatchObject({ ok: false, reason: 'authority_still_granted_after_rollback' });
    expect(evaluateAuthorityRevoked(states(), 'controller_bounded_write', { granted: false, error: 'missing activation mode controller_full_campaign' }, refusal))
      .toMatchObject({ ok: false, reason: 'authority_refusal_misattributed' });
    expect(evaluateAuthorityRevoked(states(), 'auto_file', { granted: false, error: 'anything' }, 'anything')).toMatchObject({ ok: false, reason: 'no_capability_probe_for_mode' });
  });

  test('runs the real activation gate so registry integrity cannot impersonate revocation', () => {
    const armed = states(['catalog_report_only', 'controller_observe_only', 'controller_bounded_write']);
    expect(probeActivationCapability(armed, 'bounded_write')).toEqual({ granted: true, error: null });
    expect(probeActivationCapability(states(), 'bounded_write')).toEqual({ granted: false, error: expectedRefusalMessage('controller_bounded_write') });
    expect(probeActivationCapability(states().slice(1), 'bounded_write')).toEqual({ granted: false, error: 'missing activation mode catalog_report_only' });
  });

  test('requires an exact authoritative baseline map before releasing the controller pause', () => {
    expect(activationStatesMatch(states(), states())).toBe(true);
    expect(activationStatesMatch(states(), states(['catalog_report_only', 'controller_observe_only', 'controller_bounded_write']))).toBe(false);
    expect(activationStatesMatch(states(), states().slice(1))).toBe(false);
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
    expect(drillOutcome(allOk.filter((entry) => !entry.id.includes('authority')), true)).toEqual({ outcome: 'failed', failure_reason: 'incomplete_step_ledger' });
    expect(drillOutcome([...allOk, allOk[0]], true)).toEqual({ outcome: 'failed', failure_reason: 'incomplete_step_ledger' });
    expect(drillOutcome([{ ...allOk[0], ok: false, reason: 'registry_incomplete' }, ...allOk.slice(1)], false))
      .toEqual({ outcome: 'failed_unreverted', failure_reason: 'unreverted:observe_only_baseline:registry_incomplete' });
  });

  test('labels every post-abort ledger entry without asserting an unobserved rollback state', () => {
    const steps = allOk.slice(0, 4);
    backfillAbortedSteps(steps, new Error('reverse-check table unavailable'));
    expect(steps.slice(4).map((entry) => `${entry.id}:${entry.reason}`)).toEqual([
      'rolled_back_to_baseline:drill_aborted_before_step',
      'bounded_write_authority_revoked:drill_aborted_before_step',
    ]);
    expect(steps.map((entry) => entry.reason)).not.toContain('state_not_restored');
    expect(steps[4].evidence).toMatchObject({ error: 'reverse-check table unavailable', unrestored_modes: [] });
  });

  test('pages a restored-baseline failed drill before failed receipt persistence', async () => {
    const events: string[] = [];
    const outcome = { outcome: 'failed' as const, failure_reason: 'canary_blast_radius_verified:independent drill canary acknowledgement timed out' };
    await expect(pageBeforePersistingReceipt(outcome, 'controller_bounded_write', { outcome: outcome.outcome }, async () => {
      events.push('page');
    }, async () => {
      events.push('persist');
      throw new Error('failed receipt database unavailable');
    })).rejects.toThrow('failed receipt database unavailable');
    expect(events).toEqual(['page', 'persist']);
  });

  test('emits recovery evidence and skips persistence when warning delivery rejects', async () => {
    const writes: string[] = []; const originalWrite = process.stderr.write;
    (process.stderr as any).write = (chunk: string) => { writes.push(chunk); return true; };
    const events: string[] = [];
    try {
      await expect(pageBeforePersistingReceipt(
        { outcome: 'failed' as const, failure_reason: 'timeout' }, 'controller_bounded_write', { outcome: 'failed' },
        async () => { events.push('page'); throw new Error('notifier unavailable'); },
        async () => { events.push('persist'); return { fabricated: true }; },
      )).rejects.toThrow('notifier unavailable');
    } finally { (process.stderr as any).write = originalWrite; }
    expect(events).toEqual(['page']);
    expect(writes.join('')).toContain('"page_error":"notifier unavailable"');
    expect(writes.join('')).toContain('"receipt_unpersisted":{"outcome":"failed"}');
  });

  test('treats a nonzero notifier exit as undelivered warning', () => {
    expect(() => assertWarningPageDelivered(1)).toThrow('warning page failed with exit 1');
    expect(() => assertWarningPageDelivered(0)).not.toThrow();
  });

  test('pages an unreverted drill before a failed receipt write and preserves that write failure', async () => {
    const events: string[] = [];
    const outcome = { outcome: 'failed_unreverted' as const, failure_reason: 'unreverted:registry_not_restored' };
    await expect(pageBeforePersistingReceipt(outcome, 'controller_bounded_write', { outcome: outcome.outcome }, async () => {
      events.push('page');
    }, async () => {
      events.push('persist');
      throw new Error('database disconnected');
    })).rejects.toThrow('database disconnected');
    expect(events).toEqual(['page', 'persist']);
  });
});
