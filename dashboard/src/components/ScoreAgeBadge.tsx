'use client';

/**
 * V6 Score Age Badge
 *
 * Marks whether a winner's fresh_score was computed against Databento data
 * (clean) or against pre-migration NinjaTrader data (contaminated).
 *
 * Cutoff: 2026-04-26 15:11 UTC — the timestamp the Databento bulk re-score completed.
 * Anything earlier reflects the contaminated data era and should be visually flagged.
 */

// Single source of truth for the migration cutoff. If/when Tier 4 redefines this,
// edit here and the API's FRESH_CUTOFF in /api/stats/enhanced together.
export const DATABENTO_CUTOFF_ISO = '2026-04-26T15:11:00Z';
export const DATABENTO_CUTOFF_MS = Date.parse(DATABENTO_CUTOFF_ISO);

export type ScoreAgeStatus = 'fresh' | 'stale' | 'unscored';

export function classifyScoreAge(freshScoreAt: string | null | undefined): ScoreAgeStatus {
  if (!freshScoreAt) return 'unscored';
  const ts = Date.parse(freshScoreAt);
  if (!Number.isFinite(ts)) return 'unscored';
  return ts >= DATABENTO_CUTOFF_MS ? 'fresh' : 'stale';
}

interface ScoreAgeBadgeProps {
  freshScoreAt: string | null | undefined;
  size?: 'xs' | 'sm';
  showLabel?: boolean;
}

export default function ScoreAgeBadge({
  freshScoreAt,
  size = 'sm',
  showLabel = true,
}: ScoreAgeBadgeProps) {
  const status = classifyScoreAge(freshScoreAt);

  const styles: Record<ScoreAgeStatus, { bg: string; text: string; border: string; label: string; tooltip: string }> = {
    fresh: {
      bg: 'bg-green-500/15',
      text: 'text-green-400',
      border: 'border-green-500/30',
      label: 'Fresh',
      tooltip: freshScoreAt
        ? `Re-scored on Databento data at ${new Date(freshScoreAt).toLocaleString()}`
        : 'Re-scored on clean Databento data',
    },
    stale: {
      bg: 'bg-gray-500/15',
      text: 'text-gray-400',
      border: 'border-gray-500/30',
      label: 'Stale',
      tooltip: freshScoreAt
        ? `Last scored ${new Date(freshScoreAt).toLocaleString()} — pre-Databento (contaminated era)`
        : 'Pre-Databento score',
    },
    unscored: {
      bg: 'bg-yellow-500/10',
      text: 'text-yellow-400/80',
      border: 'border-yellow-500/20',
      label: 'Unscored',
      tooltip: 'No fresh score has been computed for this winner',
    },
  };

  const s = styles[status];
  const sizing = size === 'xs'
    ? 'px-1.5 py-0.5 text-[10px]'
    : 'px-2 py-0.5 text-xs';

  return (
    <span
      className={`inline-flex items-center gap-1 rounded border font-medium ${sizing} ${s.bg} ${s.text} ${s.border}`}
      title={s.tooltip}
    >
      <span className={`inline-block w-1.5 h-1.5 rounded-full ${
        status === 'fresh' ? 'bg-green-400' : status === 'stale' ? 'bg-gray-400' : 'bg-yellow-400'
      }`} />
      {showLabel && s.label}
    </span>
  );
}
