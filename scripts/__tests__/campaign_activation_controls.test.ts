import { describe, expect, test } from 'bun:test';
import {
  CAMPAIGN_ACTIVATION_MODES, PLANNER_MODE_ACTIVATION, activationStateMap, armedStage, assertActivationEnabled,
  assertKnownActivationMode, assertPlannerModeActivated, evaluateActivationTransition, type ActivationState,
  activationEvidenceGaps, assertActivationEvidenceComplete, buildSloSnapshot, evaluateEvidenceGate,
  sloSnapshotBlockers, transitionDirection, withCampaignControllerPaused,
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

  test('recovery is opt-in and rotates an abandoned pause before revocation work', async () => {
    const calls: string[] = [];
    const sql = ((parts: TemplateStringsArray) => {
      const query = parts.join('?'); calls.push(query);
      if (query.includes('pause_campaign_activation_controller')) return Promise.reject(new Error('campaign controller is already paused for activation'));
      if (query.includes('recover_abandoned_campaign_activation_pause')) return Promise.resolve([{ pause_token: 'recovered-token' }]);
      return Promise.resolve([]);
    }) as any;
    const result = await withCampaignControllerPaused(sql, 'operator', 'ambiguous enable recovery', async () => 'revoked',
      { recoverAbandoned: true });
    expect(result).toBe('revoked');
    expect(calls[0]).toContain('pause_campaign_activation_controller');
    expect(calls[1]).toContain('recover_abandoned_campaign_activation_pause');
    expect(calls[2]).toContain("set_config('campaign.activation_pause_token'");
    expect(calls[3]).toContain("set_config('campaign.activation_pause_token',''");
    expect(calls[4]).toContain('resume_campaign_activation_controller');
  });

  test('fault injection retains the persisted pause when drill completion cannot prove restoration', async () => {
    const calls: string[] = [];
    const sql = ((parts: TemplateStringsArray) => {
      const query = parts.join('?'); calls.push(query);
      if (query.includes('pause_campaign_activation_controller')) return Promise.resolve([{ pause_token: 'held-token' }]);
      return Promise.resolve([]);
    }) as any;

    const result = await withCampaignControllerPaused(sql, 'operator', 'rollback receipt failure', async () => 'unreverted', {
      canResume: async () => false,
    });

    expect(result).toBe('unreverted');
    expect(calls.some((query) => query.includes("set_config('campaign.activation_pause_token',''"))).toBe(true);
    expect(calls.some((query) => query.includes('resume_campaign_activation_controller'))).toBe(false);
  });

  test('keeps the controller pause when a restored failed-drill receipt cannot persist', async () => {
    const calls: string[] = [];
    const sql = ((parts: TemplateStringsArray) => {
      const query = parts.join('?'); calls.push(query);
      if (query.includes('pause_campaign_activation_controller')) return Promise.resolve([{ pause_token: 'held-token' }]);
      return Promise.resolve([]);
    }) as any;
    await expect(withCampaignControllerPaused(sql, 'operator', 'failed drill receipt unavailable', async () => {
      throw new Error('failed receipt database unavailable');
    }, { canResume: async () => false })).rejects.toThrow('failed receipt database unavailable');
    expect(calls.some((query) => query.includes('resume_campaign_activation_controller'))).toBe(false);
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

/* ── #1100 AC-7 — the evidence/SLO snapshot every transition must record ────────────
 * The registry enforced stage ORDER. Nothing enforced what a transition had to KNOW
 * about the campaign at the moment authority moved: `set_campaign_activation_mode`
 * accepts any jsonb object, and the ten transitions on prod prove what that permits —
 * ten with no SLO evidence, five with no previous-state snapshot either. */

const RECEIPT_AT = '2026-08-10T12:00:00.000Z';
const NOW = new Date('2026-08-10T13:00:00.000Z');

function receipt(overrides: Record<string, unknown> = {}) {
  return {
    id: 42, run_at: RECEIPT_AT, status: 'healthy',
    checks: [{ id: 'ledger_counters_zero', blocking: true, ok: true }],
    ...overrides,
  };
}

function completeEvidence(extra: Record<string, unknown> = {}) {
  return {
    captured_at: NOW.toISOString(), git_head: 'abc123', states_before: states(),
    campaign_health: null, slo_snapshot: buildSloSnapshot(receipt(), NOW), ...extra,
  };
}

describe('#1100 SLO snapshot', () => {
  test('reads the independent reverse-check receipt rather than re-deriving verdicts', () => {
    const snapshot = buildSloSnapshot(receipt(), NOW);
    expect(snapshot.source).toBe('evidence_velocity_campaign_reverse_check_results');
    expect(snapshot).toMatchObject({ available: true, receipt_id: 42, status: 'healthy', reason: 'ok', age_hours: 1 });
    expect(sloSnapshotBlockers(snapshot)).toEqual([]);
  });

  test('an absent receipt is unavailable evidence, never an empty healthy state', () => {
    const snapshot = buildSloSnapshot(null, NOW);
    expect(snapshot.available).toBe(false);
    expect(snapshot.reason).toBe('no_reverse_check_receipt');
    expect(sloSnapshotBlockers(snapshot)).toEqual(['slo_snapshot_unavailable:no_reverse_check_receipt']);
  });

  test('a receipt older than the 26h window is stale, not evidence', () => {
    const snapshot = buildSloSnapshot(receipt({ run_at: '2026-08-09T10:00:00.000Z' }), NOW);
    expect(snapshot.available).toBe(false);
    expect(snapshot.reason).toBe('reverse_check_receipt_stale');
    expect(snapshot.age_hours).toBe(27);
  });

  test('a receipt stamped in the future is a broken producer, not fresh evidence', () => {
    const snapshot = buildSloSnapshot(receipt({ run_at: '2026-08-11T13:00:00.000Z' }), NOW);
    expect(snapshot.available).toBe(false);
    expect(snapshot.reason).toBe('reverse_check_receipt_run_at_in_future');
  });

  test('tolerates sub-tolerance clock skew instead of calling a live producer broken', () => {
    const snapshot = buildSloSnapshot(receipt({ run_at: '2026-08-10T13:02:00.000Z' }), NOW);
    expect(snapshot.available).toBe(true);
    expect(snapshot.reason).toBe('ok');
  });

  test('an unreadable receipt fails closed rather than reporting zero failing checks', () => {
    expect(buildSloSnapshot(receipt({ checks: 'not-an-array' }), NOW).reason)
      .toBe('reverse_check_receipt_checks_unreadable');
    expect(buildSloSnapshot(receipt({ checks: [null] }), NOW).reason)
      .toBe('reverse_check_receipt_checks_unreadable');
    expect(buildSloSnapshot(receipt({ run_at: 'not-a-timestamp' }), NOW).reason)
      .toBe('reverse_check_receipt_unreadable');
  });

  test('names each failing BLOCKING check and ignores advisory ones', () => {
    const snapshot = buildSloSnapshot(receipt({
      checks: [
        { id: 'ledger_counters_zero', blocking: true, ok: false },
        { id: 'low_frequency_target_share_25_percent', blocking: false, ok: false },
      ],
    }), NOW);
    expect(snapshot.available).toBe(true);
    expect(snapshot.failing_checks).toEqual(['ledger_counters_zero']);
    expect(sloSnapshotBlockers(snapshot)).toEqual(['slo_check_failing:ledger_counters_zero']);
  });

  test('a degraded receipt status blocks even with every blocking check green', () => {
    expect(sloSnapshotBlockers(buildSloSnapshot(receipt({ status: 'degraded' }), NOW)))
      .toEqual(['slo_receipt_status:degraded']);
  });
});

describe('#1100 evidence gate direction asymmetry', () => {
  const dead = buildSloSnapshot(null, NOW);

  test('refuses to ARM authority on unavailable SLO evidence', () => {
    const gate = evaluateEvidenceGate('arm', dead, null);
    expect(gate.allowed).toBe(false);
    expect(gate.blockers).toEqual(['slo_snapshot_unavailable:no_reverse_check_receipt']);
  });

  test('NEVER blocks a DISARM — a guard must not make an elevated state un-rollbackable', () => {
    // Negative control: the exact snapshot that refuses an arm must allow a disarm.
    const gate = evaluateEvidenceGate('disarm', dead, null);
    expect(gate.allowed).toBe(true);
    expect(gate.blockers).toEqual([]);
    // and it still records what the SLOs looked like, rather than omitting the field.
    expect(gate.snapshot.reason).toBe('no_reverse_check_receipt');
  });

  test('a no-op transition changes no authority and is not gated', () => {
    expect(evaluateEvidenceGate('no_change', dead, null).allowed).toBe(true);
  });

  test('an acknowledged arm is allowed and records WHO overrode WHAT', () => {
    const gate = evaluateEvidenceGate('arm', dead, { actor: 'jdrolls', reason: 'staged drill' });
    expect(gate.allowed).toBe(true);
    expect(gate.snapshot.acknowledged).toEqual({
      actor: 'jdrolls', reason: 'staged drill',
      blockers: ['slo_snapshot_unavailable:no_reverse_check_receipt'],
    });
  });

  test('a blank acknowledgement is not an acknowledgement', () => {
    expect(evaluateEvidenceGate('arm', dead, { actor: 'jdrolls', reason: '   ' }).allowed).toBe(false);
  });

  test('a clean arm records no acknowledgement field at all', () => {
    const gate = evaluateEvidenceGate('arm', buildSloSnapshot(receipt(), NOW), null);
    expect(gate.allowed).toBe(true);
    expect(gate.snapshot.acknowledged).toBeUndefined();
  });

  test('direction is derived from the evaluated transition, not the requested value', () => {
    expect(transitionDirection(true, true)).toBe('arm');
    expect(transitionDirection(true, false)).toBe('disarm');
    expect(transitionDirection(false, true)).toBe('no_change');
  });
});

describe('#1100 activation evidence contract', () => {
  test('accepts a complete payload', () => {
    expect(activationEvidenceGaps(completeEvidence())).toEqual([]);
    expect(() => assertActivationEvidenceComplete(completeEvidence())).not.toThrow();
  });

  test('an empty object satisfies the DB constraint and fails the contract', () => {
    expect(activationEvidenceGaps({})).toEqual([
      'missing:captured_at', 'missing:states_before', 'missing:campaign_health', 'missing:slo_snapshot',
    ]);
  });

  test('catches the exact shape of the five rollback receipts already on prod', () => {
    const gaps = activationEvidenceGaps({ drill: true, git_head: 'abc123', captured_at: NOW.toISOString() });
    expect(gaps).toEqual(['missing:states_before', 'missing:campaign_health', 'missing:slo_snapshot']);
  });

  test('a truncated previous-state snapshot is not a previous-state snapshot', () => {
    expect(activationEvidenceGaps(completeEvidence({ states_before: states().slice(0, 3) })))
      .toEqual(['states_before_incomplete']);
    expect(activationEvidenceGaps(completeEvidence({ states_before: 'all-good' })))
      .toEqual(['states_before_not_array']);
  });

  test('a placeholder SLO snapshot is rejected on shape, not merely on presence', () => {
    expect(activationEvidenceGaps(completeEvidence({ slo_snapshot: {} })))
      .toEqual(['slo_snapshot_missing_available', 'slo_snapshot_missing_reason']);
    expect(activationEvidenceGaps(completeEvidence({ slo_snapshot: 'healthy' })))
      .toEqual(['slo_snapshot_not_object']);
  });

  test('non-objects are never a valid evidence payload', () => {
    for (const value of [null, [], 'x', 7]) expect(activationEvidenceGaps(value)).toEqual(['evidence_not_object']);
    expect(() => assertActivationEvidenceComplete(null)).toThrow(/activation evidence incomplete: evidence_not_object/);
  });
});

/* Review round 1 (cross-vendor adversarial) found three false-PASS paths. Each closed
 * one below; each is a property test, not an implementation test. */
describe('#1100 evidence contract validates properties, not presence', () => {
  test('a check entry with no boolean `blocking` makes the receipt unreadable, not advisory', () => {
    // {id, ok:false} with no `blocking` previously read as advisory: available snapshot,
    // zero failing checks, arm permitted — a critical gate silently downgraded.
    const snapshot = buildSloSnapshot(receipt({ checks: [{ id: 'critical_gate', ok: false }] }), NOW);
    expect(snapshot.available).toBe(false);
    expect(snapshot.reason).toBe('reverse_check_receipt_checks_unreadable');
    expect(evaluateEvidenceGate('arm', snapshot, null).allowed).toBe(false);
  });

  test('a check entry with a non-boolean ok or a blank id is unreadable', () => {
    expect(buildSloSnapshot(receipt({ checks: [{ id: 'g', ok: 'yes', blocking: true }] }), NOW).reason)
      .toBe('reverse_check_receipt_checks_unreadable');
    expect(buildSloSnapshot(receipt({ checks: [{ id: '', ok: true, blocking: true }] }), NOW).reason)
      .toBe('reverse_check_receipt_checks_unreadable');
  });

  test('captured_at must be a real timestamp, not merely present', () => {
    expect(activationEvidenceGaps(completeEvidence({ captured_at: false }))).toEqual(['captured_at_not_timestamp']);
    expect(activationEvidenceGaps(completeEvidence({ captured_at: 'someday' }))).toEqual(['captured_at_not_timestamp']);
  });

  test('campaign_health may be null but never a scalar stand-in', () => {
    expect(activationEvidenceGaps(completeEvidence({ campaign_health: null }))).toEqual([]);
    expect(activationEvidenceGaps(completeEvidence({ campaign_health: 'healthy' })))
      .toEqual(['campaign_health_not_object_or_null']);
  });

  test('ten shapeless entries are not a previous-state snapshot', () => {
    expect(activationEvidenceGaps(completeEvidence({ states_before: Array(10).fill({}) })))
      .toEqual(['states_before_incomplete']);
  });

  test('ten entries that are all the SAME mode are not a previous-state snapshot', () => {
    const duplicated = Array(10).fill({ mode: 'catalog_report_only', enabled: true });
    expect(activationEvidenceGaps(completeEvidence({ states_before: duplicated })))
      .toEqual(['states_before_incomplete']);
  });

  test('an unknown mode or a non-boolean enabled does not count toward coverage', () => {
    const withUnknown = [...states().slice(1), { mode: 'not_a_real_mode', enabled: true }];
    expect(activationEvidenceGaps(completeEvidence({ states_before: withUnknown })))
      .toEqual(['states_before_incomplete']);
    const withBadEnabled = states().map((s, i) => (i === 0 ? { ...s, enabled: 'true' } : s));
    expect(activationEvidenceGaps(completeEvidence({ states_before: withBadEnabled })))
      .toEqual(['states_before_incomplete']);
  });
});

/* Review round 2 — three more refutations, closed. */
describe('#1100 round-2 refutations', () => {
  test('a receipt that graded NO checks is vacuous evidence, not healthy evidence', () => {
    const snapshot = buildSloSnapshot(receipt({ checks: [] }), NOW);
    expect(snapshot.available).toBe(false);
    expect(snapshot.reason).toBe('reverse_check_receipt_graded_no_checks');
    expect(evaluateEvidenceGate('arm', snapshot, null).allowed).toBe(false);
  });

  test('an override with no actor is not an accountable override', () => {
    const dead = buildSloSnapshot(null, NOW);
    expect(evaluateEvidenceGate('arm', dead, { actor: '', reason: 'drill' }).allowed).toBe(false);
    expect(evaluateEvidenceGate('arm', dead, { actor: '  ', reason: 'drill' }).allowed).toBe(false);
    expect(evaluateEvidenceGate('arm', dead, { actor: 'jdrolls', reason: 'drill' }).allowed).toBe(true);
  });

  test('a duplicated mode alongside a full set is not one unambiguous prior state', () => {
    const eleven = [...states(), { mode: 'catalog_report_only', enabled: true, updated_at: null, updated_by: null, rollback_procedure: null }];
    expect(activationEvidenceGaps(completeEvidence({ states_before: eleven })))
      .toEqual(['states_before_incomplete']);
  });

  test('an extra junk entry alongside a full set is rejected', () => {
    expect(activationEvidenceGaps(completeEvidence({ states_before: [...states(), {}] })))
      .toEqual(['states_before_incomplete']);
  });
});

/* Review round 3 — provenance and the advisory-only receipt. */
describe('#1100 round-3 refutations', () => {
  test('a green snapshot with no receipt provenance is forgery, not evidence', () => {
    expect(activationEvidenceGaps(completeEvidence({ slo_snapshot: { available: true, reason: 'ok' } })))
      .toEqual([
        'slo_snapshot_source_unrecognised', 'slo_snapshot_missing_receipt_id',
        'slo_snapshot_missing_run_at', 'slo_snapshot_missing_failing_checks',
      ]);
  });

  test('provenance is required only of a GREEN snapshot — an honest unavailable one stands', () => {
    // Otherwise the contract would refuse to record the very state it exists to capture:
    // a disarm taken while the SLO producer is dead.
    expect(activationEvidenceGaps(completeEvidence({ slo_snapshot: buildSloSnapshot(null, NOW) }))).toEqual([]);
  });

  test('a real snapshot from a real receipt carries its provenance', () => {
    expect(activationEvidenceGaps(completeEvidence())).toEqual([]);
    const snapshot = buildSloSnapshot(receipt(), NOW);
    expect(snapshot).toMatchObject({ available: true, receipt_id: 42, run_at: RECEIPT_AT, failing_checks: [] });
  });

  test('a forged receipt_id of the wrong type does not pass provenance', () => {
    for (const receipt_id of ['42', 0, -1, 4.2, null]) {
      expect(activationEvidenceGaps(completeEvidence({
        slo_snapshot: { ...buildSloSnapshot(receipt(), NOW), receipt_id },
      }))).toEqual(['slo_snapshot_missing_receipt_id']);
    }
  });

  test('a receipt of advisory checks only cannot prove the blocking property', () => {
    const snapshot = buildSloSnapshot(receipt({ checks: [{ id: 'advisory', blocking: false, ok: true }] }), NOW);
    expect(snapshot.available).toBe(false);
    expect(snapshot.reason).toBe('reverse_check_receipt_graded_no_blocking_checks');
    expect(evaluateEvidenceGate('arm', snapshot, null).allowed).toBe(false);
  });

  test('one graded blocking check alongside advisory ones is sufficient evidence', () => {
    const snapshot = buildSloSnapshot(receipt({
      checks: [{ id: 'advisory', blocking: false, ok: false }, { id: 'ledger_counters_zero', blocking: true, ok: true }],
    }), NOW);
    expect(snapshot.available).toBe(true);
    expect(sloSnapshotBlockers(snapshot)).toEqual([]);
  });
});

test('an unreadable evaluation clock cannot make a receipt of any age read fresh', () => {
  // NaN fails BOTH the future test and the stale test, so every comparison passes.
  const snapshot = buildSloSnapshot(receipt(), new Date('not-a-date'));
  expect(snapshot.available).toBe(false);
  expect(snapshot.reason).toBe('evaluation_clock_unreadable');
});

test('a receipt id that identifies no row is not a readable receipt', () => {
  for (const id of [0, -1, 4.2, Number.NaN, Number.POSITIVE_INFINITY, '0', null, true]) {
    expect(buildSloSnapshot(receipt({ id }), NOW).reason).toBe('reverse_check_receipt_unreadable');
  }
  expect(buildSloSnapshot(receipt({ id: '42' }), NOW).receipt_id).toBe(42);
});
