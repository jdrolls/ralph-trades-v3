/**
 * DST + boundary coverage for the ET day-bounds helper (#1703).
 * These bounds parameterize the sargable closed_at window in /api/home/today —
 * a wrong midnight silently moves trades between "today" and "yesterday".
 */

import { describe, expect, test } from 'bun:test';
import {
  addEtDays,
  etDateString,
  etMidnightUtc,
  etOffsetMinutes,
  homeTodayWindows,
} from './et-day-bounds';

describe('etMidnightUtc — DST transitions', () => {
  test('2026 spring-forward day (Mar 8) starts at EST midnight (05:00Z) and is 23h long', () => {
    const start = etMidnightUtc('2026-03-08');
    const end = etMidnightUtc('2026-03-09');
    expect(start.toISOString()).toBe('2026-03-08T05:00:00.000Z');
    expect(end.toISOString()).toBe('2026-03-09T04:00:00.000Z');
    expect(end.getTime() - start.getTime()).toBe(23 * 3_600_000);
  });

  test('2026 fall-back day (Nov 1) starts at EDT midnight (04:00Z) and is 25h long', () => {
    const start = etMidnightUtc('2026-11-01');
    const end = etMidnightUtc('2026-11-02');
    expect(start.toISOString()).toBe('2026-11-01T04:00:00.000Z');
    expect(end.toISOString()).toBe('2026-11-02T05:00:00.000Z');
    expect(end.getTime() - start.getTime()).toBe(25 * 3_600_000);
  });

  test('ordinary EDT and EST days start at 04:00Z / 05:00Z and are exactly 24h', () => {
    expect(etMidnightUtc('2026-06-15').toISOString()).toBe('2026-06-15T04:00:00.000Z');
    expect(etMidnightUtc('2026-06-16').toISOString()).toBe('2026-06-16T04:00:00.000Z');
    expect(etMidnightUtc('2026-01-15').toISOString()).toBe('2026-01-15T05:00:00.000Z');
    expect(
      etMidnightUtc('2026-06-16').getTime() - etMidnightUtc('2026-06-15').getTime(),
    ).toBe(24 * 3_600_000);
  });

  test('etOffsetMinutes flips by 60 minutes across each transition', () => {
    expect(etOffsetMinutes(new Date('2026-03-08T06:59:59Z'))).toBe(-300); // EST
    expect(etOffsetMinutes(new Date('2026-03-08T07:00:00Z'))).toBe(-240); // EDT (02:00 → 03:00 ET)
    expect(etOffsetMinutes(new Date('2026-11-01T05:59:59Z'))).toBe(-240); // EDT
    expect(etOffsetMinutes(new Date('2026-11-01T06:00:00Z'))).toBe(-300); // EST (01:00 → 01:00 ET)
  });
});

describe('etDateString — today/yesterday boundary at ET midnight', () => {
  test('flips exactly at ET midnight across a spring-forward night', () => {
    expect(etDateString(new Date('2026-03-09T04:00:00.000Z'))).toBe('2026-03-09'); // 00:00:00 EDT
    expect(etDateString(new Date('2026-03-09T03:59:59.999Z'))).toBe('2026-03-08'); // 23:59:59.999 EST
  });

  test('flips exactly at ET midnight across a fall-back night', () => {
    expect(etDateString(new Date('2026-11-02T05:00:00.000Z'))).toBe('2026-11-02'); // 00:00:00 EST
    expect(etDateString(new Date('2026-11-02T04:59:59.999Z'))).toBe('2026-11-01'); // 23:59:59.999 EDT (second 1 AM hour)
  });

  test('UTC date and ET date differ before 04:00/05:00Z', () => {
    expect(etDateString(new Date('2026-06-15T03:59:59.999Z'))).toBe('2026-06-14');
    expect(etDateString(new Date('2026-06-15T04:00:00.000Z'))).toBe('2026-06-15');
    expect(etDateString(new Date('2026-01-15T04:59:59.999Z'))).toBe('2026-01-14');
    expect(etDateString(new Date('2026-01-15T05:00:00.000Z'))).toBe('2026-01-15');
  });
});

describe('addEtDays — pure calendar arithmetic', () => {
  test('crosses month, year, and DST-transition boundaries without wall-clock drift', () => {
    expect(addEtDays('2026-03-01', -1)).toBe('2026-02-28');
    expect(addEtDays('2026-03-08', 1)).toBe('2026-03-09'); // spring forward
    expect(addEtDays('2026-11-01', 1)).toBe('2026-11-02'); // fall back
    expect(addEtDays('2026-12-31', 1)).toBe('2027-01-01');
    expect(addEtDays('2027-01-01', -1)).toBe('2026-12-31');
  });

  test('rejects malformed date strings', () => {
    expect(() => addEtDays('2026-3-8', 1)).toThrow();
    expect(() => etMidnightUtc('2026-03-08T00:00:00Z')).toThrow();
    expect(() => etMidnightUtc('')).toThrow();
  });
});

describe('homeTodayWindows', () => {
  test('returns the ET today/yesterday/tomorrow triple for a fixed instant', () => {
    const windows = homeTodayWindows(new Date('2026-03-08T12:00:00.000Z'));
    expect(windows.todayEt).toBe('2026-03-08');
    expect(windows.yesterdayEt).toBe('2026-03-07');
    expect(windows.tomorrowEt).toBe('2026-03-09');
  });

  test('bounds span the DST transition with 3 days of margin per side', () => {
    const windows = homeTodayWindows(new Date('2026-03-08T12:00:00.000Z'));
    expect(windows.windowStartUtc.toISOString()).toBe('2026-03-04T05:00:00.000Z'); // ET midnight Mar 4, EST
    expect(windows.windowEndUtc.toISOString()).toBe('2026-03-12T04:00:00.000Z'); // ET midnight Mar 12, EDT
  });

  test('SQL text bounds are the naive UTC wall clock of the Date bounds (timestamp-vs-timestamp binding)', () => {
    const windows = homeTodayWindows(new Date('2026-03-08T12:00:00.000Z'));
    expect(windows.windowStartUtcText).toBe('2026-03-04 05:00:00');
    expect(windows.windowEndUtcText).toBe('2026-03-12 04:00:00');
    const fallBack = homeTodayWindows(new Date('2026-11-01T12:00:00.000Z'));
    expect(fallBack.windowStartUtcText).toBe(new Date(fallBack.windowStartUtc.getTime()).toISOString().slice(0, 19).replace('T', ' '));
    expect(fallBack.windowEndUtcText).toBe(new Date(fallBack.windowEndUtc.getTime()).toISOString().slice(0, 19).replace('T', ' '));
  });

  test('window is a strict superset of every stored-wall timestamp the ET FILTERs can select', () => {
    // With a UTC server session (prod), the SQL grouping is utc_date(stored + ET-offset),
    // so rows selected into yesterday/today span [yesterday 19:00Z, tomorrow+1 20:00Z)
    // in stored-wall terms (19:00 = EST worst case, 20:00 = EDT worst case). The window
    // must strictly contain that span under any server timezone.
    const sampleInstants = [
      '2026-01-15T12:00:00.000Z',
      '2026-03-08T06:30:00.000Z', // inside the spring-forward gap day
      '2026-06-15T09:00:00.000Z',
      '2026-11-01T05:30:00.000Z', // inside the repeated fall-back hour
      '2026-12-31T23:59:00.000Z', // year boundary
    ];
    for (const iso of sampleInstants) {
      const windows = homeTodayWindows(new Date(iso));
      const worstLower = Date.parse(`${windows.yesterdayEt}T19:00:00Z`);
      const worstUpper = Date.parse(`${addEtDays(windows.todayEt, 1)}T20:00:00Z`);
      expect(windows.windowStartUtc.getTime()).toBeLessThan(worstLower);
      expect(windows.windowEndUtc.getTime()).toBeGreaterThan(worstUpper);
    }
  });
});
