import { describe, expect, test } from 'bun:test';
import {
  assertLegacyAssignmentRiskLimits,
  auditOutcomeKey,
  canonicalJson,
  classifyDirectGates,
  evidenceStatusWarnings,
  finalizePostCommitResult,
  observeLegacyStopFloorProxy,
  parseOperatorArgs,
  resolveUnique,
  sha256Fingerprint,
} from '../operator-activate.ts';
import type { ActivationResult } from '../operator-activate.ts';

function activatedResult(): ActivationResult {
  return {
    verdict: 'blocked_operational', enabled: true,
    assignmentId: 1, simAccountId: 2, propFarmAccountId: 3,
    authorizationRevision: 4,
    route: { master: 'M', instrument: 'NQ 12-26', follower: 'F' },
    runtimeAcknowledged: false, warnings: [], operationalState: [], nextAction: '',
  };
}

describe('operator activation CLI contract', () => {
  test('requires explicit authorization and all required identity fields', () => {
    expect(parseOperatorArgs(['--strategy', 'Solar Warrior-6261', '--master', 'SimCT-Apex-4', '--follower', 'APEX1', '--firm', 'apex']).ok).toBe(false);
    const parsed = parseOperatorArgs([
      '--strategy', 'Solar Warrior-6261', '--master', 'SimCT-Apex-4', '--follower', 'APEX1', '--firm', 'APEX', '--authorize',
    ]);
    expect(parsed).toEqual({ ok: true, value: expect.objectContaining({ firm: 'apex', replace: false, timeoutSeconds: 45 }) });
  });

  test('rejects ambiguous or non-exact resolution instead of guessing', () => {
    expect(resolveUnique([{ id: 1 }, { id: 2 }], 'master')).toEqual({ ok: false, error: 'master is ambiguous: 2 exact case-insensitive matches' });
    expect(resolveUnique([], 'strategy')).toEqual({ ok: false, error: 'strategy was not found' });
    expect(resolveUnique([{ id: 1 }], 'strategy')).toEqual({ ok: true, row: { id: 1 } });
  });

  test('uses only the SQL taxonomy projection to classify direct gates', () => {
    expect(classifyDirectGates(
      ['edge_rejected', 'stop_floor', 'future_gate_not_reviewed'],
      [
        { gate_code: 'edge_rejected', gate_class: 'evidence_lifecycle_assignment', operator_direct_allowed: true },
        { gate_code: 'stop_floor', gate_class: 'operational', operator_direct_allowed: false },
      ],
    )).toEqual({
      warnings: ['edge_rejected'],
      operationalState: ['stop_floor', 'unclassified_gate:future_gate_not_reviewed'],
      authorizableGates: ['edge_rejected'],
    });
    expect(evidenceStatusWarnings('edge_rejected', 'pending')).toEqual([
      'execution_evidence_status:pending', 'research_edge_status:edge_rejected',
    ]);
  });

  test('canonical fingerprint is deterministic and key-order independent', () => {
    expect(canonicalJson({ b: 2, a: { z: true, y: 1 } })).toBe('{"a":{"y":1,"z":true},"b":2}');
    expect(sha256Fingerprint({ b: 2, a: 1 })).toBe(sha256Fingerprint({ a: 1, b: 2 }));
    expect(sha256Fingerprint({ a: 1 })).toMatch(/^sha256:[0-9a-f]{64}$/);
  });

  test('post-commit verdict distinguishes acknowledgement, caveats, blocks, and timeout', () => {
    expect(finalizePostCommitResult(activatedResult(), { acknowledged: true, timeout: false, state: 'loaded' }).verdict).toBe('activated');

    const caveat = activatedResult();
    caveat.operationalState.push('risk_limit:daily_loss_limit_non_positive');
    expect(finalizePostCommitResult(caveat, { acknowledged: true, timeout: false, state: 'loaded' }).verdict).toBe('activated_with_warnings');

    expect(finalizePostCommitResult(activatedResult(), { acknowledged: false, timeout: false, state: 'entry_blocked' }).verdict).toBe('blocked_operational');
    expect(finalizePostCommitResult(activatedResult(), { acknowledged: false, timeout: true, state: 'not_loaded' }).verdict).toBe('timeout');
  });

  test('a timeout retry can append a later acknowledged outcome', () => {
    const requestKey = 'operator-activate:sha256:test';
    expect(auditOutcomeKey(requestKey, 'activate_direct_timeout')).not.toBe(
      auditOutcomeKey(requestKey, 'activate_direct_acknowledged'),
    );
  });

  test('the default CLI path delegates to the shared fast-activation core', async () => {
    const source = await Bun.file(new URL('../operator-activate.ts', import.meta.url)).text();
    expect(source).toContain("activatePropFarm,");
    expect(source).toContain('if (options.replace) return activateOperatorLegacy(options, db);');
    expect(source).toContain('const response = await activatePropFarm(request, options.actor, db as unknown as SQL');
  });

  test('legacy replacement rejects corrupt persisted limits but preserves intentional absence', () => {
    for (const row of [
      { daily_loss_limit: -10, max_drawdown: null },
      { daily_loss_limit: null, max_drawdown: -25 },
      { daily_loss_limit: 'Infinity', max_drawdown: null },
      { daily_loss_limit: null, max_drawdown: 'NaN' },
    ]) {
      expect(() => assertLegacyAssignmentRiskLimits(row)).toThrow();
    }
    for (const row of [
      { daily_loss_limit: null, max_drawdown: null },
      { daily_loss_limit: 0, max_drawdown: 0 },
      { daily_loss_limit: 500, max_drawdown: 2500 },
    ]) {
      expect(() => assertLegacyAssignmentRiskLimits(row)).not.toThrow();
    }
  });

  test('legacy stop-floor telemetry is bounded and never throws into activation', async () => {
    const db = (value: unknown) => ({
      unsafe: async () => value as Array<{ min_sl_ticks: unknown }>,
    });
    expect(await observeLegacyStopFloorProxy(db([{ min_sl_ticks: 10 }]), 'NG', 20)).toBeNull();
    expect(await observeLegacyStopFloorProxy(db([{ min_sl_ticks: 10 }]), 'NG', 5)).toContain('below_instrument_floor');
    expect(await observeLegacyStopFloorProxy(db([]), 'NG', 5)).toContain('floor_unavailable');
    expect(await observeLegacyStopFloorProxy(db([]), 'NG', null)).toContain('sl_ticks_unavailable');
    expect(await observeLegacyStopFloorProxy({ unsafe: async () => { throw new Error('permission denied'); } }, 'NG', 5)).toContain('floor_lookup_failed');
    expect(await observeLegacyStopFloorProxy({ unsafe: () => new Promise(() => {}) }, 'NG', 5, 5)).toContain('floor_lookup_timeout');
  });
});
