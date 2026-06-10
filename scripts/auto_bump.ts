export interface SeatOccupant {
  benchRowId: number;
  winnerId: string;
  simAccountId: number;
  enrolledAt: Date;
  matchedTrades: number;
  targetN: number;
  expectedWeeklyTrades: number;
  forwardScore: number | null;
  verificationPin: boolean;
}

export interface WaitingCandidate {
  winnerId: string;
  instrumentId: string;
  strategyTypeId: string;
  expectedWeeklyTrades: number;
  forwardScore: number | null;
}

export interface AutoBumpConfig {
  minSeatTenureHours: number;
  slowStrategyQuotaFraction: number;
  slowWeeklyTradesThreshold: number;
  slowGoodMinForwardScore: number;
  totalSeats: number;
}

export interface AutoBumpPlan {
  enroll: WaitingCandidate[];
  evict: number[];
  protectedSlow: number[];
  reason: string;
}

export const DEFAULT_AUTO_BUMP_CONFIG: AutoBumpConfig = {
  minSeatTenureHours: 24,
  slowStrategyQuotaFraction: 0.25,
  slowWeeklyTradesThreshold: 5,
  slowGoodMinForwardScore: 0.70,
  totalSeats: 0,
};

interface OccupantScore {
  occupant: SeatOccupant;
  reachedN: boolean;
  withinTenure: boolean;
  progressRate: number;
  isSlow: boolean;
  isGood: boolean;
  slowGoodPending: boolean;
  pinned: boolean;
}

const HOUR_MS = 60 * 60 * 1000;
const AGE_HOURS_EPSILON = 1e-9;

export function planAutoBump(
  occupants: SeatOccupant[],
  waiting: WaitingCandidate[],
  freeSeats: number,
  now: Date,
  cfg: AutoBumpConfig,
): AutoBumpPlan {
  const safeFreeSeats = Math.max(0, Math.floor(finiteOrZero(freeSeats)));
  const safeTotalSeats = Math.max(0, Math.floor(finiteOrZero(cfg.totalSeats)));
  const safeMinTenureHours = Math.max(0, finiteOrZero(cfg.minSeatTenureHours));
  const safeSlowQuotaFraction = Math.max(0, finiteOrZero(cfg.slowStrategyQuotaFraction));
  const safeSlowWeeklyTradesThreshold = finiteOrZero(cfg.slowWeeklyTradesThreshold);
  const safeSlowGoodMinForwardScore = finiteOrZero(cfg.slowGoodMinForwardScore);
  const nowMs = safeDateMs(now);

  const scored = occupants.map((occupant): OccupantScore => {
    const matchedTrades = finiteOrZero(occupant.matchedTrades);
    const targetN = finiteOrZero(occupant.targetN);
    const rawAgeHours = (nowMs - safeDateMs(occupant.enrolledAt)) / HOUR_MS;
    const ageHours = Math.max(AGE_HOURS_EPSILON, finiteOrZero(rawAgeHours));
    const forwardScore = occupant.forwardScore;
    const pinned = occupant.verificationPin === true;

    return {
      occupant,
      reachedN: matchedTrades >= targetN,
      withinTenure: ageHours < safeMinTenureHours,
      // PRD §9.6: bump priority is progress-rate toward N, with epsilon guarding same-timestamp seats.
      progressRate: matchedTrades / ageHours,
      isSlow: finiteOrZero(occupant.expectedWeeklyTrades) <= safeSlowWeeklyTradesThreshold,
      isGood: forwardScore !== null && Number.isFinite(forwardScore) && forwardScore >= safeSlowGoodMinForwardScore,
      slowGoodPending: false,
      pinned,
    };
  }).map((score): OccupantScore => ({
    ...score,
    // AC#3: slow-but-good seats only receive quota protection while still pending N.
    slowGoodPending: score.isSlow && score.isGood && !score.reachedN && !score.pinned,
  }));

  const reserved = Math.ceil(safeSlowQuotaFraction * safeTotalSeats);
  const protectedSlow = scored
    .filter((score) => score.slowGoodPending)
    .sort((a, b) => {
      const scoreDelta = compareDesc(nullableScore(a.occupant.forwardScore), nullableScore(b.occupant.forwardScore));
      if (scoreDelta !== 0) return scoreDelta;
      // AC#3: when scores tie, preserve the slowest slow-good strategies first.
      return compareAsc(finiteOrZero(a.occupant.expectedWeeklyTrades), finiteOrZero(b.occupant.expectedWeeklyTrades));
    })
    .slice(0, reserved)
    .map((score) => score.occupant.benchRowId);
  const protectedSet = new Set(protectedSlow);

  const waitingByPriority = waiting.slice().sort((a, b) => {
    // PRD §9.6: waiting priority uses expected progress-rate, not recency.
    const weeklyDelta = compareDesc(finiteOrZero(a.expectedWeeklyTrades), finiteOrZero(b.expectedWeeklyTrades));
    if (weeklyDelta !== 0) return weeklyDelta;
    return compareDesc(nullableScore(a.forwardScore), nullableScore(b.forwardScore));
  });

  const enroll: WaitingCandidate[] = [];
  const freeSeatEnrollCount = Math.min(safeFreeSeats, waitingByPriority.length);
  enroll.push(...waitingByPriority.slice(0, freeSeatEnrollCount));

  const remainingWaiting = waitingByPriority.slice(freeSeatEnrollCount);
  const evictable = scored
    .filter((score) =>
      // AC#3: tenure floor, reached-N promotion exit, and slow quota all block eviction-for-room.
      !score.withinTenure &&
      !score.reachedN &&
      !score.pinned &&
      !protectedSet.has(score.occupant.benchRowId)
    )
    .sort((a, b) => {
      // PRD §9.6: evict the slowest progress-rate toward N first.
      const progressDelta = compareAsc(a.progressRate, b.progressRate);
      if (progressDelta !== 0) return progressDelta;
      return compareAsc(a.occupant.benchRowId, b.occupant.benchRowId);
    });

  const evictionCount = Math.min(remainingWaiting.length, evictable.length);
  const evict = evictable.slice(0, evictionCount).map((score) => score.occupant.benchRowId);
  enroll.push(...remainingWaiting.slice(0, evictionCount));

  const leftoverWaiting = waitingByPriority.length - enroll.length;
  const pinnedCount = scored.filter((score) => score.pinned).length;
  const reason =
    `free_filled=${freeSeatEnrollCount}; evictions=${evict.length}; ` +
    `protected_slow=${protectedSlow.length}; pinned=${pinnedCount}; leftover_waiting=${leftoverWaiting}`;

  return { enroll, evict, protectedSlow, reason };
}

function safeDateMs(d: Date): number {
  const ms = d.getTime();
  return Number.isFinite(ms) ? ms : 0;
}

function finiteOrZero(v: number): number {
  return Number.isFinite(v) ? v : 0;
}

function nullableScore(v: number | null): number {
  return v === null || !Number.isFinite(v) ? -Infinity : v;
}

function compareAsc(a: number, b: number): number {
  if (a < b) return -1;
  if (a > b) return 1;
  return 0;
}

function compareDesc(a: number, b: number): number {
  if (a > b) return -1;
  if (a < b) return 1;
  return 0;
}
