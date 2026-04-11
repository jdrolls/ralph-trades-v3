// V4.1.10: Relative-time helper for the Leaderboard "Updated" column.
//
// Freshness buckets (age since last validation):
//   <24h   green   — validated against current data today
//   <7d    yellow  — less than a week old
//   <30d   amber   — between a week and a month old
//   ≥30d   red     — stale, overdue for refresh

export type FreshnessBucket = 'fresh' | 'recent' | 'aging' | 'stale';

export interface RelativeTimeResult {
  label: string;          // e.g. "2h ago", "3d ago"
  bucket: FreshnessBucket;
  colorClass: string;     // Tailwind text color class
  ageMs: number;          // milliseconds since the timestamp
}

const MINUTE = 60 * 1000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;
const WEEK = 7 * DAY;

/**
 * Format a timestamp as a short relative time string with a freshness bucket.
 * Returns null if the timestamp is missing or invalid.
 */
export function formatRelativeTime(timestamp: string | null | undefined): RelativeTimeResult | null {
  if (!timestamp) return null;
  // Treat naive UTC timestamps (no tz info) as UTC.
  const normalized = /[zZ]|[+-]\d{2}:?\d{2}$/.test(timestamp) ? timestamp : `${timestamp}Z`;
  const then = new Date(normalized).getTime();
  if (Number.isNaN(then)) return null;

  const now = Date.now();
  const ageMs = Math.max(0, now - then);

  let label: string;
  if (ageMs < MINUTE) {
    label = 'just now';
  } else if (ageMs < HOUR) {
    label = `${Math.floor(ageMs / MINUTE)}m ago`;
  } else if (ageMs < DAY) {
    label = `${Math.floor(ageMs / HOUR)}h ago`;
  } else if (ageMs < WEEK) {
    label = `${Math.floor(ageMs / DAY)}d ago`;
  } else if (ageMs < 30 * DAY) {
    label = `${Math.floor(ageMs / WEEK)}w ago`;
  } else {
    label = `${Math.floor(ageMs / (30 * DAY))}mo ago`;
  }

  let bucket: FreshnessBucket;
  let colorClass: string;
  if (ageMs < DAY) {
    bucket = 'fresh';
    colorClass = 'text-green-400';
  } else if (ageMs < 7 * DAY) {
    bucket = 'recent';
    colorClass = 'text-yellow-400';
  } else if (ageMs < 30 * DAY) {
    bucket = 'aging';
    colorClass = 'text-amber-500';
  } else {
    bucket = 'stale';
    colorClass = 'text-red-400';
  }

  return { label, bucket, colorClass, ageMs };
}
