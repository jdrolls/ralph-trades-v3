/**
 * STALE_DATA_DAYS — a firm-leaderboard category whose freshest re-score data
 * cutoff (winners.fresh_data_end) is older than this many days is flagged stale.
 * Stale rankings drove a wrong real-money eval pick on 2026-06-01 (issue #441),
 * so the guard never silently presents a stale ranking as current.
 */
export const STALE_DATA_DAYS = 5;

const MS_PER_DAY = 86_400_000;

export interface FreshnessAssessment {
  /** ISO string of the freshest data cutoff, or null if unknown. */
  fresh_data_end: string | null;
  /** Whole days between fresh_data_end and now, or null if unknown. */
  staleness_days: number | null;
  /** True when the data cutoff is older than STALE_DATA_DAYS, OR unknown (fail-safe). */
  stale: boolean;
}

export function assessFreshness(
  freshDataEnd: Date | string | null | undefined,
  now: Date = new Date(),
): FreshnessAssessment {
  if (freshDataEnd == null) {
    return unknownFreshness();
  }

  const dataEnd =
    freshDataEnd instanceof Date
      ? new Date(freshDataEnd.getTime())
      : new Date(freshDataEnd);

  if (Number.isNaN(dataEnd.getTime())) {
    return unknownFreshness();
  }

  const rawStalenessDays = Math.floor((now.getTime() - dataEnd.getTime()) / MS_PER_DAY);
  const stalenessDays = Math.max(0, rawStalenessDays);

  return {
    fresh_data_end: dataEnd.toISOString(),
    staleness_days: stalenessDays,
    stale: stalenessDays > STALE_DATA_DAYS,
  };
}

function unknownFreshness(): FreshnessAssessment {
  return {
    fresh_data_end: null,
    staleness_days: null,
    stale: true,
  };
}
