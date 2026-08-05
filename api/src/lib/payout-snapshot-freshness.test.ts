import { describe, expect, test } from 'bun:test';
import {
  assessPayoutSnapshot,
  decoratePayoutSnapshots,
  PAYOUT_SNAPSHOT_STALE_AFTER_DAYS,
} from './payout-snapshot-freshness';

const MS_PER_DAY = 86_400_000;
const NOW = new Date('2026-08-04T12:00:00.000Z');

function daysBeforeNow(days: number): Date {
  return new Date(NOW.getTime() - days * MS_PER_DAY);
}

describe('assessPayoutSnapshot', () => {
  test('ages 0, 1, and 3 days are fresh and retain valid verdicts', () => {
    for (const [days, verdict] of [[0, 'eligible'], [1, 'not_eligible'], [3, 'cannot_determine']] as const) {
      expect(assessPayoutSnapshot(daysBeforeNow(days), verdict, NOW)).toEqual({
        snapshot_age_days: days,
        stale: false,
        effective_verdict: verdict,
      });
    }
  });

  test('is fresh exactly at the three-day boundary and stale at four days', () => {
    const atBoundary = assessPayoutSnapshot(daysBeforeNow(PAYOUT_SNAPSHOT_STALE_AFTER_DAYS), 'eligible', NOW);
    const beyondBoundary = assessPayoutSnapshot(daysBeforeNow(PAYOUT_SNAPSHOT_STALE_AFTER_DAYS + 1), 'eligible', NOW);

    expect(atBoundary.snapshot_age_days).toBe(3);
    expect(atBoundary.stale).toBe(false);
    expect(atBoundary.effective_verdict).toBe('eligible');
    expect(beyondBoundary.snapshot_age_days).toBe(4);
    expect(beyondBoundary.stale).toBe(true);
    expect(beyondBoundary.effective_verdict).toBe('unknown');
  });

  test('a 30-day fossil eligible verdict is neutralized while raw verdict survives decoration', () => {
    const [row] = decoratePayoutSnapshots([
      { account_id: 1, snapshot_date: daysBeforeNow(30), verdict: 'eligible', binding_constraint: 'none' },
    ], NOW);

    expect(row).toMatchObject({
      snapshot_age_days: 30,
      stale: true,
      effective_verdict: 'unknown',
      verdict: 'eligible',
    });
  });

  test('a stale not_eligible verdict is also neutralized', () => {
    expect(assessPayoutSnapshot(daysBeforeNow(4), 'not_eligible', NOW)).toMatchObject({
      stale: true,
      effective_verdict: 'unknown',
    });
  });

  test.each([null, undefined, 'not-a-date'])('unknown snapshot date %p fails safe', (snapshotDate) => {
    expect(assessPayoutSnapshot(snapshotDate, 'eligible', NOW)).toEqual({
      snapshot_age_days: null,
      stale: true,
      effective_verdict: 'unknown',
    });
  });

  test.each([null, '', 'bogus'])('unknown fresh raw verdict %p is neutralized', (verdict) => {
    expect(assessPayoutSnapshot(NOW, verdict, NOW)).toMatchObject({
      snapshot_age_days: 0,
      stale: false,
      effective_verdict: 'unknown',
    });
  });

  test('a future-dated snapshot clamps age to zero and remains fresh', () => {
    expect(assessPayoutSnapshot(new Date(NOW.getTime() + MS_PER_DAY), 'eligible', NOW)).toEqual({
      snapshot_age_days: 0,
      stale: false,
      effective_verdict: 'eligible',
    });
  });

  test('postgres.js ISO DATE strings behave like Date inputs', () => {
    const date = new Date('2026-08-03T00:00:00.000Z');

    expect(assessPayoutSnapshot('2026-08-03T00:00:00.000Z', 'eligible', NOW)).toEqual(
      assessPayoutSnapshot(date, 'eligible', NOW),
    );
  });
});

describe('decoratePayoutSnapshots', () => {
  test('preserves every input field without mutation and decorates rows in order', () => {
    const rows = [
      { account_id: 1, snapshot_date: daysBeforeNow(1), verdict: 'eligible', nested: { audit: true } },
      { account_id: 2, snapshot_date: null, verdict: 'not_eligible', extra: 'preserved' },
    ];
    const originalRows = structuredClone(rows);

    const decorated = decoratePayoutSnapshots(rows, NOW);

    expect(rows).toEqual(originalRows);
    expect(decorated).toHaveLength(rows.length);
    expect(decorated[0]).toMatchObject({ ...rows[0], snapshot_age_days: 1, stale: false, effective_verdict: 'eligible' });
    expect(decorated[1]).toMatchObject({ ...rows[1], snapshot_age_days: null, stale: true, effective_verdict: 'unknown' });
    expect(decorated.map((row) => row.account_id)).toEqual([1, 2]);
    expect(decorated[0]).not.toBe(rows[0]);
    expect(decorated[1]).not.toBe(rows[1]);
  });
});
