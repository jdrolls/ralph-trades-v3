'use client';

import { useEffect, useState } from 'react';
import { useParams, useRouter } from 'next/navigation';
import Link from 'next/link';
import { api, Winner, Run } from '@/lib/api';
import PhaseIndicators from '@/components/PhaseIndicators';
import StatusBadge from '@/components/StatusBadge';
import SensitivityBars, { SensitivityIndicator } from '@/components/SensitivityBars';

interface RefinementData {
  refinement_status: string;
  sensitivity_scores: Record<string, number>;
  robustness_score: number;
  refined_improvement_pct: number;
  refinement_runs: Run[];
}

export default function ExplorerDetailPage() {
  const params = useParams();
  const router = useRouter();
  const id = params.id as string;

  const [winner, setWinner] = useState<Winner | null>(null);
  const [refinement, setRefinement] = useState<RefinementData | null>(null);
  const [loading, setLoading] = useState(true);
  const [refining, setRefining] = useState(false);

  useEffect(() => {
    loadData();
  }, [id]);

  async function loadData() {
    setLoading(true);
    try {
      const [winnerData, refinementData] = await Promise.all([
        api.winner(id),
        api.getRefinement(id).catch(() => null),
      ]);
      setWinner(winnerData);
      setRefinement(refinementData);
    } catch (error) {
      console.error('Failed to load winner:', error);
    } finally {
      setLoading(false);
    }
  }

  async function handleRefine() {
    setRefining(true);
    try {
      await api.refineWinner(id);
      await loadData();
    } catch (error) {
      console.error('Failed to queue refinement:', error);
    } finally {
      setRefining(false);
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="flex items-center gap-2 text-ralph-muted">
          <div className="w-4 h-4 border-2 border-ralph-accent border-t-transparent rounded-full animate-spin" />
          Loading strategy...
        </div>
      </div>
    );
  }

  if (!winner) {
    return (
      <div className="text-center py-12">
        <h1 className="text-xl text-ralph-text">Strategy not found</h1>
        <Link href="/explorer" className="text-ralph-accent mt-4 inline-block">
          ← Back to Explorer
        </Link>
      </div>
    );
  }

  const canRefine = !winner.refinement_status || winner.refinement_status === 'skipped';

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-4">
          <button
            onClick={() => router.back()}
            className="text-ralph-muted hover:text-ralph-text transition-colors"
          >
            ← Back
          </button>
          <div>
            <h1 className="text-2xl font-bold text-ralph-text">
              {winner.name || `${winner.strategy_type_id}-${winner.instrument_id.replace('.v.0', '')}`}
            </h1>
            <p className="text-ralph-muted text-sm">
              {winner.strategy_type_id} on {winner.instrument_id.replace('.v.0', '')}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-3">
          {winner.refinement_status && (
            <StatusBadge
              status={winner.refinement_status}
              improvement={winner.refined_improvement_pct}
              size="md"
            />
          )}
          {canRefine && (
            <button
              onClick={handleRefine}
              disabled={refining}
              className="px-4 py-2 bg-ralph-accent text-white rounded-lg text-sm font-medium hover:bg-ralph-accent/90 disabled:opacity-50"
            >
              {refining ? 'Queuing...' : 'Refine'}
            </button>
          )}
        </div>
      </div>

      {/* Score Summary */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-8">
            <div>
              <div className="text-xs text-ralph-muted uppercase tracking-wide">Score</div>
              <div className="text-3xl font-bold text-ralph-accent font-mono">
                {winner.optimization_score?.toFixed(1) || winner.apex_potential_score?.toFixed(1) || '-'}
              </div>
            </div>
            <div className="h-12 w-px bg-ralph-border" />
            <PhaseIndicators
              phase1={(winner.apex_phase ?? 0) >= 1}
              phase2={(winner.apex_phase ?? 0) >= 2}
              phase3={(winner.apex_phase ?? 0) >= 3}
              showLabels
              size="lg"
            />
            {winner.refined_improvement_pct && winner.refined_improvement_pct > 0 && (
              <>
                <div className="h-12 w-px bg-ralph-border" />
                <div>
                  <div className="text-xs text-ralph-muted uppercase tracking-wide">Refined</div>
                  <div className="text-xl font-bold text-green-400 font-mono">
                    +{winner.refined_improvement_pct.toFixed(1)}%
                  </div>
                </div>
              </>
            )}
          </div>
          {refinement?.robustness_score !== undefined && (
            <SensitivityIndicator robustness={refinement.robustness_score} />
          )}
        </div>
      </div>

      {/* Main Content Grid */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        {/* Parameters */}
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
          <h3 className="text-sm font-semibold text-ralph-text mb-4">Parameters</h3>
          <div className="space-y-2">
            {winner.parameters && Object.entries(winner.parameters).map(([key, value]) => (
              <div key={key} className="flex justify-between py-1 border-b border-ralph-border/30">
                <span className="text-sm text-ralph-muted font-mono">{key}</span>
                <span className="text-sm text-ralph-text font-mono">{String(value)}</span>
              </div>
            ))}
          </div>
        </div>

        {/* Phase Scores */}
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
          <h3 className="text-sm font-semibold text-ralph-text mb-4">Phase Scores</h3>
          <div className="space-y-4">
            <div>
              <div className="flex justify-between text-sm mb-1">
                <span className="text-ralph-muted">Phase 1 (Sprint)</span>
                <span className="text-blue-400 font-mono">
                  {winner.phase1_score?.toFixed(1) || '-'}
                </span>
              </div>
              <div className="h-2 bg-gray-800 rounded-full overflow-hidden">
                <div
                  className="h-full bg-blue-500 transition-all"
                  style={{ width: `${Math.min(winner.phase1_score || 0, 100)}%` }}
                />
              </div>
            </div>
            <div>
              <div className="flex justify-between text-sm mb-1">
                <span className="text-ralph-muted">Phase 2 (PA)</span>
                <span className="text-green-400 font-mono">
                  {winner.phase2_score?.toFixed(1) || '-'}
                </span>
              </div>
              <div className="h-2 bg-gray-800 rounded-full overflow-hidden">
                <div
                  className="h-full bg-green-500 transition-all"
                  style={{ width: `${Math.min(winner.phase2_score || 0, 100)}%` }}
                />
              </div>
            </div>
            <div>
              <div className="flex justify-between text-sm mb-1">
                <span className="text-ralph-muted">Phase 3 (Income)</span>
                <span className="text-purple-400 font-mono">
                  {winner.phase3_score?.toFixed(1) || '-'}
                </span>
              </div>
              <div className="h-2 bg-gray-800 rounded-full overflow-hidden">
                <div
                  className="h-full bg-purple-500 transition-all"
                  style={{ width: `${Math.min(winner.phase3_score || 0, 100)}%` }}
                />
              </div>
            </div>
            <div>
              <div className="flex justify-between text-sm mb-1">
                <span className="text-ralph-muted">Optimization</span>
                <span className="text-ralph-accent font-mono font-bold">
                  {winner.optimization_score?.toFixed(1) || '-'}
                </span>
              </div>
              <div className="h-2 bg-gray-800 rounded-full overflow-hidden">
                <div
                  className="h-full bg-ralph-accent transition-all"
                  style={{ width: `${Math.min(winner.optimization_score || 0, 100)}%` }}
                />
              </div>
            </div>
          </div>
        </div>

        {/* Performance Metrics */}
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
          <h3 className="text-sm font-semibold text-ralph-text mb-4">Performance Metrics</h3>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <div className="text-xs text-ralph-muted">Net Profit</div>
              <div className={`text-xl font-bold font-mono ${winner.net_profit >= 0 ? 'text-ralph-success' : 'text-ralph-error'}`}>
                ${winner.net_profit?.toLocaleString(undefined, { maximumFractionDigits: 0 }) || '-'}
              </div>
            </div>
            <div>
              <div className="text-xs text-ralph-muted">Sharpe Ratio</div>
              <div className="text-xl font-bold text-ralph-text font-mono">
                {winner.sharpe_ratio?.toFixed(2) || '-'}
              </div>
            </div>
            <div>
              <div className="text-xs text-ralph-muted">Deflated Sharpe</div>
              <div className="text-xl font-bold text-ralph-text font-mono">
                {winner.deflated_sharpe?.toFixed(2) || '-'}
              </div>
            </div>
            <div>
              <div className="text-xs text-ralph-muted">Pass Rate</div>
              <div className="text-xl font-bold text-ralph-text font-mono">
                {winner.apex_pass_rate ? `${(winner.apex_pass_rate * 100).toFixed(0)}%` : '-'}
              </div>
            </div>
          </div>
        </div>

        {/* Risk Metrics */}
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
          <h3 className="text-sm font-semibold text-ralph-text mb-4">Risk Metrics</h3>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <div className="text-xs text-ralph-muted">DSR Confidence</div>
              <div className="text-xl font-bold text-ralph-text font-mono">
                {winner.dsr_confidence ? `${(winner.dsr_confidence * 100).toFixed(0)}%` : '-'}
              </div>
            </div>
            <div>
              <div className="text-xs text-ralph-muted">Trials at Discovery</div>
              <div className="text-xl font-bold text-ralph-text font-mono">
                {winner.trials_at_discovery || '-'}
              </div>
            </div>
            <div>
              <div className="text-xs text-ralph-muted">Avg Days to Pass</div>
              <div className="text-xl font-bold text-ralph-text font-mono">
                {winner.apex_avg_days || '-'}
              </div>
            </div>
            <div>
              <div className="text-xs text-ralph-muted">Contracts</div>
              <div className="text-xl font-bold text-ralph-text font-mono">
                {winner.apex_contracts || '-'}
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* Sensitivity Analysis */}
      {refinement?.sensitivity_scores && Object.keys(refinement.sensitivity_scores).length > 0 && (
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
          <h3 className="text-sm font-semibold text-ralph-text mb-4">
            Sensitivity Analysis
            {refinement.robustness_score && (
              <span className="ml-2 text-xs font-normal text-ralph-muted">
                Robustness: {(refinement.robustness_score * 100).toFixed(0)}%
              </span>
            )}
          </h3>
          <SensitivityBars data={refinement.sensitivity_scores} threshold={0.5} />
        </div>
      )}

      {/* Export Actions */}
      <div className="flex gap-3">
        <a
          href={`${process.env.NEXT_PUBLIC_API_URL || 'http://localhost:4000'}/api/export/ninjascript/${id}`}
          className="px-4 py-2 bg-ralph-bg border border-ralph-border rounded-lg text-sm hover:bg-ralph-card transition-colors"
        >
          Export NinjaScript
        </a>
        <a
          href={`${process.env.NEXT_PUBLIC_API_URL || 'http://localhost:4000'}/api/export/report/${id}`}
          className="px-4 py-2 bg-ralph-bg border border-ralph-border rounded-lg text-sm hover:bg-ralph-card transition-colors"
        >
          Export Report
        </a>
        {winner.run_id && (
          <a
            href={`${process.env.NEXT_PUBLIC_API_URL || 'http://localhost:4000'}/api/trades/${winner.run_id}`}
            className="px-4 py-2 bg-ralph-bg border border-ralph-border rounded-lg text-sm hover:bg-ralph-card transition-colors"
          >
            Download Trades CSV
          </a>
        )}
      </div>
    </div>
  );
}
