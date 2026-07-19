'use client';

// Issues #40 + #37: pinned "Today" card on the home dashboard.
//
// The single screen that answers "what happened yesterday and what's open right
// now?" without forcing the user to navigate Live → Strategies → Positions →
// Prop-Farm. Powered by /api/home/today, a single rollup that aggregates
// live_positions / live_strategies / prop_farm_accounts.
//
// Issue #37 (3-card row: today's P&L, open positions, active strategies) is a
// strict subset of #40 — those 3 cards live as the top sub-row inside this card.

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { api, HomeToday } from '@/lib/api';

const POLL_MS = 30_000;

// The API serializes yesterday.date as a full JS Date toString
// ("Sat Jul 18 2026 00:00:00 GMT+0000 (...)") — trim to "Sat Jul 18" (#1137).
function formatDayLabel(raw: string): string {
  const d = new Date(raw);
  if (isNaN(d.getTime())) return raw;
  return d.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric', timeZone: 'UTC' });
}

function formatUSD(value: number): string {
  const sign = value < 0 ? '-' : '';
  const abs = Math.abs(value);
  const formatted =
    abs >= 1000
      ? abs.toLocaleString('en-US', { maximumFractionDigits: 0 })
      : abs.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return `${sign}$${formatted}`;
}

function pnlTone(value: number): string {
  if (value > 0) return 'text-green-400';
  if (value < 0) return 'text-red-400';
  return 'text-ralph-text';
}

function formatTimeMST(iso: string | null): string {
  if (!iso) return '—';
  return new Date(iso).toLocaleTimeString('en-US', {
    timeZone: 'America/Denver',
    hour: 'numeric',
    minute: '2-digit',
    hour12: true,
  });
}

function formatDuration(seconds: number): string {
  if (seconds <= 0) return 'Closed';
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
}

function SubsetTile({
  label,
  value,
  tone,
  hint,
  href,
}: {
  label: string;
  value: string;
  tone?: string;
  hint?: string;
  href?: string;
}) {
  const body = (
    <div className="bg-ralph-bg border border-ralph-border rounded-lg p-3 hover:border-ralph-accent/40 transition-colors h-full">
      <div className="text-ralph-muted text-xs uppercase tracking-wide">{label}</div>
      <div className={`text-2xl font-bold font-mono mt-1 ${tone || 'text-ralph-text'}`}>{value}</div>
      {hint && <div className="text-ralph-muted text-xs mt-1">{hint}</div>}
    </div>
  );
  return href ? <Link href={href}>{body}</Link> : body;
}

function Block({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="bg-ralph-bg border border-ralph-border rounded-lg p-3">
      <div className="text-ralph-muted text-xs uppercase tracking-wide mb-2">{title}</div>
      {children}
    </div>
  );
}

export default function TodayCard() {
  const [data, setData] = useState<HomeToday | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      try {
        const result = await api.homeToday();
        if (!cancelled) {
          setData(result);
          setError(null);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : 'Failed to load Today rollup');
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    }
    load();
    const interval = setInterval(load, POLL_MS);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, []);

  if (loading && !data) {
    return (
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-5">
        <div className="text-ralph-muted text-sm">Loading Today rollup…</div>
      </div>
    );
  }

  if (error && !data) {
    return (
      <div className="bg-ralph-card border border-red-500/30 rounded-lg p-5">
        <div className="text-red-400 text-sm font-semibold">Today rollup unavailable</div>
        <div className="text-ralph-muted text-xs mt-1">{error}</div>
        <div className="text-ralph-muted text-xs mt-1">Retrying every 30s.</div>
      </div>
    );
  }

  if (!data) return null;

  const sessionState = data.session.is_open
    ? `Open · ${formatDuration(data.session.seconds_to_close)} to close`
    : data.session.seconds_to_close < 0
      ? 'Closed'
      : `Opens ${formatTimeMST(data.session.start)} MST`;

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-5 space-y-4">
      {/* Title row */}
      <div className="flex items-baseline justify-between flex-wrap gap-2">
        <div>
          <h2 className="text-lg font-semibold text-ralph-text">Today</h2>
          <div className="text-ralph-muted text-xs mt-0.5">
            {data.session.is_open ? (
              <span className="text-green-400">● Session open</span>
            ) : (
              <span className="text-ralph-muted">○ Session closed</span>
            )}
            <span className="ml-2">{sessionState}</span>
          </div>
        </div>
        <div className="text-ralph-muted text-xs">
          As of {formatTimeMST(data.generated_at)} MST
        </div>
      </div>

      {/* Subset row from issue #37 — today's P&L, open positions, active strategies */}
      <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
        <SubsetTile
          label="Today's P&L"
          value={formatUSD(data.today.pnl)}
          tone={pnlTone(data.today.pnl)}
          hint={`realized ${formatUSD(data.today.realized_pnl)} · uPnL ${formatUSD(data.today.unrealized_pnl)}`}
          href="/live"
        />
        <SubsetTile
          label="Open Positions"
          value={String(data.open.count)}
          hint={`notional ${formatUSD(data.open.notional)}`}
          href="/live/positions"
        />
        <SubsetTile
          label="Active Strategies"
          value={String(data.today.active_strategies)}
          hint="enabled live"
          href="/live"
        />
      </div>

      {/* Detail blocks */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
        <Block title={`Yesterday · ${formatDayLabel(data.yesterday.date)}`}>
          <div className={`text-xl font-bold font-mono ${pnlTone(data.yesterday.total_pnl)}`}>
            {formatUSD(data.yesterday.total_pnl)}
          </div>
          <div className="text-ralph-muted text-xs mt-0.5">
            {data.yesterday.trade_count} trades · {data.yesterday.wins}W / {data.yesterday.losses}L
          </div>
          {data.yesterday.per_account.length > 0 ? (
            <ul className="mt-2 space-y-0.5 text-xs">
              {data.yesterday.per_account.map((row) => (
                <li key={row.account_name} className="flex justify-between gap-2">
                  <span className="text-ralph-text truncate">{row.account_name}</span>
                  <span className={`font-mono ${pnlTone(row.pnl)}`}>{formatUSD(row.pnl)}</span>
                </li>
              ))}
            </ul>
          ) : (
            <div className="text-ralph-muted text-xs mt-2">No closed trades yesterday.</div>
          )}
        </Block>

        <Block title="Open Positions">
          <div className="text-xl font-bold font-mono text-ralph-text">{data.open.count}</div>
          <div className="text-ralph-muted text-xs mt-0.5">
            notional {formatUSD(data.open.notional)}
          </div>
          <div className={`text-sm font-mono mt-2 ${pnlTone(data.open.unrealized_pnl)}`}>
            uPnL {formatUSD(data.open.unrealized_pnl)}
          </div>
          <Link
            href="/live/positions"
            className="text-xs text-ralph-accent hover:underline mt-2 inline-block"
          >
            View positions →
          </Link>
        </Block>

        <Block title="Today's Session (ET)">
          <div className="text-sm text-ralph-text font-mono">
            {formatTimeMST(data.session.start)} – {formatTimeMST(data.session.end)} MST
          </div>
          <div className="text-ralph-muted text-xs mt-1">
            {data.session.is_open
              ? `${formatDuration(data.session.seconds_to_close)} to close`
              : data.session.seconds_to_close < 0
                ? 'Session closed for the day'
                : 'Pre-open'}
          </div>
          <div className="mt-2 text-xs">
            <span className="text-ralph-muted">Pre-market check: </span>
            {data.session.pre_market_check.status === 'not_persisted' ? (
              <span className="text-yellow-400" title={data.session.pre_market_check.note}>
                Not persisted
              </span>
            ) : data.session.pre_market_check.status === 'pass' ? (
              <span className="text-green-400">Passed</span>
            ) : data.session.pre_market_check.status === 'fail' ? (
              <span className="text-red-400">Failed</span>
            ) : (
              <span className="text-ralph-muted">Unknown</span>
            )}
          </div>
        </Block>

        <Block title="Active Alerts (24h)">
          <div
            className={`text-xl font-bold font-mono ${
              data.alerts.last_24h > 0 ? 'text-red-400' : 'text-ralph-text'
            }`}
          >
            {data.alerts.last_24h}
          </div>
          <div className="text-ralph-muted text-xs mt-1">
            {data.alerts.blown_accounts_24h} blown · {data.alerts.near_blow_24h} near-blow
          </div>
          <div className="text-ralph-muted text-xs mt-2 leading-snug" title={data.alerts.note}>
            {data.alerts.source === 'derived'
              ? 'Derived from blown accounts + near-limit losses (Telegram log not persisted).'
              : 'From persisted alert log.'}
          </div>
        </Block>

        <Block title="Tomorrow">
          <div className="flex justify-between items-baseline">
            <span className="text-ralph-muted text-xs">Active strategies</span>
            <span className="text-base font-mono text-ralph-text">
              {data.tomorrow.active_strategies}
            </span>
          </div>
          <div className="flex justify-between items-baseline mt-1">
            <span className="text-ralph-muted text-xs">Accounts in eval</span>
            <span className="text-base font-mono text-ralph-text">
              {data.tomorrow.accounts_in_eval}
            </span>
          </div>
          <div className="text-ralph-muted text-xs mt-2">
            Accounts in eval need babysitting daily until pass / blown.
          </div>
        </Block>
      </div>
    </div>
  );
}
