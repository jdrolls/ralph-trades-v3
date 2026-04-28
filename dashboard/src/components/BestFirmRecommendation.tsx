'use client';

import { useEffect, useState } from 'react';
import { api, type BestFirmResponse } from '@/lib/api';
import DiversificationCheck from './DiversificationCheck';

interface BestFirmRecommendationProps {
  winnerId: string;
  isLive: boolean;
  onDeploy: (preselectedAccountId: number | null) => void;
}

const FIRM_TONE: Record<string, { ring: string; bg: string; text: string; chip: string }> = {
  apex:         { ring: 'border-amber-500/40',  bg: 'bg-amber-950/20',  text: 'text-amber-300',  chip: 'bg-amber-500/15 text-amber-300 border-amber-500/30' },
  tradeify:     { ring: 'border-blue-500/40',   bg: 'bg-blue-950/20',   text: 'text-blue-300',   chip: 'bg-blue-500/15 text-blue-300 border-blue-500/30' },
  bulenox:      { ring: 'border-purple-500/40', bg: 'bg-purple-950/20', text: 'text-purple-300', chip: 'bg-purple-500/15 text-purple-300 border-purple-500/30' },
  mffu:         { ring: 'border-pink-500/40',   bg: 'bg-pink-950/20',   text: 'text-pink-300',   chip: 'bg-pink-500/15 text-pink-300 border-pink-500/30' },
  lucid:        { ring: 'border-cyan-500/40',   bg: 'bg-cyan-950/20',   text: 'text-cyan-300',   chip: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/30' },
  blusky:       { ring: 'border-sky-500/40',    bg: 'bg-sky-950/20',    text: 'text-sky-300',    chip: 'bg-sky-500/15 text-sky-300 border-sky-500/30' },
  goat:         { ring: 'border-emerald-500/40', bg: 'bg-emerald-950/20', text: 'text-emerald-300', chip: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30' },
  tradeday:     { ring: 'border-teal-500/40',   bg: 'bg-teal-950/20',   text: 'text-teal-300',   chip: 'bg-teal-500/15 text-teal-300 border-teal-500/30' },
  blueguardian: { ring: 'border-indigo-500/40', bg: 'bg-indigo-950/20', text: 'text-indigo-300', chip: 'bg-indigo-500/15 text-indigo-300 border-indigo-500/30' },
};

const DEFAULT_TONE = { ring: 'border-ralph-border', bg: 'bg-ralph-bg/40', text: 'text-ralph-text', chip: 'bg-ralph-bg text-ralph-muted border-ralph-border' };

function fmtCost(c: BestFirmResponse['recommendation']['cost']): string {
  if (!c) return 'cost data unavailable';
  const evalPart = c.structure === 'monthly' && c.monthly > 0
    ? `$${c.eval}${c.eval !== c.monthly ? ` (then $${c.monthly}/mo)` : '/mo'}`
    : `$${c.eval} one-time`;
  const actPart = c.activation > 0 ? ` + $${c.activation} activation` : '';
  return `${evalPart}${actPart} — ~$${c.total_to_funded.toFixed(0)} to funded`;
}

export default function BestFirmRecommendation({
  winnerId,
  isLive,
  onDeploy,
}: BestFirmRecommendationProps) {
  const [data, setData] = useState<BestFirmResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!winnerId) return;
    let cancelled = false;
    setLoading(true);
    setError(null);
    api
      .winnerBestFirm(winnerId)
      .then((r) => {
        if (cancelled) return;
        setData(r);
        setLoading(false);
      })
      .catch((e) => {
        if (cancelled) return;
        setError(e instanceof Error ? e.message : String(e));
        setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [winnerId]);

  if (loading) {
    return (
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-4 text-sm text-ralph-muted">
        Computing best firm for this winner…
      </div>
    );
  }
  if (error) {
    return (
      <div className="bg-red-950/30 border border-red-500/40 rounded-lg p-3 text-sm text-red-300">
        Best-firm recommendation failed: {error}
      </div>
    );
  }
  if (!data) return null;

  const rec = data.recommendation;
  const tone = FIRM_TONE[rec.firm] ?? DEFAULT_TONE;
  const account = rec.diversification.recommended_account;
  const allRanked = data.ranking.filter((r) => r.firm !== rec.firm).slice(0, 4);

  const passRate = rec.eval_pass_rate != null
    ? `${(rec.eval_pass_rate * 100).toFixed(0)}%`
    : '—';
  const avgDays = rec.eval_avg_days != null
    ? `${rec.eval_avg_days.toFixed(1)}d avg`
    : null;

  return (
    <div className={`border ${tone.ring} ${tone.bg} rounded-lg p-5 space-y-4`}>
      <div className="flex items-start justify-between gap-3 flex-wrap">
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <span className={`text-xs uppercase tracking-wide ${tone.text} font-semibold`}>
              Best firm for this winner
            </span>
            {rec.blocked_reason && (
              <span className="text-xs px-2 py-0.5 rounded border border-yellow-500/40 bg-yellow-950/40 text-yellow-300">
                {rec.blocked_reason}
              </span>
            )}
          </div>
          <div className="flex items-baseline gap-3 flex-wrap">
            <span className={`text-2xl font-bold ${tone.text}`}>
              {rec.firm_label} {rec.account_size >= 1000 ? `${rec.account_size / 1000}K` : rec.account_size}
            </span>
            <span className="font-mono text-ralph-text">
              score {rec.score.toFixed(0)}
            </span>
            <span className="text-sm text-ralph-muted">
              · pass {passRate}
              {avgDays && <> · {avgDays}</>}
            </span>
          </div>
          <div className="text-sm text-ralph-muted">{fmtCost(rec.cost)}</div>
        </div>

        {!isLive && (
          <button
            onClick={() => onDeploy(account?.sim_account_id ?? null)}
            disabled={!account}
            className={`px-4 py-2 rounded-lg text-sm font-medium border ${tone.ring} ${tone.text} hover:bg-ralph-bg/40 disabled:opacity-50 disabled:cursor-not-allowed`}
            title={
              account
                ? `Deploy to ${account.account_name}`
                : `No open ${rec.firm_label} account — purchase one first`
            }
          >
            Deploy to {rec.firm_label}
            {account && ` (${account.sim_account_name})`}
          </button>
        )}
      </div>

      {/* Why this firm */}
      <div>
        <div className="text-xs text-ralph-muted uppercase tracking-wide mb-2">Why</div>
        <ul className="text-sm space-y-1.5">
          {rec.reasons.map((r, i) => (
            <li key={i} className="flex items-start gap-2 text-ralph-text">
              <span className={`shrink-0 mt-1.5 inline-block w-1.5 h-1.5 rounded-full ${tone.text.replace('text-', 'bg-')}`} />
              <span>{r}</span>
            </li>
          ))}
        </ul>
      </div>

      {/* Diversification — embedded for the recommended account */}
      <div>
        <div className="text-xs text-ralph-muted uppercase tracking-wide mb-2">
          Diversification check
          {account && (
            <span className="ml-2 normal-case text-ralph-muted/70">
              · against {account.account_name} ({account.sim_account_name})
            </span>
          )}
        </div>
        {account ? (
          <DiversificationCheck winnerId={winnerId} accountId={account.sim_account_id} />
        ) : (
          <div className="text-xs text-ralph-muted">
            No open {rec.firm_label} prop-farm account — diversification check needs a target.{' '}
            {rec.diversification.open_account_count === 0
              ? 'Purchase an account before deploying.'
              : 'Existing accounts are blown/closed.'}
          </div>
        )}
        {rec.diversification.pivot_reason && (
          <div className="text-xs text-amber-300 mt-2 border-l-2 border-amber-500/40 pl-2">
            {rec.diversification.pivot_reason}
          </div>
        )}
      </div>

      {/* Cost-to-funded breakdown */}
      {rec.cost && (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 pt-2 border-t border-ralph-border/30 text-xs">
          <div>
            <div className="text-ralph-muted uppercase tracking-wide">Eval</div>
            <div className="font-mono text-ralph-text">${rec.cost.eval}{rec.cost.structure === 'monthly' && rec.cost.eval === rec.cost.monthly ? '/mo' : ''}</div>
          </div>
          <div>
            <div className="text-ralph-muted uppercase tracking-wide">Activation</div>
            <div className="font-mono text-ralph-text">{rec.cost.activation > 0 ? `$${rec.cost.activation}` : '—'}</div>
          </div>
          <div>
            <div className="text-ralph-muted uppercase tracking-wide">Monthly</div>
            <div className="font-mono text-ralph-text">{rec.cost.monthly > 0 ? `$${rec.cost.monthly}` : 'one-time'}</div>
          </div>
          <div>
            <div className="text-ralph-muted uppercase tracking-wide">First payout cap</div>
            <div className="font-mono text-ralph-text">${rec.cost.first_payout_cap.toLocaleString()}</div>
          </div>
        </div>
      )}

      {/* Mini ranking — alternates if user wants to override */}
      {allRanked.length > 0 && (
        <details className="text-xs text-ralph-muted">
          <summary className="cursor-pointer hover:text-ralph-text">
            Alternate firms ({allRanked.length})
          </summary>
          <ul className="mt-2 space-y-1">
            {allRanked.map((alt) => {
              const altTone = FIRM_TONE[alt.firm] ?? DEFAULT_TONE;
              return (
                <li key={`${alt.firm}:${alt.account_size}`} className="flex items-center justify-between gap-2 py-1 border-b border-ralph-border/20 last:border-0">
                  <div className="flex items-center gap-2">
                    <span className={`text-xs px-1.5 py-0.5 rounded border ${altTone.chip}`}>
                      {alt.firm_label}
                    </span>
                    <span className="text-ralph-text">
                      {alt.account_size >= 1000 ? `${alt.account_size / 1000}K` : alt.account_size}
                    </span>
                    {alt.headroom_enabled > 0 && (
                      <span className="text-amber-400/80">· {alt.headroom_enabled} live</span>
                    )}
                    {!alt.compatible && (
                      <span className="text-red-400/80">· incompatible</span>
                    )}
                  </div>
                  <div className="flex items-center gap-3 font-mono">
                    <span>score {alt.score.toFixed(0)}</span>
                    <span className="text-ralph-muted">
                      {alt.eval_pass_rate != null ? `${(alt.eval_pass_rate * 100).toFixed(0)}%` : '—'}
                    </span>
                    {alt.cost && (
                      <span className="text-ralph-muted">${alt.cost.total_to_funded.toFixed(0)}</span>
                    )}
                  </div>
                </li>
              );
            })}
          </ul>
        </details>
      )}
    </div>
  );
}
