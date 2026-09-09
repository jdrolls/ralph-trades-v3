/**
 * ET calendar-day → UTC bounds for the /api/home/* rollups (issue #1703).
 *
 * Pure TypeScript — no new dependencies. All wall-clock reading goes through
 * Intl.DateTimeFormat with timeZone 'America/New_York', so the bounds are correct
 * across spring-forward (2nd Sunday of March) and fall-back (1st Sunday of
 * November) transitions.
 */

export const ET_TIMEZONE = 'America/New_York';

const MS_PER_MINUTE = 60_000;

const etPartsFormatter = new Intl.DateTimeFormat('en-US', {
  timeZone: ET_TIMEZONE,
  hourCycle: 'h23',
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
});

interface EtWallParts {
  year: number;
  month: number;
  day: number;
  hour: number;
  minute: number;
  second: number;
}

function etWallParts(instant: Date): EtWallParts {
  const parts = etPartsFormatter.formatToParts(instant);
  const read = (type: Intl.DateTimeFormatPart['type']): number => {
    const part = parts.find((p) => p.type === type);
    if (!part) throw new Error(`Intl.DateTimeFormat did not return a "${type}" part`);
    return Number(part.value);
  };
  return {
    year: read('year'),
    month: read('month'),
    day: read('day'),
    hour: read('hour'),
    minute: read('minute'),
    second: read('second'),
  };
}

const pad2 = (n: number): string => String(n).padStart(2, '0');

const ISO_DATE_PATTERN = /^\d{4}-\d{2}-\d{2}$/;

function assertIsoDate(isoDate: string): void {
  if (!ISO_DATE_PATTERN.test(isoDate)) {
    throw new Error(`expected YYYY-MM-DD date string, got: ${JSON.stringify(isoDate)}`);
  }
}

/** The ET calendar date ("YYYY-MM-DD") that this instant falls on. */
export function etDateString(instant: Date): string {
  const wall = etWallParts(instant);
  return `${pad2(wall.year)}-${pad2(wall.month)}-${pad2(wall.day)}`;
}

/** Pure calendar arithmetic on an ET date string — the JS equivalent of SQL `date ± INTERVAL 'n day'`. */
export function addEtDays(isoDate: string, days: number): string {
  assertIsoDate(isoDate);
  const [year, month, day] = isoDate.split('-').map(Number);
  const shifted = new Date(Date.UTC(year, month - 1, day + days));
  return `${pad2(shifted.getUTCFullYear())}-${pad2(shifted.getUTCMonth() + 1)}-${pad2(shifted.getUTCDate())}`;
}

/** Offset (minutes) of ET from UTC at the given instant; negative west of Greenwich. */
export function etOffsetMinutes(instant: Date): number {
  const wall = etWallParts(instant);
  const wallAsUtc = Date.UTC(wall.year, wall.month - 1, wall.day, wall.hour, wall.minute, wall.second);
  return (wallAsUtc - instant.getTime()) / MS_PER_MINUTE;
}

/**
 * The UTC instant of ET midnight (00:00:00 America/New_York) for a calendar date.
 * Fixed-point over the UTC offset so DST transition days resolve exactly — ET midnights
 * never land inside the 2 AM local transition, so two iterations always converge.
 */
export function etMidnightUtc(isoDate: string): Date {
  assertIsoDate(isoDate);
  const [year, month, day] = isoDate.split('-').map(Number);
  const naive = Date.UTC(year, month - 1, day);
  let candidate = naive;
  for (let i = 0; i < 3; i += 1) {
    const offsetMinutes = etOffsetMinutes(new Date(candidate));
    const adjusted = naive - offsetMinutes * MS_PER_MINUTE;
    if (adjusted === candidate) break;
    candidate = adjusted;
  }
  return new Date(candidate);
}

export interface HomeTodayWindows {
  /** ET calendar date of `now`. */
  todayEt: string;
  /** ET calendar date of the day before `now`. */
  yesterdayEt: string;
  /** ET calendar date of the day after `now`. */
  tomorrowEt: string;
  /** Sargable lower bound for the closed-positions scan (inclusive). */
  windowStartUtc: Date;
  /** Sargable upper bound for the closed-positions scan (exclusive). */
  windowEndUtc: Date;
  /**
   * The same bounds as naive `YYYY-MM-DD HH:MM:SS` strings (UTC wall clock) for
   * SQL binding. postgres.js serializes Date params as timestamptz (OID 1184);
   * against `closed_at` (TIMESTAMP WITHOUT TIME ZONE) that cast is session-TZ
   * dependent and can defeat the range scan. Binding the bound as a naive
   * timestamp string keeps the comparison timestamp-vs-timestamp: sargable and
   * independent of the Postgres session timezone (#1703 review finding).
   */
  windowStartUtcText: string;
  windowEndUtcText: string;
}

/**
 * How far the bounded scan reaches beyond the two ET days being aggregated.
 *
 * The SQL keeps the original ET-date grouping expressions
 * (`((closed_at AT TIME ZONE 'America/New_York')::date)`), whose value depends on the
 * server session timezone (prod runs Etc/UTC and closed_at is TIMESTAMP WITHOUT TIME
 * ZONE — the grouping shifts by the ET offset rather than being a true ET date). The
 * window must therefore be a provable superset of every stored timestamp the ET
 * FILTERs can select, under ANY server timezone. Verified worst case: with a UTC
 * session, rows grouping into yesterday/today span [yesterday 19:00Z, tomorrow+1
 * 20:00Z) in stored-wall terms. 3 days of margin on each side of the two-day core
 * covers that with room to spare while still bounding the scan to ~8 days instead of
 * the previous all-history-since-2026-03-25 sweep.
 */
export const WINDOW_START_LAG_DAYS = 3;
export const WINDOW_END_LEAD_DAYS = 3;

/** Format a UTC instant as a naive Postgres timestamp string ('YYYY-MM-DD HH:MM:SS'). */
function toPgTimestamp(d: Date): string {
  return (
    `${pad2(d.getUTCFullYear())}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())} ` +
    `${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())}:${pad2(d.getUTCSeconds())}`
  );
}

export function homeTodayWindows(now: Date): HomeTodayWindows {
  const todayEt = etDateString(now);
  const yesterdayEt = addEtDays(todayEt, -1);
  const tomorrowEt = addEtDays(todayEt, 1);
  const windowStartUtc = etMidnightUtc(addEtDays(yesterdayEt, -WINDOW_START_LAG_DAYS));
  const windowEndUtc = etMidnightUtc(addEtDays(tomorrowEt, WINDOW_END_LEAD_DAYS));
  return {
    todayEt,
    yesterdayEt,
    tomorrowEt,
    windowStartUtc,
    windowEndUtc,
    windowStartUtcText: toPgTimestamp(windowStartUtc),
    windowEndUtcText: toPgTimestamp(windowEndUtc),
  };
}
