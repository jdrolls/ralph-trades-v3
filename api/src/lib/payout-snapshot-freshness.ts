/**
 * PAYOUT_SNAPSHOT_STALE_AFTER_DAYS — payout eligibility snapshots are produced
 * Mon..Fri at 14:00 UTC. A Friday snapshot remains legitimate on Monday morning,
 * so up to three calendar days is fresh; older data means a weekday run was missed
 * or an account dropped out of the monitored set (issue #1424).
 */
export const PAYOUT_SNAPSHOT_STALE_AFTER_DAYS = 3;

const MS_PER_DAY = 86_400_000;

export type PayoutVerdict = 'eligible' | 'not_eligible' | 'cannot_determine';
export type EffectivePayoutVerdict = PayoutVerdict | 'unknown';

export interface PayoutSnapshotFreshness {
  /** Whole calendar days between snapshot_date and now (UTC), clamped at 0; null if unknown. */
  snapshot_age_days: number | null;
  /** True when the snapshot is older than PAYOUT_SNAPSHOT_STALE_AFTER_DAYS, OR unknown (fail-safe). */
  stale: boolean;
  /** The verdict a caller may act on; stale or unrecognized raw verdicts become 'unknown'. */
  effective_verdict: EffectivePayoutVerdict;
}

export function assessPayoutSnapshot(
  snapshotDate: Date | string | null | undefined,
  verdict: string | null | undefined,
  now: Date = new Date(),
): PayoutSnapshotFreshness {
  if (snapshotDate == null) {
    return unknownSnapshot();
  }

  const date =
    snapshotDate instanceof Date
      ? new Date(snapshotDate.getTime())
      : new Date(snapshotDate);

  if (Number.isNaN(date.getTime())) {
    return unknownSnapshot();
  }

  const rawAgeDays = Math.floor((now.getTime() - date.getTime()) / MS_PER_DAY);
  const snapshotAgeDays = Math.max(0, rawAgeDays);
  const stale = snapshotAgeDays > PAYOUT_SNAPSHOT_STALE_AFTER_DAYS;

  return {
    snapshot_age_days: snapshotAgeDays,
    stale,
    effective_verdict: stale || !isPayoutVerdict(verdict) ? 'unknown' : verdict,
  };
}

/** Row decorator used by the route; it preserves raw fields without mutating input rows. */
export function decoratePayoutSnapshots<T extends { snapshot_date: Date | string | null; verdict: string | null }>(
  rows: readonly T[],
  now?: Date,
): (T & PayoutSnapshotFreshness)[] {
  return rows.map((row) => ({
    ...row,
    ...assessPayoutSnapshot(row.snapshot_date, row.verdict, now),
  }));
}

function isPayoutVerdict(verdict: string | null | undefined): verdict is PayoutVerdict {
  return verdict === 'eligible' || verdict === 'not_eligible' || verdict === 'cannot_determine';
}

function unknownSnapshot(): PayoutSnapshotFreshness {
  return {
    snapshot_age_days: null,
    stale: true,
    effective_verdict: 'unknown',
  };
}
