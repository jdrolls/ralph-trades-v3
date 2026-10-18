import { describe, expect, test } from 'bun:test';
import { isProvenNonSessionDate, nyWallClock, resolveCompletedRthSession, rthSessionDateSet } from './rth-session';

const sessions = rthSessionDateSet([{ session_date: '2026-03-06' }, { session_date: '2026-03-09' }, { session_date: '2026-03-10' }]);

describe('completed RTH session resolution (#1100, mirrors the #1099 shadow gate)', () => {
  test('same-day input needs the 16:15 ET settle margin', () => {
    expect(resolveCompletedRthSession('2026-03-10T20:14:00Z', sessions)).toBe('2026-03-09'); // 16:14 EDT
    expect(resolveCompletedRthSession('2026-03-10T20:15:00Z', sessions)).toBe('2026-03-10'); // 16:15 EDT
  });

  test('reads NY wall clock across the DST change', () => {
    expect(nyWallClock('2026-03-06T21:15:00Z')).toEqual({ date: '2026-03-06', minutes: 16 * 60 + 15 }); // EST
    expect(nyWallClock('2026-03-09T20:15:00Z')).toEqual({ date: '2026-03-09', minutes: 16 * 60 + 15 }); // EDT
    expect(resolveCompletedRthSession('2026-03-06T21:14:00Z', sessions)).toBeNull(); // 16:14 EST, nothing earlier
  });

  test('weekend inputs resolve to the prior session; unparseable or stale inputs do not resolve', () => {
    expect(resolveCompletedRthSession('2026-03-08T15:00:00Z', sessions)).toBe('2026-03-06');
    expect(resolveCompletedRthSession('not-a-date', sessions)).toBeNull();
    expect(resolveCompletedRthSession('2026-03-30T21:00:00Z', sessions)).toBeNull(); // > 10-day lookback
  });

  test('non-session days are proven only for weekends or past weekdays without bars', () => {
    const now = new Date('2026-03-12T15:00:00Z');
    expect(isProvenNonSessionDate('2026-03-07', sessions, now)).toBe(true);
    expect(isProvenNonSessionDate('2026-03-11', sessions, now)).toBe(true);
    expect(isProvenNonSessionDate('2026-03-12', sessions, now)).toBe(false); // today: bars may not exist yet
    expect(isProvenNonSessionDate('2026-03-10', sessions, now)).toBe(false);
  });

  test('rejects malformed witness rows', () => {
    expect(() => rthSessionDateSet([{ session_date: null }])).toThrow('invalid RTH session date row');
  });
});
