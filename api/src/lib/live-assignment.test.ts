import { describe, expect, test } from 'bun:test';
import {
  classifyGateCodes,
  canonicalAssignmentAuthorizationPayload,
  parseAssignmentMutation,
  parseDisableMutation,
} from './live-assignment';

describe('assignment authorization request parsing', () => {
  test('requires explicit supported gates and reason for overrides', () => {
    expect(parseAssignmentMutation({ mode: 'override', idempotency_key: 'one' })).toMatchObject({
      ok: false,
      code: 'override_requirements',
    });
    expect(parseAssignmentMutation({
      mode: 'override', idempotency_key: 'one', reason: 'reviewed', gate_codes: ['edge_rejected'],
    })).toMatchObject({ ok: true });
  });

  test('gate syntax is parsed without a second API authority list', () => {
    expect(parseAssignmentMutation({
      mode: 'override', idempotency_key: 'one', reason: 'reviewed', gate_codes: ['quarantine'],
    })).toMatchObject({ ok: true, value: { gate_codes: ['quarantine'] } });
    expect(parseAssignmentMutation({
      mode: 'normal', idempotency_key: 'one', gate_codes: ['edge_rejected'],
    })).toMatchObject({ ok: false, code: 'unexpected_gate_codes' });
  });

  test('taxonomy projection is the only waiver authority and fails closed', () => {
    expect(classifyGateCodes(
      ['edge_rejected', 'execution_verification_pending', 'stop_floor_missing', 'new_gate'],
      [
        { gate_code: 'edge_rejected', gate_class: 'evidence_lifecycle_assignment', ordinary_override_allowed: true },
        { gate_code: 'execution_verification_pending', gate_class: 'evidence_lifecycle_assignment', ordinary_override_allowed: true },
        { gate_code: 'stop_floor_missing', gate_class: 'operational', ordinary_override_allowed: false },
      ],
    )).toEqual({
      waivable: ['edge_rejected', 'execution_verification_pending'],
      operational: ['stop_floor_missing'],
      unclassified: ['new_gate'],
    });

    expect(classifyGateCodes(
      ['winner_edge_unknown', 'new_gate'],
      [{ gate_code: 'winner_edge_unknown', gate_class: 'evidence_lifecycle_assignment', ordinary_override_allowed: false }],
    )).toEqual({ waivable: [], operational: ['winner_edge_unknown'], unclassified: ['new_gate'] });
  });

  test('preview fingerprint and timestamps are validated', () => {
    expect(parseAssignmentMutation({
      mode: 'normal', idempotency_key: 'one', preview_fingerprint: '',
    })).toMatchObject({ ok: false, code: 'invalid_preview_fingerprint' });
    expect(parseAssignmentMutation({
      mode: 'normal', idempotency_key: 'one', expected_updated_at: 'not-a-date',
    })).toMatchObject({ ok: false, code: 'invalid_expected_updated_at' });
  });

  test('disable keeps empty legacy body compatible and validates CAS', () => {
    expect(parseDisableMutation(undefined)).toMatchObject({ ok: true, value: { expected_updated_at: null } });
    expect(parseDisableMutation({ expected_updated_at: 'not-a-date' })).toMatchObject({
      ok: false, code: 'invalid_expected_updated_at',
    });
    expect(parseDisableMutation({ expected_updated_at: '2026-09-16T12:00:00.000Z', reason: 'stop' })).toMatchObject({ ok: true });
  });

  test('authorization payload canonicalizes gate ordering', () => {
    const a = canonicalAssignmentAuthorizationPayload({
      liveStrategyId: 4, winnerId: 'w', simAccountId: 2, fingerprint: 'sha256:x',
      gateCodes: ['execution_verification_pending', 'edge_rejected'], reason: 'ok', expiresAt: null,
    });
    const b = canonicalAssignmentAuthorizationPayload({
      liveStrategyId: 4, winnerId: 'w', simAccountId: 2, fingerprint: 'sha256:x',
      gateCodes: ['edge_rejected', 'execution_verification_pending'], reason: 'ok', expiresAt: null,
    });
    expect(a).toBe(b);
  });
});
