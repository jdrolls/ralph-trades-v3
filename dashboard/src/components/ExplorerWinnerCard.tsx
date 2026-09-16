import Link from 'next/link';
import type { Winner } from '@/lib/api';
import { PhaseIndicatorsCompact } from '@/components/PhaseIndicators';
import StatusBadge from '@/components/StatusBadge';
import ScoreAgeBadge from '@/components/ScoreAgeBadge';

export default function ExplorerWinnerCard({ winner }: { winner: Winner }) {
  return (
    <Link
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
          <StatusBadge status={winner.refinement_status} improvement={winner.refined_improvement_pct} />
        </div>
      )}
    </Link>
  );
}
