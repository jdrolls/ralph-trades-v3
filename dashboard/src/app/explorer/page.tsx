'use client';

import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import Link from 'next/link';
import { api, Winner, WinnerIdentityMatch } from '@/lib/api';
import { PhaseIndicatorsCompact } from '@/components/PhaseIndicators';
import StatusBadge from '@/components/StatusBadge';
import ScoreAgeBadge from '@/components/ScoreAgeBadge';
import ExplorerIdentityMatches, { resolveExternalIdentityMatches } from '@/components/ExplorerIdentityMatches';

export default function ExplorerPage() {
  const router = useRouter();
  const [winners, setWinners] = useState<Winner[]>([]);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState('');
  const [identityMatches, setIdentityMatches] = useState<WinnerIdentityMatch[]>([]);
  const [identityLoading, setIdentityLoading] = useState(false);

  useEffect(() => {
    loadData();
  }, []);

  async function loadData() {
    setLoading(true);
    try {
      const data = await api.winners();
      setWinners(data);
    } catch (error) {
      console.error('Failed to load winners:', error);
    } finally {
      setLoading(false);
    }
  }

  const filteredWinners = winners.filter((w) => {
    if (!search) return true;
    const searchLower = search.toLowerCase();
    return (
      w.id.toLowerCase().includes(searchLower) ||
      w.strategy_type_id.toLowerCase().includes(searchLower) ||
      w.instrument_id.toLowerCase().includes(searchLower) ||
      w.name?.toLowerCase().includes(searchLower)
    );
  });

  useEffect(() => {
    const query = search.trim();
    if (!query) {
      setIdentityMatches([]);
      setIdentityLoading(false);
      return;
    }

    const controller = new AbortController();
    setIdentityLoading(true);
    const timeout = window.setTimeout(async () => {
      try {
        const result = await api.winnerIdentitySearch(query, { signal: controller.signal });
        if (!controller.signal.aborted) setIdentityMatches(result.matches);
      } catch (error) {
        if (!controller.signal.aborted) {
          console.error('Failed to resolve exact strategy identity:', error);
          setIdentityMatches([]);
        }
      } finally {
        if (!controller.signal.aborted) setIdentityLoading(false);
      }
    }, 200);

    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [search]);

  const externalIdentityMatches = resolveExternalIdentityMatches(winners, identityMatches);

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="flex items-center gap-2 text-ralph-muted">
          <div className="w-4 h-4 border-2 border-ralph-accent border-t-transparent rounded-full animate-spin" />
          Loading strategies...
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-ralph-text">Strategy Explorer</h1>
          <p className="text-ralph-muted mt-1">
            Deep dive into validated strategies
          </p>
        </div>
      </div>

      {/* Search */}
      <div className="flex gap-4">
        <div className="relative flex-1 max-w-md">
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search strategies..."
            className="w-full bg-ralph-bg border border-ralph-border rounded-lg px-4 py-2 pl-10 text-sm text-ralph-text placeholder-ralph-muted focus:outline-none focus:ring-1 focus:ring-ralph-accent"
          />
          <span className="absolute left-3 top-1/2 -translate-y-1/2 text-ralph-muted">
            🔍
          </span>
        </div>
        <div className="text-sm text-ralph-muted self-center">
          {filteredWinners.length} listed
          {externalIdentityMatches.length > 0 && ` · ${externalIdentityMatches.length} exact match${externalIdentityMatches.length === 1 ? '' : 'es'}`}
        </div>
      </div>

      {/* Strategy Cards Grid */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
        {filteredWinners.map((winner) => (
          <Link
            key={winner.id}
            href={`/explorer/${winner.id}`}
            className="bg-ralph-card border border-ralph-border rounded-lg p-4 hover:border-ralph-accent/50 transition-colors group"
          >
            <div className="flex items-start justify-between mb-3">
              <div>
                <h3 className="text-sm font-semibold text-ralph-text group-hover:text-ralph-accent transition-colors">
                  {winner.name || `${winner.strategy_type_id}-${winner.instrument_id.replace('.v.0', '')}`}
                </h3>
                <p className="text-xs text-ralph-muted mt-0.5 flex items-center gap-2">
                  <span>{winner.strategy_type_id} on {winner.instrument_id.replace('.v.0', '')}</span>
                  {/* V3.8: Timeframe badge */}
                  <span className={`font-mono px-1.5 py-0.5 rounded text-[10px] ${
                    (winner.required_timeframes?.length ?? 0) > 1
                      ? 'bg-purple-500/20 text-purple-400'
                      : 'bg-ralph-bg text-ralph-muted'
                  }`}>
                    {(winner.required_timeframes?.length ?? 0) > 1
                      ? winner.required_timeframes?.join('+')
                      : winner.base_timeframe || '1m'}
                  </span>
                </p>
              </div>
              <div className="flex flex-col items-end gap-1">
                <PhaseIndicatorsCompact
                  phase1={(winner.phase1_score ?? 0) >= 50}
                  phase2={(winner.phase2_score ?? 0) >= 30}
                  phase3={(winner.phase3_score ?? 0) >= 10}
                  bestSession={winner.best_session}
                  sessionVerdict={winner.session_verdict_kind}
                />
                <ScoreAgeBadge freshScoreAt={winner.fresh_score_at} size="xs" />
              </div>
            </div>

            <div className="grid grid-cols-2 gap-3 mb-3">
              <div>
                <div className="text-xs text-ralph-muted">V5 Score</div>
                <div className="text-lg font-bold text-ralph-accent font-mono">
                  {winner.optimization_score?.toFixed(1) || winner.apex_potential_score?.toFixed(1) || '-'}
                </div>
                {winner.fresh_score != null && (
                  <div className="text-[10px] text-ralph-muted mt-0.5">
                    Fresh: <span className={`font-mono ${
                      winner.fresh_score < 30 ? 'text-red-400'
                        : winner.fresh_score < 50 ? 'text-orange-400'
                        : winner.fresh_score < 70 ? 'text-yellow-400'
                        : 'text-green-400'
                    }`}>{winner.fresh_score.toFixed(1)}</span>
                  </div>
                )}
              </div>
              <div>
                <div className="text-xs text-ralph-muted">Profit</div>
                <div className={`text-lg font-bold font-mono ${winner.net_profit >= 0 ? 'text-ralph-success' : 'text-ralph-error'}`}>
                  ${winner.net_profit?.toLocaleString(undefined, { maximumFractionDigits: 0 }) || '-'}
                </div>
              </div>
              <div>
                <div className="text-xs text-ralph-muted">Sharpe</div>
                <div className="text-sm font-medium text-ralph-text font-mono">
                  {winner.sharpe_ratio?.toFixed(2) || '-'}
                </div>
              </div>
              <div>
                <div className="text-xs text-ralph-muted">Pass Rate</div>
                <div className="text-sm font-medium text-ralph-text font-mono">
                  {winner.apex_pass_rate ? `${(winner.apex_pass_rate * 100).toFixed(0)}%` : '-'}
                </div>
              </div>
            </div>

            {winner.refinement_status && (
              <div className="pt-2 border-t border-ralph-border/50">
                <StatusBadge 
                  status={winner.refinement_status} 
                  improvement={winner.refined_improvement_pct}
                />
              </div>
            )}
          </Link>
        ))}
      </div>

      {externalIdentityMatches.length > 0 && (
        <ExplorerIdentityMatches matches={externalIdentityMatches} />
      )}

      {filteredWinners.length === 0 && externalIdentityMatches.length === 0 && identityLoading && (
        <div className="text-center py-12 text-ralph-muted">Checking exact strategy identity…</div>
      )}

      {filteredWinners.length === 0 && !identityLoading && externalIdentityMatches.length === 0 && (
        <div className="text-center py-12 text-ralph-muted">
          No strategies found matching &quot;{search}&quot;
        </div>
      )}
    </div>
  );
}
