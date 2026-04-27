'use client';

import { useEffect, useState } from 'react';
import {
  api,
  type DiversificationCheckResult,
  type DiversificationLevel,
  type DiversificationSeverity,
} from '@/lib/api';

interface DiversificationCheckProps {
  winnerId: string;
  accountId: number;
}

const LEVEL_LABEL: Record<DiversificationLevel, string> = {
  exact: 'Exact match',
  high: 'High similarity',
  medium: 'Medium similarity',
  none: 'No overlap',
};

const LEVEL_CLASS: Record<DiversificationLevel, string> = {
  exact: 'bg-red-950/60 text-red-200 border-red-500/60',
  high: 'bg-amber-950/60 text-amber-200 border-amber-500/60',
  medium: 'bg-blue-950/60 text-blue-200 border-blue-500/60',
  none: 'bg-emerald-950/60 text-emerald-200 border-emerald-500/60',
};

const SEVERITY_CLASS: Record<DiversificationSeverity, string> = {
  critical: 'bg-red-950/50 border-red-500/70 text-red-200',
  warning: 'bg-amber-950/50 border-amber-500/70 text-amber-200',
  info: 'bg-blue-950/50 border-blue-500/70 text-blue-200',
};

const SEVERITY_PREFIX: Record<DiversificationSeverity, string> = {
  critical: 'CRITICAL',
  warning: 'WARNING',
  info: 'NOTE',
};

export default function DiversificationCheck({ winnerId, accountId }: DiversificationCheckProps) {
  const [data, setData] = useState<DiversificationCheckResult | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!winnerId || !accountId) {
      setData(null);
      setLoading(false);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    api
      .liveDiversificationCheck(winnerId, accountId)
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
  }, [winnerId, accountId]);

  if (loading) {
    return <div className="text-xs text-ralph-muted">Checking diversification…</div>;
  }
  if (error) {
    return (
      <div className="text-xs text-red-400">
        Diversification check failed: {error}
      </div>
    );
  }
  if (!data) return null;

  const { similarity, account_exposure, warnings } = data;
  const matchSummary = (() => {
    if (similarity.level === 'none') return 'No similar strategies currently live.';
    const exact = similarity.matches.filter((m) => m.match_type === 'exact').length;
    const instr = similarity.matches.filter((m) => m.match_type === 'instrument').length;
    const type = similarity.matches.filter((m) => m.match_type === 'strategy_type').length;
    const parts: string[] = [];
    if (exact) parts.push(`${exact} exact`);
    if (instr) parts.push(`${instr} same-instrument`);
    if (type) parts.push(`${type} same-type`);
    return parts.join(', ');
  })();

  return (
    <div className="space-y-2">
      <div className="flex items-center gap-2">
        <span
          className={`inline-flex items-center px-2 py-0.5 rounded border text-xs font-semibold ${LEVEL_CLASS[similarity.level]}`}
        >
          {LEVEL_LABEL[similarity.level]}
        </span>
        <span className="text-xs text-ralph-muted">{matchSummary}</span>
      </div>

      {similarity.matches.length > 0 && (
        <ul className="text-xs text-ralph-muted space-y-1 border border-ralph-border rounded p-2 bg-ralph-bg/40 max-h-32 overflow-y-auto">
          {similarity.matches.map((m) => (
            <li key={m.live_strategy_id} className="flex items-start gap-2">
              <span
                className={`shrink-0 mt-0.5 inline-block w-1.5 h-1.5 rounded-full ${
                  m.match_type === 'exact'
                    ? 'bg-red-400'
                    : m.match_type === 'instrument'
                    ? 'bg-amber-400'
                    : 'bg-blue-400'
                }`}
              />
              <span className="text-ralph-text">
                {m.winner_name}{' '}
                <span className="text-ralph-muted">
                  ({m.strategy_type} · {m.instrument.replace('.v.0', '')})
                </span>{' '}
                <span className="text-ralph-muted">on {m.account_name}</span>
              </span>
            </li>
          ))}
        </ul>
      )}

      {account_exposure && (
        <div className="text-xs text-ralph-muted border border-ralph-border rounded p-2 bg-ralph-bg/40">
          <div className="text-ralph-text">
            {account_exposure.account_name}: {account_exposure.enabled_count}{' '}
            enabled{' '}
            {account_exposure.enabled_count === 1 ? 'strategy' : 'strategies'}
          </div>
          {account_exposure.instruments.length > 0 && (
            <div>
              Instruments:{' '}
              {account_exposure.instruments.map((i) => i.replace('.v.0', '')).join(', ')}
            </div>
          )}
          {account_exposure.strategy_types.length > 0 && (
            <div>Types: {account_exposure.strategy_types.join(', ')}</div>
          )}
        </div>
      )}

      {warnings.map((w, i) => (
        <div
          key={i}
          className={`text-xs rounded border px-2 py-2 ${SEVERITY_CLASS[w.severity]}`}
          role={w.severity === 'critical' ? 'alert' : 'status'}
        >
          <div className="font-semibold">{SEVERITY_PREFIX[w.severity]}</div>
          <div className="mt-0.5">{w.message}</div>
          {w.reference && (
            <div className="mt-1 text-[11px] opacity-80">ref: {w.reference}</div>
          )}
        </div>
      ))}
    </div>
  );
}
