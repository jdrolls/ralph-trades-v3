import { describe, expect, test } from 'bun:test';
import { discoveryFreshnessError } from './discovery';
const base = (asOf: string, sourceAge = 1) => ({ as_of: asOf, policy: { thresholds: { max_source_age_days: 7 } }, items: [{ research: { recommendation_eligible: true, status: 'qualified', source_age_days: sourceAge } }] });
describe('discovery latest freshness gate', () => {
  test('rejects stale unpinned publication', () => expect(discoveryFreshnessError(base('2026-09-01T00:00:00Z'), new Date('2026-09-15T00:00:00Z'))).toBe('publication_age_exceeded'));
  test('expires at earliest qualified candidate age', () => expect(discoveryFreshnessError(base('2026-09-14T00:00:00Z', 7), new Date('2026-09-15T00:00:00Z'))).toBe('qualified_candidate_age_exceeded'));
  test('explicit publication pin remains available for replay', () => expect(discoveryFreshnessError(base('2020-01-01T00:00:00Z', 99), new Date('2026-09-15T00:00:00Z'), true)).toBeNull());
});
