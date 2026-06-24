'use client';

import { useEffect, useState } from 'react';
import { useParams, useRouter } from 'next/navigation';
import Link from 'next/link';
import { api, Winner, Run, SimAccountEntry, EnableStrategyConfig, WinnerFirmScore, CandidateEntry, CandidateGates } from '@/lib/api';
import EnableLiveModal from '@/components/EnableLiveModal';
import GatePipeline from '@/components/GatePipeline';
import BestFirmRecommendation from '@/components/BestFirmRecommendation';
import PhaseIndicators from '@/components/PhaseIndicators';
import StatusBadge from '@/components/StatusBadge';
import SensitivityBars, { SensitivityIndicator } from '@/components/SensitivityBars';
import AboutStrategy from '@/components/AboutStrategy';
import TrustBanner from '@/components/TrustBanner';
import ActionRecommendations from '@/components/ActionRecommendations';
import ScoreAgeBadge, { classifyScoreAge } from '@/components/ScoreAgeBadge';
import { SimpleTooltip } from '@/components/Tooltip';
import { METRIC_TOOLTIPS } from '@/lib/tooltips';

interface RefinementData {
  refinement_status: string;
  sensitivity_scores: Record<string, number>;
  robustness_score: number;
  refined_improvement_pct: number;
  refinement_runs: Run[];
}

// Use relative URLs - Next.js rewrites proxy /api/* to the Hono API server
const API_URL = '';

// #774: the candidate endpoint returns one row per (winner, firm). Session edge,
// daily frequency, forward-test graduation and execution-verified are winner-level
// (identical across firm rows); news-safe and contract-compatible vary by firm. To
// render ONE gate pipeline for the strategy, take the winner-level gates from the
// first row and aggregate the firm-varying booleans to "true on at least one firm"
// (true ranked above false above null/unknown). Returns null when the winner has no
// candidate rows yet (no winner_firm_scores — e.g. a brand-new winner).
function aggBool(vals: (boolean | null)[]): boolean | null {
  if (vals.some((v) => v === true)) return true;
  if (vals.some((v) => v === false)) return false;
  return null;
}

function deriveWinnerGates(
  entries: CandidateEntry[]
): { gates: CandidateGates; firmCount: number } | null {
  if (!entries.length) return null;
  const base = entries[0].gates;
  return {
    gates: {
      ...base,
      execution_verified: aggBool(entries.map((e) => e.gates.execution_verified)),
      news_safe: aggBool(entries.map((e) => e.gates.news_safe)),
      contract_compatible: aggBool(entries.map((e) => e.gates.contract_compatible)),
    },
    firmCount: entries.length,
  };
}

export default function ExplorerDetailPage() {
  const params = useParams();
  const router = useRouter();
  const id = params.id as string;

  const [winner, setWinner] = useState<Winner | null>(null);
  const [refinement, setRefinement] = useState<RefinementData | null>(null);
  const [loading, setLoading] = useState(true);
  const [refining, setRefining] = useState(false);
  const [accounts, setAccounts] = useState<SimAccountEntry[]>([]);
  const [firmScores, setFirmScores] = useState<WinnerFirmScore[]>([]);
  const [firmScoresLoading, setFirmScoresLoading] = useState(false);
  // #774: gate-pipeline data derived from #772's candidate gates object.
  const [gateData, setGateData] = useState<{ gates: CandidateGates; firmCount: number } | null>(null);
  const [showEnableModal, setShowEnableModal] = useState(false);
  const [preselectedAccountId, setPreselectedAccountId] = useState<number | null>(null);
  const [isLive, setIsLive] = useState(false);
  const [enableError, setEnableError] = useState<string | null>(null);

  useEffect(() => {
    loadData();
  }, [id]);

  async function loadData() {
    setLoading(true);
    setGateData(null); // reset so a prior winner's pipeline doesn't flash on nav
    try {
      const [winnerData, refinementData, accountsData] = await Promise.all([
        api.winner(id),
        api.getRefinement(id).catch(() => null),
        api.liveAccounts().catch(() => [] as SimAccountEntry[]),
      ]);
      setWinner(winnerData);
      setRefinement(refinementData);
      setAccounts(accountsData);
      setIsLive(!!winnerData.live_enabled);

      // Load firm scores in background (non-blocking)
      setFirmScoresLoading(true);
      api.winnerFirmScores(id)
        .then((scores) => setFirmScores(scores))
        .catch(() => setFirmScores([]))
        .finally(() => setFirmScoresLoading(false));

      // #774: load the candidate gates for this winner (one row per firm at the
      // default 50k grain). Non-blocking — the pipeline is additive, and not every
      // winner has candidate rows (only those with winner_firm_scores).
      api.candidateLeaderboard({ winner_id: id, account_size: 50000, limit: 50 })
        .then((res) => setGateData(deriveWinnerGates(res.candidates)))
        .catch((err) => {
          // Distinguish a real endpoint outage from a winner with no candidate
          // rows: both render the "not available yet" notice, but only the former
          // should leave a trace. Mirrors the outer loadData console.error.
          console.error('Failed to load gate pipeline:', err);
          setGateData(null);
        });
    } catch (error) {
      console.error('Failed to load winner:', error);
    } finally {
      setLoading(false);
    }
  }

  async function handleEnableLive(winnerId: string, config: EnableStrategyConfig) {
    try {
      setEnableError(null);
      await api.liveEnableStrategy(winnerId, config);
      setShowEnableModal(false);
      setIsLive(true);
    } catch (err: any) {
      setEnableError(err.message || 'Failed to enable strategy');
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
  const symbol = winner.instrument_symbol || winner.instrument_id.replace('.v.0', '');

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4">
        <div className="flex items-center gap-4">
          <button
            onClick={() => router.back()}
            className="text-ralph-muted hover:text-ralph-text transition-colors"
          >
            ← Back
          </button>
          <div>
            <h1 className="text-2xl font-bold text-ralph-text">
              {winner.name || `${winner.strategy_type_id}-${symbol}`}
            </h1>
            <p className="text-ralph-muted text-sm">
              {winner.strategy_name || winner.strategy_type_id} on {symbol}
              {winner.instrument_family && (
                <span className="ml-2 text-xs px-2 py-0.5 bg-ralph-bg rounded">
                  {winner.instrument_family}
                </span>
              )}
              {/* V3.8: Timeframe badge */}
              <span className={`ml-2 text-xs px-2 py-0.5 rounded font-mono ${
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
          {isLive ? (
            <Link
              href="/live/strategies"
              className="px-4 py-2 bg-green-500/20 text-green-400 border border-green-500/30 rounded-lg text-sm font-medium hover:bg-green-500/30"
            >
              Live
            </Link>
          ) : (
            <button
              onClick={() => setShowEnableModal(true)}
              className="px-4 py-2 text-green-400 border border-green-500/30 rounded-lg text-sm font-medium hover:bg-green-500/10"
            >
              Add to Live
            </button>
          )}
        </div>
      </div>

      {/* Enable Live Error */}
      {enableError && (
        <div className="bg-red-900/20 border border-red-500 rounded-lg p-3 text-red-400 text-sm">
          {enableError}
          <button onClick={() => setEnableError(null)} className="ml-2 underline">dismiss</button>
        </div>
      )}

      {/* Trust Banner - Phase 3 */}
      <TrustBanner winner={winner} />

      {/* V6: Discovery vs Databento gap — shows what cleaning the data changed */}
      <DataTruthCard winner={winner} />

      {/* #774: Gate Pipeline — the strategy's journey through the criteria we
          currently gate on (session / daily / forward-test / exec-verified /
          news / contract). First-class section; the legacy phase bars below are
          demoted to the "Discovery" stage. Rendered only when the winner has
          candidate gate data (no winner_firm_scores → quiet "not yet" notice). */}
      {gateData ? (
        <GatePipeline gates={gateData.gates} firmCount={gateData.firmCount} />
      ) : (
        <div className="bg-ralph-card border border-ralph-border/50 rounded-lg p-4 text-sm text-ralph-muted">
          Gate pipeline not available yet — this winner has no firm-scored candidate
          rows. It will appear once the multi-firm scorer runs.
        </div>
      )}

      {/* Issue #42: best firm recommendation — placed above Enable Live so the
          one-click deploy button is the first thing the operator sees. */}
      <BestFirmRecommendation
        winnerId={winner.id}
        isLive={isLive}
        onDeploy={(accountId) => {
          setPreselectedAccountId(accountId);
          setShowEnableModal(true);
        }}
      />

      {/* Hero Score Card - Redesigned for Phase 4 */}
      {/* #774: demoted to the "Discovery" stage of the gate pipeline above — the
          legacy phase1/2/3 V5 scores are how the strategy was first surfaced, not
          the whole story. */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-6">
        <div className="flex items-center gap-2 mb-4 pb-3 border-b border-ralph-border/30">
          <span className="text-xs font-semibold uppercase tracking-wide text-ralph-muted">
            Discovery Stage
          </span>
          <span className="text-[11px] text-ralph-muted/60">
            Legacy V5 phase scores — how this strategy was first surfaced. See the Gate
            Pipeline above for its current validation.
          </span>
        </div>
        <div className="flex flex-col lg:flex-row lg:items-center gap-6">
          {/* Score with context */}
          <div className="flex items-center gap-6">
            <div className="text-center">
              <div className="text-4xl font-bold text-ralph-accent font-mono">
                {winner.optimization_score?.toFixed(1) || winner.apex_potential_score?.toFixed(1) || '-'}
              </div>
              <div className="text-xs text-ralph-muted uppercase tracking-wide mt-1">
                V5 Score
              </div>
              <div className="text-xs text-ralph-muted mt-1">
                Range: 0-100
              </div>
            </div>

            <div className="h-16 w-px bg-ralph-border hidden lg:block" />
          </div>

          {/* V5 Scoring Bars */}
          <div className="flex-1 space-y-3">
            <div className="flex items-center gap-2">
              <span className="text-xs text-ralph-muted w-24">Eval Pass</span>
              <div className="flex-1 h-3 bg-gray-800 rounded-full overflow-hidden">
                <div
                  className="h-full bg-blue-500 transition-all duration-500"
                  style={{ width: `${Math.min(winner.phase1_score || 0, 100)}%` }}
                />
              </div>
              <span className="text-xs text-blue-400 font-mono w-12 text-right">
                {winner.phase1_score?.toFixed(0) ?? '-'}%
              </span>
            </div>
            <div className="flex items-center gap-2">
              <span className="text-xs text-ralph-muted w-24">PA Survival</span>
              <div className="flex-1 h-3 bg-gray-800 rounded-full overflow-hidden">
                <div
                  className="h-full bg-green-500 transition-all duration-500"
                  style={{ width: `${Math.min(winner.phase2_score || 0, 100)}%` }}
                />
              </div>
              <span className="text-xs text-green-400 font-mono w-12 text-right">
                {winner.phase2_score?.toFixed(0) ?? '-'}%
              </span>
            </div>
            <div className="flex items-center gap-2">
              <span className="text-xs text-ralph-muted w-24">Payout Cycles</span>
              <div className="flex-1 h-3 bg-gray-800 rounded-full overflow-hidden">
                <div
                  className="h-full bg-purple-500 transition-all duration-500"
                  style={{ width: `${Math.min((winner.phase3_score || 0) * 10, 100)}%` }}
                />
              </div>
              <span className="text-xs text-purple-400 font-mono w-12 text-right">
                {winner.phase3_score != null ? (winner.phase3_score / 10).toFixed(1) : '-'}
              </span>
            </div>
          </div>

          {/* Phase Indicators & Robustness */}
          <div className="flex flex-col items-end gap-2">
            <PhaseIndicators
              phase1={(winner.phase1_score ?? 0) >= 50}
              phase2={(winner.phase2_score ?? 0) >= 30}
              phase3={(winner.phase3_score ?? 0) >= 10}
              showLabels
              size="lg"
            />
            {(refinement?.robustness_score !== undefined || winner.robustness_score !== undefined) && (
              <SensitivityIndicator robustness={refinement?.robustness_score ?? winner.robustness_score ?? 0} />
            )}
          </div>
        </div>

        {/* Refined improvement */}
        {winner.refined_improvement_pct && winner.refined_improvement_pct > 0 && (
          <div className="mt-4 pt-4 border-t border-ralph-border/30 flex items-center gap-2">
            <span className="text-xs text-ralph-muted">Refinement improved score by</span>
            <span className="text-green-400 font-bold font-mono">
              +{winner.refined_improvement_pct.toFixed(1)}%
            </span>
          </div>
        )}
      </div>

      {/* Main Content Grid - Responsive */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Left Column - About Strategy (spans 2 cols on lg) */}
        <div className="lg:col-span-2 space-y-6">
          {/* About Strategy - Phase 2 */}
          <AboutStrategy winner={winner} />

          {/* Firm Scores Comparison */}
          <FirmScoresCard
            firmScores={firmScores}
            loading={firmScoresLoading}
            winner={winner}
          />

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
        </div>

        {/* Right Column - Metrics & Actions */}
        <div className="space-y-6">
          {/* Performance Metrics - Enhanced */}
          <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
            <h3 className="text-sm font-semibold text-ralph-text mb-4">Performance Metrics</h3>
            <div className="space-y-3">
              <MetricRow
                label="Net Profit"
                value={winner.net_profit}
                format="currency"
                positive={winner.net_profit >= 0}
                tooltip={METRIC_TOOLTIPS.net_profit?.description}
              />
              <MetricRow
                label="Sharpe Ratio"
                value={winner.sharpe_ratio}
                format="number"
                decimals={2}
                tooltip={METRIC_TOOLTIPS.sharpe_ratio?.description}
              />
              <MetricRow
                label="Deflated Sharpe"
                value={winner.deflated_sharpe}
                format="number"
                decimals={2}
                tooltip={METRIC_TOOLTIPS.sharpe_ratio?.description}
              />
              <MetricRow
                label="Profit Factor"
                value={winner.profit_factor}
                format="number"
                decimals={2}
                tooltip={METRIC_TOOLTIPS.profit_factor?.description}
              />
              <MetricRow
                label="Win Rate"
                value={winner.win_rate}
                format="percent"
                tooltip={METRIC_TOOLTIPS.win_rate?.description}
              />
              <MetricRow
                label="Pass Rate"
                value={winner.apex_pass_rate}
                format="percent"
                suffix={winner.trials_at_discovery ? `(N=${winner.trials_at_discovery})` : undefined}
                tooltip={METRIC_TOOLTIPS.apex_pass_rate?.description}
              />
            </div>
          </div>

          {/* Risk Metrics - Enhanced */}
          <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
            <h3 className="text-sm font-semibold text-ralph-text mb-4">Risk Metrics</h3>
            <div className="space-y-3">
              <MetricRow
                label="Max Drawdown"
                value={winner.max_drawdown}
                format="currency"
                positive={false}
                tooltip={METRIC_TOOLTIPS.max_drawdown?.description}
              />
              <MetricRow
                label="Total Trades"
                value={winner.total_trades}
                format="integer"
                warning={(winner.total_trades ?? 0) < 100 ? 'Low sample size' : undefined}
              />
              <MetricRow
                label="Eval Avg Days"
                value={winner.apex_phase1_avg_days}
                format="number"
                decimals={1}
                suffix="days"
                tooltip="Average days to pass Apex evaluation (profit target + drawdown)"
              />
              <MetricRow
                label="PA Avg Days"
                value={winner.apex_phase2_avg_days}
                format="number"
                decimals={1}
                suffix="days"
                tooltip="Average days before PA account failure or payout"
              />
              <MetricRow
                label="PA Sim Days"
                value={winner.apex_phase3_avg_days}
                format="number"
                decimals={1}
                suffix="days"
                tooltip="Total days in PA sustainability simulation"
              />
              <MetricRow
                label="Contracts"
                value={winner.apex_contracts}
                format="number"
                decimals={1}
              />
              <MetricRow
                label="DSR Confidence"
                value={winner.dsr_confidence}
                format="percent"
              />
            </div>
          </div>

          {/* Backtest Period */}
          {(winner.backtest_start || winner.backtest_end) && (
            <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
              <h3 className="text-sm font-semibold text-ralph-text mb-3">Backtest Period</h3>
              <div className="text-sm text-ralph-muted">
                {winner.backtest_start && new Date(winner.backtest_start).toLocaleDateString()}
                {' → '}
                {winner.backtest_end && new Date(winner.backtest_end).toLocaleDateString()}
              </div>
            </div>
          )}

          {/* Action Recommendations - Phase 4 */}
          <ActionRecommendations winner={winner} apiUrl={API_URL} onRefineSuccess={loadData} />
        </div>
      </div>

      {/* Enable Live Modal */}
      {showEnableModal && winner && (
        <EnableLiveModal
          winner={{ id: winner.id, name: winner.name, contract_size: winner.contract_size, instrument_id: winner.instrument_id, max_drawdown: winner.max_drawdown }}
          accounts={accounts}
          defaultAccountId={preselectedAccountId}
          onClose={() => {
            setShowEnableModal(false);
            setPreselectedAccountId(null);
          }}
          onEnable={handleEnableLive}
        />
      )}
    </div>
  );
}

// V6: Data Truth Card — surfaces the gap between the original NT-era discovery score
// and the Databento-era fresh re-score. Same 0-100 scale, same formula, different data
// (clean vs. contaminated). The delta tells you whether the strategy held up after
// the data migration. Skipped entirely when there's no fresh score yet.
function DataTruthCard({ winner }: { winner: Winner }) {
  const discovery = winner.apex_potential_score;
  const fresh = winner.fresh_score;
  const ageStatus = classifyScoreAge(winner.fresh_score_at);

  // No fresh score → render a quiet "not yet re-scored" notice instead of dead space
  if (fresh == null || discovery == null) {
    return (
      <div className="bg-ralph-card border border-ralph-border/50 rounded-lg p-4 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
        <div className="flex items-center gap-3 flex-wrap">
          <ScoreAgeBadge freshScoreAt={winner.fresh_score_at} />
          <span className="text-sm text-ralph-muted">
            {fresh == null
              ? 'No Databento re-score yet for this winner'
              : 'Discovery score unavailable for comparison'}
          </span>
        </div>
        {discovery != null && (
          <div className="text-left sm:text-right">
            <div className="text-xs text-ralph-muted">Discovery (NT-era)</div>
            <div className="font-mono text-ralph-text">{Number(discovery).toFixed(1)}</div>
          </div>
        )}
      </div>
    );
  }

  const delta = fresh - discovery;
  const deltaPct = discovery !== 0 ? (delta / discovery) * 100 : 0;
  const deltaTone =
    delta > 2 ? 'text-green-400'
    : delta < -10 ? 'text-red-400'
    : delta < -2 ? 'text-orange-400'
    : 'text-ralph-muted';
  const arrow = delta > 0 ? '↑' : delta < 0 ? '↓' : '→';

  function tierColor(score: number): string {
    if (score < 30) return 'text-red-400';
    if (score < 50) return 'text-orange-400';
    if (score < 70) return 'text-yellow-400';
    return 'text-green-400';
  }

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-5">
      <div className="flex items-center justify-between mb-4">
        <div>
          <h3 className="text-sm font-semibold text-ralph-text">Data Truth: Discovery vs Databento</h3>
          <p className="text-xs text-ralph-muted mt-0.5">
            Same V5 formula, two data eras — the delta is what cleaning the data changed.
          </p>
        </div>
        <ScoreAgeBadge freshScoreAt={winner.fresh_score_at} />
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 items-center">
        {/* Discovery (contaminated) */}
        <div>
          <div className="text-xs text-ralph-muted uppercase tracking-wide mb-1">
            Discovery
          </div>
          <div className={`text-3xl font-mono font-bold ${tierColor(Number(discovery))}`}>
            {Number(discovery).toFixed(1)}
          </div>
          <div className="text-[10px] text-ralph-muted mt-1">
            NT-era data · original score, never overwritten
          </div>
        </div>

        {/* Delta */}
        <div className="sm:text-center sm:border-l sm:border-r border-ralph-border/40 sm:px-2 border-t border-b sm:border-t-0 sm:border-b-0 py-2 sm:py-0">
          <div className="text-xs text-ralph-muted uppercase tracking-wide mb-1">Δ</div>
          <div className={`text-2xl font-mono font-bold ${deltaTone}`}>
            {arrow} {delta > 0 ? '+' : ''}{delta.toFixed(1)}
          </div>
          <div className={`text-[10px] mt-1 ${deltaTone}`}>
            {deltaPct > 0 ? '+' : ''}{deltaPct.toFixed(1)}% vs discovery
          </div>
        </div>

        {/* Databento (fresh) */}
        <div className="sm:text-right">
          <div className="text-xs text-ralph-muted uppercase tracking-wide mb-1">
            Databento
          </div>
          <div className={`text-3xl font-mono font-bold ${tierColor(Number(fresh))}`}>
            {Number(fresh).toFixed(1)}
          </div>
          <div className="text-[10px] text-ralph-muted mt-1">
            {winner.fresh_score_at
              ? `Re-scored ${new Date(winner.fresh_score_at).toLocaleDateString()}`
              : 'Post-migration fresh score'}
          </div>
        </div>
      </div>

      {ageStatus === 'stale' && (
        <div className="mt-3 pt-3 border-t border-orange-500/20 text-xs text-orange-400">
          ⚠ Fresh score is from before the Databento migration cutoff. Treat as suspect until re-scored.
        </div>
      )}
      {delta < -20 && (
        <div className="mt-3 pt-3 border-t border-red-500/20 text-xs text-red-400">
          ⚠ Score dropped {Math.abs(delta).toFixed(1)} points on clean data — strategy may have been
          overfit to artifacts in the NT-era feed.
        </div>
      )}
    </div>
  );
}

// Helper component for metric rows
function MetricRow({
  label,
  value,
  format,
  decimals = 2,
  positive,
  suffix,
  tooltip,
  warning,
}: {
  label: string;
  value: number | null | undefined;
  format: 'currency' | 'percent' | 'number' | 'integer';
  decimals?: number;
  positive?: boolean;
  suffix?: string;
  tooltip?: string;
  warning?: string;
}) {
  const formatValue = () => {
    if (value === null || value === undefined) return '-';
    
    switch (format) {
      case 'currency':
        return `$${value.toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
      case 'percent':
        return `${(value * 100).toFixed(0)}%`;
      case 'integer':
        return value.toLocaleString(undefined, { maximumFractionDigits: 0 });
      case 'number':
      default:
        return value.toFixed(decimals);
    }
  };

  const valueColor = positive === true ? 'text-ralph-success' 
    : positive === false ? 'text-ralph-error'
    : 'text-ralph-text';

  return (
    <div className="flex justify-between items-center py-1 border-b border-ralph-border/20 last:border-0">
      <span className="text-sm text-ralph-muted flex items-center gap-1">
        {label}
        {tooltip && (
          <SimpleTooltip content={tooltip}>
            <span className="text-xs text-ralph-muted/50 cursor-help">ⓘ</span>
          </SimpleTooltip>
        )}
      </span>
      <div className="flex items-center gap-2">
        <span className={`text-sm font-mono ${valueColor}`}>
          {formatValue()}
          {suffix && <span className="text-ralph-muted ml-1">{suffix}</span>}
        </span>
        {warning && (
          <span className="text-xs text-yellow-400" title={warning}>⚠</span>
        )}
      </div>
    </div>
  );
}

// Firm Scores comparison card
function FirmScoresCard({
  firmScores,
  loading,
  winner,
}: {
  firmScores: WinnerFirmScore[];
  loading: boolean;
  winner: Winner;
}) {
  // Fixed display order for the comparison table. Apex is always the baseline row
  // (sourced from the winner itself); every other firm is rendered when the API
  // returns a winner_firm_scores row OR as "Not scored" when it does not. Any firm
  // the API returns that isn't in this list is appended after the known firms so a
  // newly-added firm is never silently dropped (issue #386).
  const FIRM_ORDER = [
    'apex',
    'goat',
    'tradeify',
    'bulenox',
    'mffu',
    'lucid',
    'blusky',
    'tradeday',
    'blueguardian',
  ] as const;
  const FIRM_LABELS: Record<string, string> = {
    apex: 'Apex',
    goat: 'Goat',
    tradeify: 'Tradeify',
    bulenox: 'Bulenox',
    mffu: 'MFFU',
    lucid: 'Lucid',
    blusky: 'BluSky',
    tradeday: 'Trade Day',
    blueguardian: 'Blue Guardian',
  };

  // Build lookup by firm
  const scoresByFirm: Record<string, WinnerFirmScore | undefined> = {};
  for (const s of firmScores) {
    scoresByFirm[s.firm] = s;
  }

  // Render every firm in the fixed order, plus any firm the API returned that the
  // fixed order doesn't know about (forward-compatible: a new firm shows up instead
  // of being hidden). Apex is excluded here because it has its own baseline row above.
  const knownFirms = FIRM_ORDER.filter((f) => f !== 'apex');
  const extraFirms = firmScores
    .map((s) => s.firm)
    .filter((firm) => !FIRM_ORDER.includes(firm as (typeof FIRM_ORDER)[number]));
  const comparisonFirms: string[] = [...knownFirms, ...Array.from(new Set(extraFirms))];
  const firmLabel = (firm: string): string =>
    FIRM_LABELS[firm] ?? firm.charAt(0).toUpperCase() + firm.slice(1);

  // Apex baseline from the winner itself
  const apexEvalPassRate = winner.phase1_score != null ? winner.phase1_score / 100 : null;
  const apexPaScore = winner.phase2_score ?? null;

  function scoreColor(firmVal: number | null, apexVal: number | null): string {
    if (firmVal == null) return 'text-ralph-muted/50';
    if (apexVal == null) return 'text-ralph-text';
    if (firmVal >= apexVal) return 'text-green-400';
    if (firmVal >= apexVal * 0.8) return 'text-yellow-400';
    return 'text-red-400';
  }

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <h3 className="text-sm font-semibold text-ralph-text mb-4">Firm Scores Comparison</h3>

      {loading ? (
        <div className="flex items-center justify-center py-6 text-ralph-muted">
          <div className="w-4 h-4 border-2 border-ralph-accent border-t-transparent rounded-full animate-spin mr-2" />
          Loading firm scores...
        </div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-ralph-border">
                <th className="text-left py-2 pr-4 text-xs text-ralph-muted uppercase tracking-wide">Firm</th>
                <th className="text-right py-2 px-3 text-xs text-ralph-muted uppercase tracking-wide">Eval Pass Rate</th>
                <th className="text-right py-2 px-3 text-xs text-ralph-muted uppercase tracking-wide">Eval Days</th>
                <th className="text-right py-2 px-3 text-xs text-ralph-muted uppercase tracking-wide">PA Survival</th>
                <th className="text-right py-2 px-3 text-xs text-ralph-muted uppercase tracking-wide">PA Cycles</th>
                <th className="text-center py-2 pl-3 text-xs text-ralph-muted uppercase tracking-wide">Compatible</th>
              </tr>
            </thead>
            <tbody>
              {/* Apex row (always from winner data) */}
              <tr className="border-b border-ralph-border/30">
                <td className="py-2.5 pr-4 font-medium text-ralph-text">Apex</td>
                <td className="py-2.5 px-3 text-right font-mono text-ralph-accent">
                  {apexEvalPassRate != null ? `${(apexEvalPassRate * 100).toFixed(0)}%` : '-'}
                </td>
                <td className="py-2.5 px-3 text-right font-mono text-ralph-muted">
                  {winner.apex_phase1_avg_days != null ? Number(winner.apex_phase1_avg_days).toFixed(1) : '-'}
                </td>
                <td className="py-2.5 px-3 text-right font-mono text-ralph-accent">
                  {apexPaScore != null ? `${Number(apexPaScore).toFixed(0)}%` : '-'}
                </td>
                <td className="py-2.5 px-3 text-right font-mono text-ralph-muted">
                  {winner.phase3_score != null ? (Number(winner.phase3_score) / 10).toFixed(1) : '-'}
                </td>
                <td className="py-2.5 pl-3 text-center text-green-400">Yes</td>
              </tr>

              {/* Other firms — full firm set, derived from fixed order + API response */}
              {comparisonFirms.map((firm) => {
                const s = scoresByFirm[firm];
                if (!s) {
                  return (
                    <tr key={firm} className="border-b border-ralph-border/30">
                      <td className="py-2.5 pr-4 font-medium text-ralph-text">{firmLabel(firm)}</td>
                      <td colSpan={4} className="py-2.5 px-3 text-center text-ralph-muted/50">Not scored</td>
                      <td className="py-2.5 pl-3 text-center text-ralph-muted/50">-</td>
                    </tr>
                  );
                }
                return (
                  <tr key={firm} className="border-b border-ralph-border/30">
                    <td className="py-2.5 pr-4 font-medium text-ralph-text">{firmLabel(firm)}</td>
                    <td className={`py-2.5 px-3 text-right font-mono ${scoreColor(s.eval_pass_rate, apexEvalPassRate)}`}>
                      {s.eval_pass_rate != null ? `${(Number(s.eval_pass_rate) * 100).toFixed(0)}%` : '-'}
                    </td>
                    <td className="py-2.5 px-3 text-right font-mono text-ralph-muted">
                      {s.eval_avg_days != null ? Number(s.eval_avg_days).toFixed(1) : '-'}
                    </td>
                    <td className={`py-2.5 px-3 text-right font-mono ${scoreColor(s.pa_survival_rate, apexPaScore != null ? apexPaScore / 100 : null)}`}>
                      {s.pa_survival_rate != null ? `${(Number(s.pa_survival_rate) * 100).toFixed(0)}%` : '-'}
                    </td>
                    <td className="py-2.5 px-3 text-right font-mono text-ralph-muted">
                      {s.pa_avg_cycles != null ? Number(s.pa_avg_cycles).toFixed(1) : '-'}
                    </td>
                    <td className="py-2.5 pl-3 text-center">
                      {s.compatible === true ? (
                        <span className="text-green-400">Yes</span>
                      ) : s.compatible === false ? (
                        <span className="text-red-400">No</span>
                      ) : (
                        <span className="text-ralph-muted/50">-</span>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {!loading && firmScores.length === 0 && (
        <p className="text-xs text-ralph-muted mt-2">
          No alternative firm scores available yet. Scores will appear once the multi-firm simulator runs.
        </p>
      )}
    </div>
  );
}
