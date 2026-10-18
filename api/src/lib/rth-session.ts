/**
 * Completed NY RTH session identity for an evidence `input_as_of` instant (#1100).
 *
 * API port of `resolveSessionDate` in `scripts/evidence_velocity_shadow_gate.ts`
 * (the #1099 shadow evaluator). That module cannot be imported here: the API
 * tsconfig is rooted at `src/`, and the script pulls in `postgres` plus the
 * allocator. The semantics are kept identical so the campaign read model and the
 * shadow gate agree on which session a plan represents:
 *   - session existence is witnessed by RTH `live_bars` rows (09:30–16:00 ET);
 *     no holiday calendar is inferred;
 *   - an input on an earlier NY calendar date than the candidate session is
 *     necessarily post-close; on the same date it must be at/after the 16:15 ET
 *     settle margin;
 *   - resolution looks back at most 10 NY calendar days.
 * NY wall-clock reading reuses the DST-correct helpers in `et-day-bounds.ts`.
 */
import { addEtDays, etDateString, etOffsetMinutes } from './et-day-bounds';

/** Same 10-day bound as the shadow gate's resolver. */
export const RTH_SESSION_LOOKBACK_DAYS = 10;
/** 16:15 ET settle margin, in minutes after NY midnight. */
const SETTLE_MARGIN_MINUTES = 16 * 60 + 15;
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

/** NY calendar dates (YYYY-MM-DD) on which a completed RTH session exists. */
export type RthSessionDates = ReadonlySet<string>;

function toInstant(value: unknown): Date | null {
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value;
  if (typeof value !== 'string' || value.trim() === '') return null;
  const instant = new Date(value);
  return Number.isNaN(instant.getTime()) ? null : instant;
}

/** NY calendar date and minutes-after-midnight for an instant; null for unparseable input. */
export function nyWallClock(value: unknown): { date: string; minutes: number } | null {
  const instant = toInstant(value);
  if (!instant) return null;
  const wall = new Date(instant.getTime() + etOffsetMinutes(instant) * 60_000);
  return { date: etDateString(instant), minutes: wall.getUTCHours() * 60 + wall.getUTCMinutes() };
}

/** Validates DB-supplied session dates; a malformed row is a data-contract failure, not a silent skip. */
export function rthSessionDateSet(rows: ReadonlyArray<unknown>): RthSessionDates {
  const dates = rows.map((row) => (row !== null && typeof row === 'object' ? (row as Record<string, unknown>).session_date : row));
  const invalid = dates.find((date) => typeof date !== 'string' || !ISO_DATE.test(date));
  if (invalid !== undefined) throw new Error(`invalid RTH session date row: ${JSON.stringify(invalid)}`);
  return new Set(dates as string[]);
}

/** The completed NY RTH session an `input_as_of` instant represents, or null if unresolved. */
export function resolveCompletedRthSession(inputAsOf: unknown, sessions: RthSessionDates): string | null {
  const local = nyWallClock(inputAsOf);
  if (!local) return null;
  for (let offset = 0; offset < RTH_SESSION_LOOKBACK_DAYS; offset++) {
    const date = addEtDays(local.date, -offset);
    if (!sessions.has(date)) continue;
    if (offset > 0 || local.minutes >= SETTLE_MARGIN_MINUTES) return date;
  }
  return null;
}

/**
 * True only when the NY calendar date is proven to have had no RTH session:
 * a weekend, or a weekday strictly before `now`'s NY date with no RTH bars.
 * The current NY date is never proven (its bars may not exist yet), so a plan
 * input on it stays a counted cycle — fail closed rather than advisory.
 */
export function isProvenNonSessionDate(nyDate: string, sessions: RthSessionDates, now: Date): boolean {
  if (sessions.has(nyDate)) return false;
  const weekday = new Date(`${nyDate}T00:00:00Z`).getUTCDay();
  if (weekday === 0 || weekday === 6) return true;
  return nyDate < etDateString(now);
}
