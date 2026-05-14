/**
 * AccountHealthCell — issue #240 Part A.
 *
 * Renders the prop firm account's broker-truth balance and firm-rule aware
 * drawdown headroom for a Copy Trade row on the Live Trading page. The data
 * source is /api/live/status, which joins prop_farm_accounts + the latest
 * nt_account_snapshots row (PR #209's broker push) and applies the firm DD
 * math in api/src/lib/firm-rules.ts — single source of truth, no firm rules
 * reimplemented here.
 *
 * Carved out as its own component so it does not collide with the parallel
 * #238 agent editing the same Live page rows (`% to TP` math).
 */

import type { AccountHealth } from '@/lib/api';

// Color tier based on % of allowed drawdown consumed (issue #240):
//   <40%   → green  (plenty of headroom)
//   40–70% → yellow (watch this)
//   >70%   → red    (one bad trade and the account is gone)
//
// Pure function so it can be unit-tested if a sibling AccountHealthCell.test
// file lands later. Returns the Tailwind color class for both the percent
// text and the dollar-headroom value.
export function ddTierColor(pct: number | null): {
  text: string;
  badge: string;
  label: 'green' | 'yellow' | 'red' | 'unknown';
} {
  if (pct === null || pct === undefined || Number.isNaN(pct)) {
    return { text: 'text-ralph-muted', badge: 'bg-ralph-bg', label: 'unknown' };
  }
  if (pct >= 0.7) {
    return { text: 'text-red-400', badge: 'bg-red-500/20', label: 'red' };
  }
  if (pct >= 0.4) {
    return { text: 'text-yellow-400', badge: 'bg-yellow-500/20', label: 'yellow' };
  }
  return { text: 'text-ralph-success', badge: 'bg-emerald-500/15', label: 'green' };
}

function formatAge(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  return `${Math.floor(seconds / 3600)}h`;
}

function formatMoney(value: number): string {
  // Compact form for the table cell — no decimals, comma separator.
  // The full precision is in the tooltip / detail view.
  return value.toLocaleString('en-US', { maximumFractionDigits: 0 });
}

interface Props {
  health: AccountHealth | null;
  /** Layout variant — desktop table cell vs. mobile labeled-row. */
  variant?: 'desktop' | 'mobile';
}

export function AccountHealthCell({ health, variant = 'desktop' }: Props) {
  if (!health) {
    // Forward-test rows (no SimCT sim → no PA account) or no snapshot yet.
    return <span className="text-ralph-muted text-xs">&mdash;</span>;
  }

  const ddPct = health.dd_consumed_pct;
  const tier = ddTierColor(ddPct);
  const ddPctDisplay =
    ddPct === null ? null : `${(ddPct * 100).toFixed(0)}%`;
  const ddRemainingDisplay =
    health.drawdown_remaining === null
      ? null
      : `$${formatMoney(health.drawdown_remaining)} left`;

  // Snapshot freshness — flag stale rows so operators see when broker push
  // has gone quiet. Threshold is 5 min per the issue brief (real-time scope).
  const stale = health.snapshot_age_seconds > 5 * 60;

  if (variant === 'mobile') {
    return (
      <div className="flex flex-col items-end gap-0.5">
        <div className="font-mono text-sm text-ralph-text">
          ${formatMoney(health.current_balance)}
        </div>
        {ddPctDisplay && ddRemainingDisplay ? (
          <div className={`text-xs font-mono ${tier.text}`}>
            {ddRemainingDisplay} &middot; {ddPctDisplay} used
          </div>
        ) : (
          <div className="text-xs text-ralph-muted">no firm rule</div>
        )}
        <div
          className={`text-[10px] uppercase tracking-wider ${
            stale ? 'text-yellow-400' : 'text-ralph-muted'
          }`}
          title={`Observed ${health.snapshot_observed_at}`}
        >
          {health.firm} {health.account_size / 1000}K &middot; {formatAge(health.snapshot_age_seconds)}{stale ? ' stale' : ''}
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-col items-end gap-0.5 leading-tight">
      <div className="font-mono text-sm text-ralph-text">
        ${formatMoney(health.current_balance)}
      </div>
      {ddPctDisplay && ddRemainingDisplay ? (
        <div className={`text-xs font-mono ${tier.text}`}>
          {ddRemainingDisplay}
          <span className={`ml-1 inline-block px-1 rounded ${tier.badge}`}>
            {ddPctDisplay}
          </span>
        </div>
      ) : (
        <div className="text-xs text-ralph-muted">no firm rule</div>
      )}
      <div
        className={`text-[10px] font-mono uppercase tracking-wider ${
          stale ? 'text-yellow-400' : 'text-ralph-muted'
        }`}
        title={`${health.firm} ${health.account_size / 1000}K · observed ${health.snapshot_observed_at}`}
      >
        {formatAge(health.snapshot_age_seconds)}{stale ? ' stale' : ''}
      </div>
    </div>
  );
}
