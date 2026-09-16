import { describe, expect, test } from 'bun:test';
import { discoveryFreshnessDiagnostics } from './discovery';
const base = (asOf: string, sourceAge = 1) => ({ as_of: asOf, policy: { thresholds: { max_source_age_days: 7 } }, items: [{ research: { recommendation_eligible: true, status: 'qualified', source_age_days: sourceAge }, product: {}, execution: {}, economic: {} }] });
describe('discovery freshness diagnostics', () => {
  test('reports stale evidence without vetoing it', () => expect(discoveryFreshnessDiagnostics(base('2026-09-01T00:00:00Z'), new Date('2026-09-15T00:00:00Z'))).toMatchObject({ age_days: 14, stale: true }));
  test('reports current evidence without turning age into a hidden gate', () => expect(discoveryFreshnessDiagnostics(base('2026-09-14T00:00:00Z', 7), new Date('2026-09-15T00:00:00Z'))).toMatchObject({ age_days: 1, stale: false }));
  test('keeps old pinned evidence visibly stale for reproducible replay', () => expect(discoveryFreshnessDiagnostics(base('2020-01-01T00:00:00Z', 99), new Date('2026-09-15T00:00:00Z')).stale).toBeTrue());
  test('marks malformed freshness identity invalid instead of treating it as current', () => expect(discoveryFreshnessDiagnostics(base('not-a-date'), new Date('2026-09-15T00:00:00Z')).valid).toBeFalse());
});
