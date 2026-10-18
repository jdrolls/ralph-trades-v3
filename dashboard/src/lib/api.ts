/**
 * Ralph Trades V3 - API Client
 */

import { parseApiError } from './api-error';

// Use relative URLs - Next.js rewrites proxy /api/* to the Hono API server
// This works both locally (via rewrite to localhost:4000) and via Cloudflare tunnel
const API_URL = '';

export async function fetchAPI<T>(endpoint: string, options?: RequestInit): Promise<T> {
  // AbortError must propagate as-is — do not convert cancelled reads into parseApiError.
  const res = await fetch(`${API_URL}${endpoint}`, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...options?.headers,
    },
  });

  if (!res.ok) {
    const bodyText = await res.text().catch(() => '');
    throw new Error(parseApiError(res.status, bodyText));
  }

  return res.json();
}

async function fetchOpportunityContract(endpoint: string, options?: RequestInit): Promise<OpportunityResponse> {
  const res = await fetch(`${API_URL}${endpoint}`, {
    ...options,
    headers: { 'Content-Type': 'application/json', ...options?.headers },
  });
  const body = await res.json().catch(() => null) as OpportunityResponse | null;
  // A 409 is a deliberate diagnostic envelope (scope probe, stale/degraded source,
  // or no eligible recommendation), and must remain renderable by the dashboard.
  if ((res.ok || res.status === 409) && body?.contract_version === 'opportunity-contract/v1') return body;
  throw new Error(parseApiError(res.status, body ? JSON.stringify(body) : ''));
}

async function fetchOpportunityCatalog(options?: RequestInit): Promise<OpportunityCatalogResponse> {
  const res = await fetch(`${API_URL}/api/opportunities/catalog`, {
    ...options,
    headers: { 'Content-Type': 'application/json', ...options?.headers },
  });
  const body = await res.json().catch(() => null) as OpportunityCatalogResponse | null;
  if ((res.ok || res.status === 409) && body?.contract_version === 'opportunity-contract/v1') return body;
  throw new Error(parseApiError(res.status, body ? JSON.stringify(body) : ''));
}

export interface EngineStatus {
  running: boolean;
  current_task?: string | null;
  last_update?: string | null;
}

export type OpportunityStage = 'new_eval_attempt' | 'fresh_pa_conditional';
export type OpportunityEvidenceTier = 'actionable' | 'experimental' | 'all';
export type OpportunityRankingPolicy = 'net-received-cash/v1';
export type OpportunityObjective = 'eval_pass_probability' | 'pa_net_received_cash';

export interface OpportunityCatalogOption {
  as_of: string;
  snapshot_id: string;
  snapshot_hash: string;
  firm: string;
  product: string;
  plan: string;
  account_size: number;
  stage: OpportunityStage;
  currency: string;
  horizon_days: number;
  model_version: string;
  cost_model_version: string;
  fill_model_version: string;
  rule_version: string;
  strategy_scope_fingerprint: string;
  source_revisions: string[];
  candidate_count: number;
  latest_available_at: string;
  latest_data_as_of: string;
  latest_evaluated_at: string;
}

export interface OpportunityCatalogResponse {
  contract_version: 'opportunity-contract/v1';
  ranking_policy_version: OpportunityRankingPolicy;
  strategy_scope_version: 'published-strategy-session-sizing/v1';
  generated_at: string;
  options: OpportunityCatalogOption[];
}

export interface OpportunityRequestParams extends Omit<OpportunityCatalogOption, 'strategy_scope_fingerprint' | 'source_revisions' | 'candidate_count' | 'latest_available_at' | 'latest_data_as_of' | 'latest_evaluated_at'> {
  ranking_policy_version: OpportunityRankingPolicy;
  strategy_scope_version: 'published-strategy-session-sizing/v1';
  strategy_scope_fingerprint: string;
  evidence_tier?: OpportunityEvidenceTier;
  objective?: OpportunityObjective;
  max_data_age_days: number;
  portfolio_snapshot_id?: string | null;
  limit?: number;
  cursor?: string | null;
}

export interface OpportunityItem {
  winner_id: string;
  evaluation_key: string;
  rank: number | null;
  recommendation_eligible: boolean;
  readiness?: 'execution_verified' | 'research_only' | string;
  reasons: string[];
  objective?: { name: OpportunityObjective; value: number | null; positive: boolean; tie_breakers: string[] };
  identity: {
    winner_name: string | null;
    strategy_type: string | null;
    instrument: string | null;
    parameter_hash: string | null;
    parameters: unknown;
    session: string | null;
    strategy_session_sizing_fingerprint: string;
    scope_version: string;
  };
  economics: {
    gross_received: number | null;
    trader_received: number | null;
    account_withdrawal_debits: number | null;
    fees: { evaluation: number | null; activation: number | null; renewal: number | null; payout: number | null; transaction: number | null; total: number | null };
    net_received: number | null;
    /** Evaluation objective; present for evaluation rows. */
    pass_probability?: number | null;
    evaluation?: { pass_probability?: number | null };
    expected_purchase_outlay: number | null;
    first_payout_probability: number | null;
    repeat_payout_probability: number | null;
    survival_probability: number | null;
    failure_probability: number | null;
    mean_payout_count: number | null;
    time_to_first_cash_days: number | null;
    time_to_first_cash_distribution: { values_days: number[]; p05: number | null; p50: number | null; p95: number | null; observation_unit: unknown; reason: string | null };
    horizon_days: number;
    currency: string;
  };
  uncertainty: { method: string | null; sample_count: number | null; effective_sample_size: number | null; censored_count: number | null; standard_deviation: number | null; p05: number | null; p50: number | null; p95: number | null };
  recent_30d_evidence: { window_days: number | null; observed_at: string | null; outcome_count: number | null; net_result: number | null; reason: string | null };
  comparable_evidence: { mapping_version: string; independent_outcome_groups: number | null; failure_groups: number | null; dependence_treatment: string; shared_market_exposure: boolean; overlapping_observation_window: boolean; economic_adjustment_applied: boolean; limitation: string };
  longer_oos_context: { trade_count: number | null; expectancy: number | null; confidence_interval_low: number | null; window_start: string | null; window_end: string | null };
  integrity: { status: string; hard_valid: boolean; source_completeness: number | null; reasons: string[] };
  historical_edge: { verdict: string | null; model_version: string | null; window_start: string | null; window_end: string | null };
  execution_proof: { valid: boolean; type: string | null; key: string | null; fingerprint: string | null; key_schema_version: string | null; fingerprint_schema_version: string | null; status: string | null; lifecycle: string | null; event_type: string | null; known_at: string | null; scope: string | null };
  exposure: { portfolio_snapshot_id: string | null; annotation: string | null; reason: string };
  provenance: { source_revision: string; data_start: string | null; data_end: string | null; data_as_of: string | null; evaluated_at: string | null; available_at: string | null; model_version: string; cost_model_version: string; fill_model_version: string; rule_version: string; enrichment_authority: string };
  links: { explorer: string; economic_evidence: string; execution_evidence: string | null };
}

export interface OpportunityResponse {
  contract_version: 'opportunity-contract/v1';
  ranking_policy_version: OpportunityRankingPolicy;
  objective?: OpportunityObjective;
  request: OpportunityRequestParams;
  snapshot: { id: string; source_snapshot_hash: string; as_of: string; data_cutoff: string | null; computed_at: string; persisted: boolean; result_set_hash: string; strategy_scope_fingerprint: string; persistence_note: string };
  availability: { healthy: boolean; status: string; source_available: boolean; source_completeness: number | null; supported_horizons: number[]; counts: { considered: number; integrity_valid: number; actionable: number; recommendation_eligible: number; excluded: number }; reason_counts: Record<string, number>; population: { scope: string; complete_within_scope: boolean; complete_inventory: boolean; inventory_note: string } };
  recommendation: { winner_id: string; rank: number | null; tier: string; net_received_cash: number | null } | null;
  pagination: { limit: number; offset: number; total: number; has_more: boolean; next_cursor: string | null };
  items: OpportunityItem[];
}

function parseEngineStatus(data: unknown): EngineStatus {
  if (!data || typeof data !== 'object' || typeof (data as { running?: unknown }).running !== 'boolean') {
    throw new Error('Invalid engine status response');
  }
  const status = data as Partial<EngineStatus>;
  return {
    running: status.running as boolean,
    current_task: typeof status.current_task === 'string' ? status.current_task : status.current_task === null ? null : undefined,
    last_update: typeof status.last_update === 'string' ? status.last_update : status.last_update === null ? null : undefined,
  };
}

// Types
export interface Stats {
  total_runs: number;
  passed_runs: number;
  total_winners: number;
  active_instruments: number;
  active_strategies: number;
  runs_today: number;
  winners_today: number;
  // Apex metrics
  apex_phase1_pass_rate?: number;
  apex_phase2_pass_rate?: number;
  apex_phase3_pass_rate?: number;
  apex_winners?: number;
}

export interface EnhancedStats extends Stats {
  avg_score?: number;
  max_score?: number;
  // V3.4.5: Enhanced score distribution with percentages
  score_distribution: Array<{ bucket: number; count: number; percentage?: number }>;
  score_metadata?: {
    median_score: number;
    avg_30d: number;
    avg_all_time: number;
    improvement_pct: number;
    period: string;
    mode?: 'eval' | 'pa';
    score_units?: 'eval_score' | 'pa_extraction_ev';
    metric_version?: string | null;
    bin_width?: number;
    max_bucket?: number;
  };
  top_performers: Array<{
    id: string;
    strategy_type_id: string;
    instrument_id: string;
    apex_phase: number;
    optimization_score: number;
  }>;
  // V6: Databento-era score tiers across active winners
  score_tiers?: {
    critical: number;       // fresh_score < 30
    degraded: number;       // 30 <= fresh_score < 50
    passing: number;        // 50 <= fresh_score < 70
    strong: number;         // fresh_score >= 70
    stale: number;          // fresh_score NULL or fresh_score_at < cutoff
    total_active: number;
    fresh_cutoff: string;   // ISO timestamp marking the Databento data boundary
  };
}

export interface Run {
  id: string;
  strategy_type_id: string;
  instrument_id: string;
  parameters: Record<string, unknown>;
  regime_id: number;
  net_profit: number;
  sharpe_ratio: number;
  total_trades: number;
  win_rate: number;
  profit_factor: number;
  passed_filter: boolean;
  failure_reason: string | null;
  run_timestamp: string;
  execution_time_ms: number;
  apex_potential_score?: number;
  optimization_score?: number;
  phase1_score?: number;
  phase2_score?: number;
  phase3_score?: number;
}

export interface Winner {
  id: string;
  run_id: string;
  strategy_type_id: string;
  instrument_id: string;
  parameters: Record<string, unknown>;
  net_profit: number;
  sharpe_ratio: number;
  deflated_sharpe: number;
  trials_at_discovery: number;
  status: string;
  created_at: string;
  name?: string;
  // Apex metrics (Base)
  apex_phase: number | null;
  apex_pass_rate: number | null;
  apex_contracts: number | null;
  apex_avg_days: number | null;
  apex_potential_score?: number;

  // V5 Scoring: optimization_score = 60% edge + 30% PA + 10% eval (0-100)
  // phase1_score = eval pass rate × 100, phase2_score = PA survival × 100, phase3_score = payout cycles × 10
  optimization_score?: number;
  phase1_score?: number;
  phase2_score?: number;
  phase3_score?: number;
  dsr_confidence?: number;
  regime_id?: number;
  regime_name?: string;
  
  // V3.4.1 Refinement
  refinement_status?: 'pending' | 'in_progress' | 'completed' | 'skipped' | null;
  sensitivity_scores?: Record<string, number>;
  robustness_score?: number;
  refined_improvement_pct?: number;
  
  // Extended Apex metrics (From API join)
  apex_phase1_pr30?: number;
  apex_phase1_pr90?: number;
  apex_phase1_pr365?: number;
  apex_phase2_pr30?: number;
  apex_phase2_pr90?: number;
  apex_phase2_pr365?: number;
  apex_phase3_pr30?: number;
  apex_phase3_pr90?: number;
  apex_phase3_pr365?: number;
  
  // V3.5.1 Enhanced metrics for strategy detail page
  profit_factor?: number | null;
  max_drawdown?: number | null;
  total_trades?: number | null;
  win_rate?: number | null;
  backtest_start?: string | null;
  backtest_end?: string | null;
  strategy_name?: string;
  parameter_schema?: Record<string, { min: number; max: number; type: string; description?: string }>;
  instrument_symbol?: string;
  instrument_family?: string;
  tick_size?: number;
  tick_value?: number;
  sl_floor?: {
    status: 'pass' | 'fail' | 'unknown';
    sl_ticks: number | null;
    min_sl_ticks: number | null;
  };
  apex_phase1_avg_days?: number;
  apex_phase2_avg_days?: number;
  apex_phase3_avg_days?: number;
  
  // V3.8 Timeframe exploration
  base_timeframe?: string;
  required_timeframes?: string[];

  // V4.0 Live trading
  live_enabled?: boolean;
  contract_size?: number;

  // V6: Databento-era weekly refresh scores. fresh_score_at >= 2026-04-26 15:11 UTC = post-migration.
  fresh_score?: number | null;
  fresh_score_at?: string | null;
  fresh_data_end?: string | null;
  forward_score?: number | null;
  recent_score?: number | null;
  fresh_net_profit?: number | null;
  fresh_total_trades?: number | null;
  fresh_win_rate?: number | null;
  fresh_profit_factor?: number | null;
  fresh_max_drawdown?: number | null;

  // #596 RTH-realizable scoring (display-only; written by refresh_winner_scores, read by leaderboard)
  rth_realizable_net?: number | null;
  rth_fresh_score?: number | null;
  rth_forward_score?: number | null;
  rth_total_trades?: number | null;
  rth_net_ratio?: number | null;
  rth_scored_at?: string | null;

  // #726 Session Grid: display-only TUNING attribute (which session window the backtest
  // re-ranked best; written by session_grid_score.py as a non-blocking nightly job).
  // NOT a promotion signal — surfaced for research visibility only.
  best_session?: string | null;
  session_scored_at?: string | null;
  session_grid_version?: number | null;

  // #772 Candidate gate evidence (wave 2/5 of #769). Raw per-winner gate columns
  // surfaced by the candidate_leaderboard view (#771); optional because the legacy
  // /api/leaderboard CTE does not (yet) emit them. The candidate endpoint returns
  // these structured under `gates` — see CandidateEntry.
  session_verdict_kind?: string | null;
  session_oos_pvalue?: number | null;
  oos_trade_count?: number | null;
  news_safe?: boolean | null;
  contract_compatible?: boolean | null;
  execution_status?: string | null;
  ft_graduated_eval_at?: string | null;
  ft_graduated_pa_at?: string | null;
  ft_forward_score_eval?: number | null;
  ft_forward_score_pa?: number | null;
}

export interface WinnerIdentityMatch extends Winner {
  exclusion_reasons: string[];
}

export type EvidenceHealth = 'strong' | 'passing' | 'degraded' | 'critical' | 'insufficient' | 'unavailable' | 'stale';
export interface ScoreEvidence { kind: 'recent_proxy_30d' | 'fresh_proxy_all_history' | 'discovery_apex_simulation'; value: number | null; valid: boolean; classification: EvidenceHealth; scored_at: string | null; trade_count: number | null }
export interface DiscoveryDecisionEvidence { publication_id:string; as_of:string|null; source:{snapshot_id:string|null;snapshot_hash:string|null;revision:string|null}; policy:{version:string|null;validation_status:string|null}; conditionality:{recommendation_eligible:boolean;status:string|null;explanation:string}; metrics:Record<string,{value:number|null;label:string;window:string;unit:string;source_path:string}> }
export interface DecisionBrief {
  identity: { id: string; name: string | null; strategy_type: string; instrument: string; timeframe: string; winner_mode: string | null };
  verification: { current_level: 'L0'|'L1'|'L2'|'L3'; stages: Array<{ level:'L0'|'L1'|'L2'|'L3'; label:string; grain:'winner'|'seat'; status:'passed'|'pending'|'in_progress'|'failed'|'locked'; detail:string }>; seats: Array<{ id:number; sim_account_id:number; account_name:string|null; role:'bench'|'live'; is_enabled:boolean; account_active:boolean; execution_status:string; execution_verified_at:string|null; matched_trades:number; t0_count:number; t1_count:number; t2_count:number; regime_buckets_covered:number; pnl_gap:number|null; fail_reason:string|null; archetype_key:string|null; archetype_status:string|null; inherited_status:string|null; firm:string|null; account_size:number|null; promotion_cap_block_reason:string|null }> };
  edge: { status:string; validated_at:string|null; oos_trade_count:number|null; oos_expectancy:number|null; oos_ci_low:number|null; discovery_data_end:string|null };
  evidence: { health:EvidenceHealth; recent:ScoreEvidence; fresh:ScoreEvidence; original:ScoreEvidence; freshness:{fresh_data_end:string|null;staleness_days:number|null;stale:boolean}; synchronization:'current'|'missing'|'mismatched'|'empty'; warning:string|null; models_comparable:false };
  discovery: DiscoveryDecisionEvidence | null;
  deployment: { eligible:boolean; already_live:boolean; invariant_enforced:boolean; promotion_seat_id:number|null; promotion_cap_blocker:string|null; recommended_firm:{firm:string;account_size:number|null;compatible:boolean;available_account_count:number;recommended_account:{sim_account_id:number;account_name:string|null;status:string|null}|null;estimated_cost_to_funded:number|null;diversification_impact:{enabled_strategy_count:number;impact:'none'|'loaded'|'concentrated';message:string}}|null };
  blockers:Array<{code:string;severity:'critical'|'warning'|'info';message:string}>; next_action:{kind:'investigate_evidence'|'view_live'|'review_deployment'|'view_bench_eligibility'|'view_validation'|'none';label:string};
}
export interface BacktestHistory { winner_id:string; synchronization:{status:'current'|'missing'|'mismatched'|'empty';score_computed_at:string|null;payload_computed_at:string|null;reason:string|null}; window:{days:number;start:string|null;end:string|null;data_through:string|null;computed_at:string|null}; timezone:'America/New_York';scale:{contracts:1;label:'Per 1 contract'};aggregates:{net_pnl:number;profit_factor:number|null;wins:number;losses:number;max_drawdown:number;total_trades:number};trades:Array<{id:number;direction:'Long'|'Short';entry_price:number;exit_price:number;pnl:number;result:'win'|'loss';exit_reason:string|null;entry_time:string|null;exit_time:string|null;trading_day:string|null}> }

export interface LeaderboardEntry extends Winner {
  optimization_score: number;
  phase1_score: number;
  phase2_score: number;
  phase3_score: number;
  // V3.4.3 new columns
  profit_factor: number | null;
  max_drawdown: number | null;
  trades_per_day: number | null;
  period_profit: number | null;
  total_trades: number | null;
  backtest_start: string | null;
  backtest_end: string | null;
  // V3.4.6 avg days to pass for selected period
  avg_days_to_pass: number | null;
  // V3.8 Timeframe exploration
  base_timeframe: string;
  required_timeframes: string[];
  // V6: surfaced via /api/leaderboard CTE
  winner_apex_potential_score?: number | null;
  // #1489: L1 edge verdict passthrough from winners.edge_status.
  edge_status?: string | null;
}

export interface HeatmapCell {
  strategy_type_id: string;
  instrument_id: string;
  total_runs: number;
  wins: number;
  win_rate: number;
  avg_sharpe: number;
  best_sharpe: number;
}

export interface Regime {
  id: number;
  name: string;
  description: string;
  color: string;
}

export interface BanditWeight {
  strategy_type_id: string;
  instrument_id: string;
  regime_id: number;
  regime_name: string;
  alpha: number;
  beta: number;
  total_trials: number;
  total_wins: number;
  win_rate: number | string; // API may return as string
}

export interface RegimePerformance {
  strategy_type_id: string;
  regime_id: number;
  regime_name: string;
  total_runs: number | string;
  wins: number | string;
  avg_optimization_score: number | string;
  win_rate: number | string;
}

export interface RegimePerformanceResponse {
  mode: 'eval' | 'pa';
  score_units: 'eval_score' | 'pa_extraction_ev';
  metric_version: string | null;
  metric_version_mixed: boolean;
  performance: RegimePerformance[];
}

export interface ScoreDistributionResponse {
  distribution: Array<{ bucket: number; count: number; percentage: number }>;
  metadata: {
    total_count: number;
    avg_score: number;
    median_score: number;
    period: string;
    mode: 'eval' | 'pa';
    score_units: 'eval_score' | 'pa_extraction_ev';
    metric_version: string | null;
    metric_version_mixed: boolean;
    bin_width: number;
    max_bucket: number;
  };
}

export interface ActivityItem {
  run_id: string;
  strategy_type_id: string;
  instrument_id: string;
  passed: boolean;
  score: number;
  timestamp: string;
  failure_reason?: string;
  optimization_mode?: 'eval' | 'pa' | string;
}

export interface PaginatedResponse<T> {
  pagination: {
    limit: number;
    offset: number;
    total: number;
    page?: number;
    totalPages?: number;
    hasMore: boolean;
  };
}

// V3.6 Category Leaderboard Types
export interface Category {
  strategy_type_id: string;
  instrument_id: string;
  timeframe: string;
  category_key: string;
  variant_count: number;
  refined_count: number;
  best_score: number;
  avg_score: number;
  // Phase-specific scores
  phase1_score: number | null;
  phase1_pass_rate: number | null;
  phase1_avg_days: number | null;
  phase2_score: number | null;
  phase2_pass_rate: number | null;
  phase2_avg_days: number | null;
  phase3_score: number | null;
  phase3_pass_rate: number | null;
  phase3_avg_days: number | null;
  // Parameter ranges (removed from view in V3.16 for performance; loaded lazily)
  parameter_ranges?: Record<string, { min: number | null; max: number | null; avg: number | null }>;
  first_discovered: string;
  last_discovered: string;
  best_winner_id: string;
  best_winner_name: string;
  best_winner_params: Record<string, unknown>;
  apex_pass_rate: number | null;
  apex_phase: number | null;
  profit_factor: number | null;
  max_drawdown: number | null;
  refinement_status: string;
  confidence_tier: 'emerging' | 'validated' | 'confident' | 'converged';
  // V4.1.9: Best winner's fresh score from weekly refresh
  fresh_score: number | null;
  fresh_score_at: string | null;
  forward_score: number | null;
  recent_score: number | null;
  // #772 forward-decl: the best winner's gate evidence + structured gates object.
  // Optional — the /api/categories endpoint does NOT emit these today; the dashboard
  // category↔candidate join (#769-C / #769-D) populates them. Declared here so the
  // gate-rendering wave can consume Category without re-typing.
  best_session?: string | null;
  session_verdict_kind?: string | null;
  gates?: CandidateGates;
  // #866: honest causal metrics of the SURFACED best winner (Apex-native category
  // view only). Emitted by /api/categories/firm/apex; the surfaced best winner is
  // ranked by fresh_score (apex tiebreak), so these describe that same winner.
  best_winner_fresh_score?: number | null;
  best_winner_fresh_pf?: number | null;
}

export type FirmCategoryStatus = 'Eligible' | 'Ineligible' | 'Pending' | 'Unscored' | 'Stale';

/** Canonical /api/categories/firm/:firm row used by every firm, including Apex. */
export interface FirmCategory {
  strategy_type_id: string;
  instrument_id: string;
  timeframe: string;
  category_key: string;
  firm: PropFirm;
  phase: 'eval' | 'pa';
  variant_count: number;
  compatible_count: number;
  best_winner_id: string | null;
  best_winner_name: string | null;
  best_winner_params: Record<string, unknown> | null;
  display_score: number | null;
  recent_score: number | null;
  recent_score_at: string | null;
  forward_score: number | null;
  forward_score_at: string | null;
  ranking_score: number | null;
  discovery_score: number | null;
  ranking_provenance: string;
  display_score_provenance: string;
  pass_rate: number | null;
  duration: number | null;
  duration_label: string;
  duration_unit: 'days' | 'cycles';
  profit_factor?: number | null;
  max_drawdown?: number | null;
  rescored_at: string | null;
  fresh_data_end: string | null;
  // #2108: non-Apex firm-score data cutoff, separate from strategy freshness.
  firm_score_data_end?: string | null;
  staleness_days: number | null;
  stale: boolean;
  eligibility_status: FirmCategoryStatus;
  status_reason: string;
  // #1489: L1 edge verdict passthrough from winners.edge_status on the
  // representative. The verdict filter is orthogonal to eligibility (#1460).
  edge_status?: string | null;
  validated_count?: number | null;
  discovered_count?: number | null;
  rejected_count?: number | null;
}

export interface FirmCategoryParams {
  firm: PropFirm;
  phase?: 'eval' | 'pa';
  limit?: number;
  offset?: number;
  strategy?: string;
  instrument?: string;
  hide_stale?: boolean;
  eligible_only?: boolean;
  verdict?: 'all' | 'validated_only' | 'exclude_rejected';
  sort?: 'score' | 'variants' | 'newest' | 'name' | 'pass_rate' | 'avg_days' | 'recent' | 'forward';
  order?: 'asc' | 'desc';
}

export interface FirmCategoriesResponse extends PaginatedResponse<FirmCategory> {
  categories: FirmCategory[];
  firm: PropFirm;
  phase: 'eval' | 'pa';
  semantics: {
    ranking_score: string;
    display_score: string;
    recent_score: string;
    forward_score: string;
    pass_rate: string;
    duration: string;
    universe: string;
  };
}

export function buildFirmCategorySearchParams(params: FirmCategoryParams): URLSearchParams {
  const searchParams = new URLSearchParams();
  if (params.phase) searchParams.set('phase', params.phase);
  if (params.limit) searchParams.set('limit', String(params.limit));
  if (params.offset) searchParams.set('offset', String(params.offset));
  if (params.sort) searchParams.set('sort', params.sort);
  if (params.order) searchParams.set('order', params.order);
  if (params.strategy) searchParams.set('strategy', params.strategy);
  if (params.instrument) searchParams.set('instrument', params.instrument);
  if (params.hide_stale) searchParams.set('hide_stale', 'true');
  if (params.eligible_only) searchParams.set('eligible_only', 'true');
  if (params.verdict) searchParams.set('verdict', params.verdict);
  return searchParams;
}

export function buildFirmCategoryPath(params: FirmCategoryParams): string {
  return `/api/categories/firm/${params.firm}?${buildFirmCategorySearchParams(params)}`;
}

export interface CategoryVariant {
  id: string;
  name: string;
  parameters: Record<string, unknown>;
  apex_potential_score: number;
  apex_pass_rate: number | null;
  apex_phase: number | null;
  refinement_status: string;
  profit_factor: number | null;
  max_drawdown: number | null;
  created_at: string;
}

export interface CategoryParams {
  limit?: number;
  offset?: number;
  strategy?: string;
  instrument?: string;
  min_variants?: number;
  min_score?: number;
  sort?: 'score' | 'variants' | 'newest' | 'name' | 'pass_rate' | 'avg_days';
  order?: 'asc' | 'desc';
  phase?: 'combined' | '1' | '2' | '3';
  include_legacy?: boolean;
}

export interface LeaderboardParams {
  limit?: number;
  offset?: number;
  strategy?: string;
  instrument?: string;
  status?: string;
  phase?: string;
  sort?: string;
  order?: 'asc' | 'desc';
  include_legacy?: string;
  // V3.4.3 new params
  profit_period?: '30' | '90' | '365';
  min_pass_rate?: number;
  max_pass_rate?: number;
  min_trades_per_day?: number;
  max_trades_per_day?: number;
  min_score?: number;
  max_score?: number;
  min_profit?: number;
  max_profit?: number;
  min_drawdown?: number;
  max_drawdown?: number;
  min_profit_factor?: number;
  max_profit_factor?: number;
  // V6: hide winners with stale (pre-Databento or NULL) fresh_score_at
  hide_stale?: boolean;
  // #1489: verdict filter — orthogonal to eligibility (#1460).
  verdict?: 'all' | 'validated_only' | 'exclude_rejected';
}

// ── #772 Candidate leaderboard (wave 2/5 of #769) ──────────────────────────
// One row per (winner_id, firm) from the candidate_leaderboard view (#771).
// Unlike Category, candidates are NOT collapsed to the category's top winner.
export type GateStatus = 'passed' | 'pending' | 'failed' | 'not_scored';

export interface CandidateGates {
  session: {
    best_session: string | null;
    verdict: string | null; // session_verdict_kind
    p_value: number | null; // session_oos_pvalue
    oos_count: number | null; // oos_trade_count
    grid_version: number | null; // session_grid_version
    stale: boolean | null; // #771 stale_session flag
    status: GateStatus;
  };
  daily: {
    tpd: number | null; // trades_per_tradeable_day
    passes: boolean;
    status: GateStatus;
  };
  forward_test: {
    graduated_eval: boolean;
    graduated_pa: boolean;
    forward_score_eval: number | null;
    forward_score_pa: number | null;
    sim_trade_count: number | null;
    status: GateStatus;
  };
  // null = never deployed (deployed-subset only); true = an execution_verified
  // seat exists; false = deployed but pending/failed.
  execution_verified: boolean | null;
  news_safe: boolean | null;
  contract_compatible: boolean | null;
}

export interface CandidateEntry {
  winner_id: string;
  firm: string;
  winner_name: string | null;
  strategy_type_id: string;
  instrument_id: string;
  winner_mode: string | null;
  // #1486: L1 edge verdict passthrough from candidate_leaderboard.edge_status.
  // The view default-excludes edge_rejected/edge_rejected_final, so this is
  // 'discovered' (not yet decided) or 'edge_validated'. Optional so a dashboard
  // build stays green against an API that predates the column.
  edge_status?: string | null;
  profit_factor: number | null;
  max_drawdown: number | null;
  eval_score: number | null;
  pa_score: number | null;
  account_size: number | null;
  live_seat_count: number;
  current_grid_version: number | null;
  gates: CandidateGates;
}

export interface CandidateLeaderboardParams {
  limit?: number;
  offset?: number;
  strategy?: string;
  instrument?: string;
  firm?: string;
  // #774: target a single winner's candidate rows (one per firm at the default
  // account_size grain). The strategy-explorer detail page uses this to fetch the
  // gates object for one strategy.
  winner_id?: string;
  mode?: 'eval' | 'pa';
  // Grain is (winner_id, firm, account_size). Defaults server-side to 50000 (one
  // row per winner+firm); 'all' to see every size, or a number for a specific one.
  account_size?: number | 'all';
  // Per-gate filters (generalize the old min/max_trades_per_day + hide_stale).
  ny_validated_only?: boolean; // session_verdict_kind='discovered' AND best_session='RTH'
  execution_verified_only?: boolean;
  graduated_only?: boolean;
  news_safe_only?: boolean;
  contract_compatible_only?: boolean;
  min_tpd?: number;
  // Gate-aware sort over raw candidate columns.
  sort?:
    | 'pa_score'
    | 'eval_score'
    | 'profit_factor'
    | 'max_drawdown'
    | 'trades_per_tradeable_day'
    | 'tpd'
    | 'session_oos_pvalue'
    | 'oos_trade_count'
    | 'live_seat_count'
    | 'winner_name';
  order?: 'asc' | 'desc';
}

// Issues #40 + #37: Today card rollup. Single round-trip that powers the
// pinned "Today" card on the home dashboard so the user can answer
// "what happened yesterday and what's open right now?" without page-hopping.
export interface HomeToday {
  generated_at: string;
  yesterday: {
    date: string;
    total_pnl: number;
    trade_count: number;
    wins: number;
    losses: number;
    per_account: Array<{ account_name: string; pnl: number; trades: number }>;
  };
  open: {
    count: number;
    notional: number;
    unrealized_pnl: number;
  };
  today: {
    date: string;
    pnl: number;
    realized_pnl: number;
    unrealized_pnl: number;
    trade_count: number;
    active_strategies: number;
  };
  session: {
    start: string | null;
    end: string | null;
    seconds_to_close: number;
    is_open: boolean;
    timezone: string;
    pre_market_check: {
      status: 'not_persisted' | 'pass' | 'fail' | 'unknown';
      last_run_at: string | null;
      note: string;
    };
  };
  alerts: {
    last_24h: number;
    blown_accounts_24h: number;
    near_blow_24h: number;
    source: 'derived' | 'persisted';
    note: string;
  };
  tomorrow: {
    active_strategies: number;
    accounts_in_eval: number;
  };
}

// #1986 Fast prop-farm registration and activation contract. Keep this shape
// deliberately independent of PropFarmAccount: the server accepts only this
// strict request, never a partial database row.
export type FastActivationAccount =
  | {
    kind: 'new';
    firm: string;
    account_name: string;
    account_size: number;
    drawdown_type: string;
    status: 'eval' | 'eval_passed' | 'pa_pending' | 'pa_active' | 'funded' | 'payout_received';
    eval_cost?: number;
    activation_cost?: number;
    eval_start_date?: string;
    eval_pass_date?: string;
    pa_activation_date?: string;
    first_payout_date?: string;
    notes?: string;
  }
  | { kind: 'existing'; prop_farm_account_id: number };

export interface FastActivationConfig {
  contract_size: number;
  max_positions: number;
  daily_loss_limit?: number;
  max_drawdown?: number;
}

export type FastActivationRequest = {
  idempotency_key: string;
  winner_id: string;
  sim_account_id: number;
  account: FastActivationAccount;
  config: FastActivationConfig;
} & (
  | { mode: 'normal'; reason?: never; direct_confirmation?: never }
  | { mode: 'operator_direct'; reason: string; direct_confirmation: true }
);

export type FastActivationOutcome = 'loaded' | 'waiting_for_executor' | 'ack_timeout' | 'blocked' | 'conflict' | 'invalid';

export interface FastActivationResponse {
  outcome: FastActivationOutcome;
  committed: boolean;
  /** null means current enablement could not be verified; never assume the seat is off. */
  enabled: boolean | null;
  replayed: boolean;
  assignment_id: number | null;
  prop_farm_account_id: number | null;
  authorization_revision: number;
  configuration_fingerprint: string | null;
  runtime_state: string;
  detail?: string;
}

function isFastActivationResponse(value: unknown): value is FastActivationResponse {
  if (!value || typeof value !== 'object') return false;
  const body = value as Record<string, unknown>;
  return typeof body.outcome === 'string'
    && ['loaded', 'waiting_for_executor', 'ack_timeout', 'blocked', 'conflict', 'invalid'].includes(body.outcome)
    && typeof body.committed === 'boolean'
    && (typeof body.enabled === 'boolean' || body.enabled === null)
    && typeof body.replayed === 'boolean'
    && (typeof body.assignment_id === 'number' || body.assignment_id === null)
    && (typeof body.prop_farm_account_id === 'number' || body.prop_farm_account_id === null)
    && typeof body.authorization_revision === 'number'
    && (typeof body.configuration_fingerprint === 'string' || body.configuration_fingerprint === null)
    && typeof body.runtime_state === 'string'
    && (typeof body.detail === 'string' || body.detail === undefined);
}

/** Preserve typed 409/422 operation receipts; other HTTP failures remain errors. */
async function postFastActivation(request: FastActivationRequest): Promise<FastActivationResponse> {
  const res = await fetch(`${API_URL}/api/live/prop-farm-activations`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  });
  const body = await res.json().catch(() => null) as unknown;
  if (isFastActivationResponse(body) && (res.ok || res.status === 409 || res.status === 422)) return body;
  // This exact error is emitted by schema validation before the domain write.
  // Other untyped responses retain an unknown commit outcome and require replay.
  if (res.status === 422 && body && typeof body === 'object'
    && (body as Record<string, unknown>).code === 'invalid_request') {
    return {
      outcome: 'invalid', committed: false, enabled: false, replayed: false,
      assignment_id: null, prop_farm_account_id: null, authorization_revision: 0,
      configuration_fingerprint: null, runtime_state: 'not_loaded',
      detail: parseApiError(res.status, JSON.stringify(body)),
    };
  }
  throw new Error(parseApiError(res.status, body ? JSON.stringify(body) : ''));
}

// API Functions
export const api = {
  stats: () => fetchAPI<Stats>('/api/stats'),
  statsEnhanced: (init?: RequestInit) => fetchAPI<EnhancedStats>('/api/stats/enhanced', init),
  homeToday: (init?: RequestInit) => fetchAPI<HomeToday>('/api/home/today', init),
  engineStatus: async (init?: RequestInit) =>
    parseEngineStatus(await fetchAPI<unknown>('/api/engine/status', init)),
  
  runs: (params?: { limit?: number; offset?: number; strategy?: string; instrument?: string }) => {
    const searchParams = new URLSearchParams();
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.offset) searchParams.set('offset', String(params.offset));
    if (params?.strategy) searchParams.set('strategy', params.strategy);
    if (params?.instrument) searchParams.set('instrument', params.instrument);
    return fetchAPI<{ runs: Run[]; pagination: { total: number; hasMore: boolean } }>(
      `/api/runs?${searchParams}`
    );
  },
  
  run: (id: string) => fetchAPI<Run>(`/api/runs/${id}`),
  
  winners: () => fetchAPI<Winner[]>('/api/winners'),
  winnerSearch: (query: string, init?: RequestInit) => {
    const searchParams = new URLSearchParams({ q: query });
    return fetchAPI<{ matches: WinnerIdentityMatch[]; truncated: boolean }>(`/api/winners/search?${searchParams}`, init);
  },
  winner: (id: string) => fetchAPI<Winner>(`/api/winners/${id}`),
  
  // V3.4.2 Leaderboard endpoints
  leaderboard: (params?: LeaderboardParams) => {
    const searchParams = new URLSearchParams();
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.offset) searchParams.set('offset', String(params.offset));
    if (params?.strategy) searchParams.set('strategy', params.strategy);
    if (params?.instrument) searchParams.set('instrument', params.instrument);
    if (params?.status) searchParams.set('status', params.status);
    if (params?.phase) searchParams.set('phase', params.phase);
    if (params?.sort) searchParams.set('sort', params.sort);
    if (params?.order) searchParams.set('order', params.order);
    // V3.4.3 new params
    if (params?.profit_period) searchParams.set('profit_period', params.profit_period);
    if (params?.min_pass_rate !== undefined) searchParams.set('min_pass_rate', String(params.min_pass_rate));
    if (params?.max_pass_rate !== undefined) searchParams.set('max_pass_rate', String(params.max_pass_rate));
    if (params?.min_trades_per_day !== undefined) searchParams.set('min_trades_per_day', String(params.min_trades_per_day));
    if (params?.max_trades_per_day !== undefined) searchParams.set('max_trades_per_day', String(params.max_trades_per_day));
    if (params?.min_score !== undefined) searchParams.set('min_score', String(params.min_score));
    if (params?.max_score !== undefined) searchParams.set('max_score', String(params.max_score));
    if (params?.min_profit !== undefined) searchParams.set('min_profit', String(params.min_profit));
    if (params?.max_profit !== undefined) searchParams.set('max_profit', String(params.max_profit));
    if (params?.min_drawdown !== undefined) searchParams.set('min_drawdown', String(params.min_drawdown));
    if (params?.max_drawdown !== undefined) searchParams.set('max_drawdown', String(params.max_drawdown));
    if (params?.min_profit_factor !== undefined) searchParams.set('min_profit_factor', String(params.min_profit_factor));
    if (params?.max_profit_factor !== undefined) searchParams.set('max_profit_factor', String(params.max_profit_factor));
    if (params?.include_legacy) searchParams.set('include_legacy', params.include_legacy);
    if (params?.hide_stale) searchParams.set('hide_stale', 'true');
    if (params?.verdict) searchParams.set('verdict', params.verdict);
    return fetchAPI<{ winners: LeaderboardEntry[] } & PaginatedResponse<LeaderboardEntry>>(
      `/api/leaderboard?${searchParams}`
    );
  },
  
  leaderboardPhase1: (limit = 25, offset = 0) => 
    fetchAPI<{ runs: Run[] } & PaginatedResponse<Run>>(`/api/leaderboard/phase1?limit=${limit}&offset=${offset}`),
  leaderboardPhase2: (limit = 25, offset = 0) => 
    fetchAPI<{ runs: Run[] } & PaginatedResponse<Run>>(`/api/leaderboard/phase2?limit=${limit}&offset=${offset}`),
  leaderboardPhase3: (limit = 25, offset = 0) => 
    fetchAPI<{ runs: Run[] } & PaginatedResponse<Run>>(`/api/leaderboard/phase3?limit=${limit}&offset=${offset}`),
  leaderboardOverall: (limit = 25, offset = 0) =>
    fetchAPI<{ runs: Run[] } & PaginatedResponse<Run>>(`/api/leaderboard/overall?limit=${limit}&offset=${offset}`),

  // #772 Candidate leaderboard — one row per (winner_id, firm), structured gates,
  // per-gate filters + gate-aware sort. Does NOT collapse to category-best.
  candidateLeaderboard: (params?: CandidateLeaderboardParams) => {
    const searchParams = new URLSearchParams();
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.offset) searchParams.set('offset', String(params.offset));
    if (params?.strategy) searchParams.set('strategy', params.strategy);
    if (params?.instrument) searchParams.set('instrument', params.instrument);
    if (params?.firm) searchParams.set('firm', params.firm);
    if (params?.winner_id) searchParams.set('winner_id', params.winner_id);
    if (params?.mode) searchParams.set('mode', params.mode);
    if (params?.account_size !== undefined) searchParams.set('account_size', String(params.account_size));
    if (params?.ny_validated_only) searchParams.set('ny_validated_only', 'true');
    if (params?.execution_verified_only) searchParams.set('execution_verified_only', 'true');
    if (params?.graduated_only) searchParams.set('graduated_only', 'true');
    if (params?.news_safe_only) searchParams.set('news_safe_only', 'true');
    if (params?.contract_compatible_only) searchParams.set('contract_compatible_only', 'true');
    if (params?.min_tpd !== undefined) searchParams.set('min_tpd', String(params.min_tpd));
    if (params?.sort) searchParams.set('sort', params.sort);
    if (params?.order) searchParams.set('order', params.order);
    return fetchAPI<{ candidates: CandidateEntry[] } & PaginatedResponse<CandidateEntry>>(
      `/api/leaderboard/candidates?${searchParams}`
    );
  },

  opportunityCatalog: (init?: RequestInit) =>
    fetchOpportunityCatalog(init),

  opportunities: (params: OpportunityRequestParams, init?: RequestInit) => {
    const searchParams = new URLSearchParams({
      as_of: params.as_of,
      snapshot_id: params.snapshot_id,
      snapshot_hash: params.snapshot_hash,
      ranking_policy_version: params.ranking_policy_version,
      strategy_scope_version: params.strategy_scope_version,
      strategy_scope_fingerprint: params.strategy_scope_fingerprint,
      firm: params.firm,
      product: params.product,
      plan: params.plan,
      account_size: String(params.account_size),
      stage: params.stage,
      currency: params.currency,
      horizon_days: String(params.horizon_days),
      model_version: params.model_version,
      cost_model_version: params.cost_model_version,
      fill_model_version: params.fill_model_version,
      rule_version: params.rule_version,
      ...(params.evidence_tier ? { evidence_tier: params.evidence_tier } : {}),
      ...(params.objective ? { objective: params.objective } : {}),
      max_data_age_days: String(params.max_data_age_days),
      limit: String(params.limit ?? 25),
    });
    if (params.portfolio_snapshot_id) searchParams.set('portfolio_snapshot_id', params.portfolio_snapshot_id);
    if (params.cursor) searchParams.set('cursor', params.cursor);
    return fetchOpportunityContract(`/api/opportunities?${searchParams}`, init);
  },

  // V3.4.2 Learning endpoints (V3.4.5: Enhanced with time filter support)
  scoreDistribution: (period: '7d' | '30d' | '90d' | 'all' | undefined, mode: 'eval' | 'pa', metricVersion?: string, init?: RequestInit) => {
    const searchParams = new URLSearchParams();
    if (period) searchParams.set('period', period);
    searchParams.set('mode', mode);
    if (metricVersion) searchParams.set('metric_version', metricVersion);
    return fetchAPI<ScoreDistributionResponse>(`/api/learning/score-distribution?${searchParams}`, init);
  },
  regimePerformance: (mode: 'eval' | 'pa') =>
    fetchAPI<RegimePerformanceResponse>(`/api/learning/regime-performance?mode=${mode}`),
  activity: (limit = 20, mode?: 'eval' | 'pa', init?: RequestInit) => {
    const searchParams = new URLSearchParams({ limit: String(limit) });
    if (mode) searchParams.set('mode', mode);
    return fetchAPI<ActivityItem[]>(`/api/learning/activity?${searchParams}`, init);
  },
  
  // Heatmaps
  heatmap: () => fetchAPI<HeatmapCell[]>('/api/heatmap'),
  heatmapPhase1: () => fetchAPI<HeatmapCell[]>('/api/heatmap/phase1'),
  heatmapPhase2: () => fetchAPI<HeatmapCell[]>('/api/heatmap/phase2'),
  heatmapPhase3: () => fetchAPI<HeatmapCell[]>('/api/heatmap/phase3'),
  
  regimes: () => fetchAPI<Regime[]>('/api/regimes'),
  
  regimesCurrent: () => fetchAPI<{
    status: 'ok' | 'no_data';
    message?: string;
    data: Array<{
      instrument_id: string;
      regime_id: number;
      regime_name: string;
      color: string;
      detected_at: string;
    }>;
  }>('/api/regimes/current'),
  
  instruments: () => fetchAPI<Array<{ id: string; symbol: string; description: string }>>(
    '/api/instruments'
  ),
  
  strategies: () => fetchAPI<Array<{ id: string; name: string; category: string }>>(
    '/api/strategies'
  ),
  
  bandits: (mode?: 'eval' | 'pa') => fetchAPI<BanditWeight[]>(`/api/bandits${mode ? `?mode=${mode}` : ''}`),
  
  // Apex endpoints
  apexPhase1: () => fetchAPI<Winner[]>('/api/apex/phase1'),
  apexPhase2: () => fetchAPI<Winner[]>('/api/apex/phase2'),
  apexPhase3: () => fetchAPI<Winner[]>('/api/apex/phase3'),
  
  // V3.4.1 Refinement endpoints
  refineWinner: (id: string) => fetchAPI<{ success: boolean; message: string }>(
    `/api/winners/${id}/refine`,
    { method: 'POST' }
  ),
  getRefinement: (id: string) => fetchAPI<{
    refinement_status: string;
    sensitivity_scores: Record<string, number>;
    robustness_score: number;
    refined_improvement_pct: number;
    refinement_runs: Run[];
  }>(`/api/winners/${id}/refinement`),
  winnerDecisionBrief: (id: string, publicationId?: string) => fetchAPI<DecisionBrief>(`/api/winners/${id}/decision-brief${publicationId ? `?publication_id=${encodeURIComponent(publicationId)}` : ''}`),
  winnerBacktestHistory: (id: string) => fetchAPI<BacktestHistory>(`/api/winners/${id}/backtest-history`),
  refinementQueue: () => fetchAPI<Winner[]>('/api/refinement/queue'),
  refinementStats: () => fetchAPI<{
    pending: number;
    in_progress: number;
    completed: number;
    skipped: number;
    avg_improvement: number;
    avg_robustness: number;
  }>('/api/refinement/stats'),

  // V3.6 Category Leaderboard
  categories: (params?: CategoryParams) => {
    const searchParams = new URLSearchParams();
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.offset) searchParams.set('offset', String(params.offset));
    if (params?.strategy) searchParams.set('strategy', params.strategy);
    if (params?.instrument) searchParams.set('instrument', params.instrument);
    if (params?.min_variants) searchParams.set('min_variants', String(params.min_variants));
    if (params?.min_score) searchParams.set('min_score', String(params.min_score));
    if (params?.sort) searchParams.set('sort', params.sort);
    if (params?.order) searchParams.set('order', params.order);
    if (params?.phase) searchParams.set('phase', params.phase);
    if (params?.include_legacy) searchParams.set('include_legacy', 'true');
    return fetchAPI<{ categories: Category[] } & PaginatedResponse<Category>>(
      `/api/categories?${searchParams}`
    );
  },
  
  categoryVariants: (strategy: string, instrument: string, timeframe: string, limit = 50) =>
    fetchAPI<{ variants: CategoryVariant[] }>(
      `/api/categories/${encodeURIComponent(strategy)}/${encodeURIComponent(instrument)}/${encodeURIComponent(timeframe)}/variants?limit=${limit}`
    ),

  // Worker-allocation / refinement controls removed (#1133) — the engine's
  // box-aware governor on ralph-discovery owns allocation now.

  // V4.0: Live Trading
  liveStatus: (init?: RequestInit) => fetchAPI<LiveStatus>('/api/live/status', init),
  liveStrategies: () => fetchAPI<LiveStrategyEntry[]>('/api/live/strategies'),
  liveWinnerScoreHistory: (winnerId: string) =>
    fetchAPI<WinnerScoreHistoryEntry[]>(`/api/live/winners/${winnerId}/score-history`),
  livePositions: (init?: RequestInit) => fetchAPI<LivePosition[]>('/api/live/positions', init),
  liveOrders: (limit = 50, strategyId?: number, init?: RequestInit) => {
    const params = new URLSearchParams({ limit: String(limit) });
    if (strategyId) params.set('strategy_id', String(strategyId));
    return fetchAPI<LiveOrderEntry[]>(`/api/live/orders?${params}`, init);
  },
  liveAccounts: () => fetchAPI<SimAccountEntry[]>('/api/live/accounts'),
  liveStrategyDetail: (id: number, init?: RequestInit) => fetchAPI<StrategyDetailResponse>(`/api/live/strategies/${id}/stats`, init),
  // #1703: slow historical payload — fetched on mount + manual refresh, never on the 5s poll
  liveStrategyHistory: (id: number, params?: { limit?: number; offset?: number }, init?: RequestInit) => {
    const searchParams = new URLSearchParams();
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.offset) searchParams.set('offset', String(params.offset));
    const qs = searchParams.toString();
    return fetchAPI<StrategyHistoryResponse>(`/api/live/strategies/${id}/history${qs ? `?${qs}` : ''}`, init);
  },
  livePnl: () => fetchAPI<LivePnlSummary>('/api/live/pnl'),
  liveWinnersAvailable: () => fetchAPI<AvailableWinner[]>('/api/live/winners-available'),
  // #1986: one server-owned registration + activation transaction. This does
  // not expose copier routes, actors, or gate selections to the browser.
  livePropFarmActivate: (request: FastActivationRequest) =>
    postFastActivation(request),
  liveEnableStrategy: (winnerId: string, config: EnableStrategyConfig) =>
    fetchAPI<LiveStrategyEntry>(`/api/live/strategies/${winnerId}/enable`, {
      method: 'POST',
      body: JSON.stringify(config),
    }),
  liveCreateAssignment: (winnerId: string, config: EnableStrategyConfig) =>
    fetchAPI<LiveStrategyEntry>('/api/live/assignments', {
      method: 'POST',
      body: JSON.stringify({ winner_id: winnerId, ...config }),
    }),
  liveActivationPreview: (id: number) =>
    fetchAPI<ActivationPreview>(`/api/live/assignments/${id}/activation-preview`),
  liveActivateAssignment: (id: number, request: ActivationRequest) =>
    fetchAPI<LiveStrategyEntry & { authorization_id?: string | null; mode: 'normal' | 'override' }>(
      `/api/live/assignments/${id}/activate`,
      { method: 'POST', body: JSON.stringify(request) },
    ),
  liveAuthorizationHistory: (id: number) =>
    fetchAPI<{ authorizations: LiveAuthorization[]; events: AuthorizationEvent[] }>(
      `/api/live/assignments/${id}/authorization-history`,
    ),
  liveDiversificationCheck: (winnerId: string, accountId: number) =>
    fetchAPI<DiversificationCheckResult>(
      `/api/live/diversification-check?winner_id=${encodeURIComponent(winnerId)}&account_id=${accountId}`,
    ),
  liveDisableStrategy: (id: number, expectedUpdatedAt?: string, reason = 'Disabled from Strategy Management') =>
    fetchAPI<{ ok: boolean }>(`/api/live/assignments/${id}/disable`, {
      method: 'POST',
      body: JSON.stringify({
        expected_updated_at: expectedUpdatedAt,
        reason,
        idempotency_key: globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-disable`,
      }),
    }),
  liveRevokeAuthorization: (id: number, expectedUpdatedAt: string, reason: string) =>
    fetchAPI<{ ok: boolean }>(`/api/live/assignments/${id}/authorization/revoke`, {
      method: 'POST',
      body: JSON.stringify({
        expected_updated_at: expectedUpdatedAt,
        reason,
        idempotency_key: globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-revoke`,
      }),
    }),
  liveAddAccount: (name: string, tradovateAccountId: string, environment = 'demo') =>
    fetchAPI<SimAccountEntry>('/api/live/accounts', {
      method: 'POST',
      body: JSON.stringify({ name, tradovate_account_id: tradovateAccountId, environment }),
    }),

  // V4.0: Performance Monitoring
  performanceHistory: (winnerId: string, days = 90) =>
    fetchAPI<WinnerPerformanceEntry[]>(`/api/performance/${winnerId}?days=${days}`),
  performanceDegraded: () => fetchAPI<DegradedWinner[]>('/api/performance/degraded'),

  // Prop Farm Tracking
  propFarmAccounts: (params?: { status?: string; firm?: string }, init?: RequestInit) => {
    const searchParams = new URLSearchParams();
    if (params?.status) searchParams.set('status', params.status);
    if (params?.firm) searchParams.set('firm', params.firm);
    const qs = searchParams.toString();
    return fetchAPI<PropFarmAccount[]>(`/api/prop-farm/accounts${qs ? `?${qs}` : ''}`, init);
  },
  propFarmCreateAccount: (data: Partial<PropFarmAccount>) =>
    fetchAPI<PropFarmAccount>('/api/prop-farm/accounts', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  propFarmUpdateAccount: (id: number, data: Partial<PropFarmAccount>) =>
    fetchAPI<PropFarmAccount>(`/api/prop-farm/accounts/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  propFarmPatchBalance: (id: number, currentBalance: number) =>
    fetchAPI<PropFarmAccount>(`/api/prop-farm/accounts/${id}/balance`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ current_balance: currentBalance }),
    }),
  propFarmSummary: (init?: RequestInit) => fetchAPI<PropFarmSummary>('/api/prop-farm/summary', init),
  propFarmPayouts: (init?: RequestInit) => fetchAPI<PropFarmPayout[]>('/api/prop-farm/payouts', init),
  propFarmPayoutEligibility: (init?: RequestInit) => fetchAPI<PayoutEligibility[]>('/api/prop-farm/payout-eligibility', init),
  propFarmCreatePayout: (data: { account_id: number; amount: number; payout_date: string; processing_days?: number; notes?: string }) =>
    fetchAPI<PropFarmPayout>('/api/prop-farm/payouts', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  propFarmDecisions: (init?: RequestInit) => fetchAPI<PropFarmDecision[]>('/api/prop-farm/decisions', init),
  propFarmCreateDecision: (data: Partial<PropFarmDecision>) =>
    fetchAPI<PropFarmDecision>('/api/prop-farm/decisions', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // Multi-Firm Scoring
  firmCategories: (params: FirmCategoryParams) => {
    return fetchAPI<FirmCategoriesResponse>(
      buildFirmCategoryPath(params)
    );
  },
  winnerFirmScores: (winnerId: string) =>
    fetchAPI<WinnerFirmScore[]>(`/api/winners/${winnerId}/firm-scores`),
  winnerBestFirm: (winnerId: string) =>
    fetchAPI<BestFirmResponse>(`/api/winners/${winnerId}/best-firm`),
  propFarmCandidates: (params?: { firm?: string; phase?: string; limit?: number; offset?: number }) => {
    const searchParams = new URLSearchParams();
    if (params?.firm) searchParams.set('firm', params.firm);
    if (params?.phase) searchParams.set('phase', params.phase);
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.offset) searchParams.set('offset', String(params.offset));
    return fetchAPI<{ candidates: PropFarmCandidate[]; pagination: { total: number; limit: number; offset: number; hasMore: boolean } }>(
      `/api/prop-farm/candidates?${searchParams}`
    );
  },
  firmScoreCoverage: () =>
    fetchAPI<FirmScoreCoverage>('/api/firm-score/coverage'),

  // Risk / concentration (issue #38)
  riskCorrelation: () => fetchAPI<RiskCorrelationResponse>('/api/risk/correlation'),
  riskInstrumentConcentration: () =>
    fetchAPI<RiskInstrumentConcentration[]>('/api/risk/instrument-concentration'),
  riskStrategyTypeConcentration: () =>
    fetchAPI<RiskStrategyTypeConcentration[]>('/api/risk/strategy-type-concentration'),
  riskExposureTimeline: () => fetchAPI<RiskExposurePoint[]>('/api/risk/exposure-timeline'),
};

// ═══════════════════════════════════════════════════════════════════════════
// V4.0 Types
// ═══════════════════════════════════════════════════════════════════════════

// Issue #240 Part A — per-row prop firm account health, joined in from
// prop_farm_accounts + latest nt_account_snapshots row. Null when the strategy
// runs on a non-SimCT sim (forward testing) or when no snapshot has landed.
export interface AccountHealth {
  sim_account_id: number;
  prop_farm_account_id: number;
  prop_account_name: string;
  firm: string;
  account_size: number;
  current_balance: number;
  drawdown_remaining: number | null;
  dd_consumed_pct: number | null;       // 0.0..1.0; clamped at 1.0 when blown
  snapshot_observed_at: string;          // ISO timestamp
  snapshot_age_seconds: number;
}

export interface LiveStatus {
  active_strategies: number;
  open_positions: number;
  daily_pnl: number;
  total_pnl: number;
  strategies: Array<{
    id: number;
    winner_name: string;
    strategy_type: string;
    instrument: string;
    account: string;
    current_position: number;
    daily_pnl: number;
    total_pnl: number;
    is_enabled: boolean;
    position_context: {
      unrealized_pnl: number;
      avg_entry_price: number;
      current_price: number;
      tp_dollars: number;
      sl_dollars: number;
      pct_to_tp: number;
      direction: 'Long' | 'Short';
    } | null;
    account_health: AccountHealth | null;
  }>;
}

export interface LiveStrategyEntry {
  id: number;
  winner_id: string;
  strategy_type_id: string;
  instrument_id: string;
  winner_name: string;
  parameters: Record<string, unknown>;
  sharpe_ratio: number | null;
  apex_potential_score: number | null;
  // V4.1.9: Score tracking for degradation detection
  fresh_score: number | null;
  fresh_score_at: string | null;
  forward_score: number | null;
  recent_score: number | null;
  fresh_net_profit: number | null;
  fresh_total_trades: number | null;
  fresh_win_rate: number | null;
  fresh_profit_factor: number | null;
  fresh_max_drawdown: number | null;
  account_name: string;
  tradovate_account_id: number;
  sim_account_id: number;
  is_enabled: boolean;
  contract_size: number;
  max_positions: number;
  // #565: NULL/0 = limit disabled (bench seats are NULL by design)
  daily_loss_limit: number | null;
  max_drawdown: number | null;
  current_position: number;
  daily_pnl: number;
  total_pnl: number;
  last_signal_time: string | null;
  created_at: string;
  updated_at: string;
  role?: string;
  execution_status?: string | null;
  edge_status?: string | null;
  authorization_id?: string | null;
  authorization_revision?: number | null;
  authorization_actor?: string | null;
  authorization_expires_at?: string | null;
  runtime_loaded_at?: string | null;
  runtime_loaded_fingerprint?: string | null;
  runtime_acknowledged?: boolean;
}

export type EligibilityGateCode =
  | 'edge_rejected'
  | 'execution_verification_pending'
  | 'execution_failed'
  | 'quarantined'
  | 'inactive_account'
  | 'product_not_permissioned'
  | string;

export interface ActivationPreview {
  live_strategy_id: number;
  winner_id: string;
  sim_account_id: number;
  account_name: string;
  winner_name: string;
  edge_status: string | null;
  execution_status: string | null;
  is_enabled: boolean;
  updated_at: string;
  fingerprint: string;
  configuration: {
    assignment?: {
      contract_size?: number;
      max_positions?: number;
      daily_loss_limit?: number | null;
      max_drawdown?: number | null;
      session_start?: string | null;
      session_end?: string | null;
    };
    master?: {
      name?: string;
      broker_account_name?: string | null;
      environment?: string | null;
    };
    active_followers?: Array<{
      id?: number;
      account_name?: string | null;
      firm?: string | null;
      status?: string | null;
    }>;
  };
  gate_codes: EligibilityGateCode[];
  waivable_gate_codes: EligibilityGateCode[];
  operational_blockers: EligibilityGateCode[];
  /** Gates absent from (or with an unknown class in) the SQL taxonomy. */
  unclassified_gate_codes?: EligibilityGateCode[];
  gate_taxonomy?: Array<{
    gate_code: EligibilityGateCode;
    gate_class: string | null;
    ordinary_override_allowed: boolean | null;
    operator_direct_allowed?: boolean | null;
    description?: string | null;
  }>;
  normally_eligible: boolean;
  entry_eligible: boolean;
  active_authorization: LiveAuthorization | null;
  runtime: {
    loaded_at: string | null;
    loaded_fingerprint: string | null;
    acknowledged: boolean;
  };
}

export interface ActivationRequest {
  mode: 'normal' | 'override';
  expected_updated_at: string;
  preview_fingerprint: string;
  idempotency_key: string;
  reason?: string;
  gate_codes?: EligibilityGateCode[];
  expires_at?: string | null;
}

export interface LiveAuthorization {
  id: string;
  live_strategy_id: number;
  revision: number;
  actor: string;
  reason: string;
  gate_codes: EligibilityGateCode[];
  config_fingerprint: string;
  created_at: string;
  expires_at: string | null;
  revoked_at: string | null;
  revoked_by?: string | null;
  revoke_reason?: string | null;
}

export interface AuthorizationEvent {
  id: number;
  authorization_id: string;
  event_type: 'granted' | 'revoked' | 'invalidated' | string;
  actor: string;
  reason: string | null;
  created_at: string;
}

export interface WinnerScoreHistoryEntry {
  computed_at: string;
  fresh_score: number | null;
  forward_score: number | null;
  recent_score: number | null;
  net_profit: number | null;
  total_trades: number | null;
  win_rate: number | null;
  profit_factor: number | null;
  max_drawdown: number | null;
  data_start: string | null;
  data_end: string | null;
  data_days: number | null;
  trigger_type: string | null;
}

export interface LivePosition {
  id: number;
  live_strategy_id: number;
  contract_symbol: string;
  quantity: number;
  avg_entry_price: number;
  current_price: number | null;
  unrealized_pnl: number;
  winner_name: string;
  strategy_type_id: string;
  opened_at: string;
  /** @since #1701 — tick metadata for price formatting. Null when instrument row missing. */
  tick_size: number | null;
  instrument_family: string | null;
}

export interface LiveOrderEntry {
  id: number;
  live_strategy_id: number;
  tradovate_order_id: number | null;
  contract_symbol: string;
  action: string;
  order_type: string;
  quantity: number;
  price: number | null;
  status: string;
  filled_quantity: number;
  avg_fill_price: number | null;
  signal_reason: string | null;
  trade_pnl: number | null;
  exit_price: number | null;
  tp_ticks: string | null;
  sl_ticks: string | null;
  winner_name: string;
  strategy_type_id: string;
  created_at: string;
  filled_at: string | null;
  /** @since #1701 — tick metadata for price formatting. Null when instrument row missing. */
  tick_size: number | null;
  instrument_family: string | null;
}

export interface SimAccountEntry {
  id: number;
  name: string;
  /** Copier/NinjaTrader identity returned by /api/live/accounts when configured. */
  broker_account_name?: string | null;
  /** Copy-master eligibility is server inventory data, never inferred from the name. */
  role?: 'copy_master' | 'bench' | 'test' | 'retired' | null;
  tradovate_account_id: string;
  environment: string;
  is_active: boolean;
  balance: number;
  active_strategies: number;
  total_pnl: number;
  created_at: string;
}

export interface LivePnlSummary {
  total_pnl: number;
  daily_pnl: number;
  strategies: Array<{
    id: number;
    winner_name: string;
    strategy_type_id: string;
    instrument_id: string;
    account_name: string;
    daily_pnl: number;
    total_pnl: number;
    current_position: number;
  }>;
}

export interface AvailableWinner {
  id: string;
  name: string;
  strategy_type_id: string;
  instrument_id: string;
  parameters: Record<string, unknown>;
  sharpe_ratio: number | null;
  apex_potential_score: number | null;
  profit_factor: number | null;
  apex_phase: number | null;
  apex_pass_rate: number | null;
  live_enabled: boolean;
  optimization_score: number;
  base_timeframe: string;
  contract_size: number;
  max_drawdown: number | null;
  is_live: boolean;
}

export interface StrategyStats {
  total_trades: number;
  wins: number;
  losses: number;
  win_rate: number;
  wl_ratio: string;
  total_pnl: number;
  daily_pnl: number;
  avg_win: number;
  avg_loss: number;
  profit_factor: number;
  best_trade: number;
  worst_trade: number;
  expectancy: number;
}

export interface StrategyDailyBreakdown {
  trade_date: string;
  trades: number;
  pnl: number;
  wins: number;
  losses: number;
}

export interface StrategyTrade {
  id: number;
  contract_symbol: string;
  quantity: number;
  entry_price: number;
  exit_price: number;
  pnl: number;
  opened_at: string;
  closed_at: string;
}

// #656: recent backtest trades for the strategy detail page
export interface BacktestTrade {
  id: number;
  direction: 'Long' | 'Short';
  entry_price: number;
  exit_price: number;
  pnl: number;
  exit_reason: string | null;
  entry_time: string | null;
  exit_time: string | null;
}

export interface BacktestMeta {
  available: boolean;
  window_days: number;
  source: 'fresh' | 'discovery';
  computed_at: string | null;
  backtest_end: string | null; // fresh data end or the discovery run's configured end date
  latest_trade_at: string | null; // the latest backtest exit actually shown (window anchor)
  // #1703: the slim /stats fast path returns counts only — shown_trades/latest_trade_at are
  // computed solely by /history, so they may be null on the fast-path meta.
  shown_trades: number | null;
  total_backtest_trades: number;
  scaled_to_contracts: number | null; // null = seat contract_size unavailable; pnl shown per 1 contract
}

// #656: every strategy that has run on this seat (sim_account_id), for replacement provenance
export interface AccountHistoryEntry {
  live_strategy_id: number;
  winner_name: string;
  strategy_type_id: string;
  instrument_id: string;
  is_enabled: boolean;
  is_current: boolean;
  deployed_at: string;
  first_trade_at: string | null;
  last_trade_at: string | null;
  trade_count: number;
  total_pnl: number;
}

export interface StrategyDetailResponse {
  strategy: LiveStrategyEntry;
  stats: StrategyStats;
  daily_breakdown: StrategyDailyBreakdown[];
  trades: StrategyTrade[];
  // #656 — optional: a stale API (deploy-parity gap) may predate these fields, and the
  // consumer guards them with optional access (?. / || []). The type reflects that reality.
  // #1703 — the slim /stats fast poll omits backtest_trades entirely; fetch history instead.
  backtest_trades?: BacktestTrade[];
  backtest_meta?: BacktestMeta;
  account_history?: AccountHistoryEntry[];
}

// #1703: paginated historical payload for the strategy detail page. Fetched on
// mount + manual refresh; the 5s poll keeps hitting the slim /stats endpoint.
export interface StrategyHistoryPagination {
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
}

export interface StrategyHistoryResponse {
  strategy_id: number;
  generated_at: string; // explicit response version marker
  trade_source: string; // explicit provenance: 'live_positions' (gotcha #24)
  trades_floor: string; // explicit: positions before this date are excluded
  pagination: StrategyHistoryPagination;
  trades: StrategyTrade[];
  // Self-contained historical copies. Optional per the #656 deploy-parity guard:
  // a stale API that predates #1703 serves 404 here and the consumer falls back
  // to the /stats payload instead.
  daily_breakdown?: StrategyDailyBreakdown[];
  account_history?: AccountHistoryEntry[];
  backtest_trades?: BacktestTrade[];
  backtest_meta?: BacktestMeta;
  backtest_source?: 'fresh' | 'discovery';
}

export interface EnableStrategyConfig {
  sim_account_id: number;
  contract_size?: number;
  // #565: omit (undefined) = API derives from the seat's firm + trail type.
  // Explicit null = "no limit" (gate disabled). Explicit number = operator override.
  max_drawdown?: number | null;
  daily_loss_limit?: number | null;
  max_positions?: number;
}

// Issue #41: diversification check at deploy time
export type DiversificationMatchType = 'exact' | 'instrument' | 'strategy_type';
export type DiversificationLevel = 'exact' | 'high' | 'medium' | 'none';
export type DiversificationSeverity = 'critical' | 'warning' | 'info';

export interface DiversificationMatch {
  live_strategy_id: number;
  sim_account_id: number;
  winner_id: string;
  winner_name: string;
  strategy_type: string;
  instrument: string;
  account_name: string;
  match_type: DiversificationMatchType;
}

export interface DiversificationWarning {
  severity: DiversificationSeverity;
  message: string;
  reference?: string;
}

export interface DiversificationCheckResult {
  winner: {
    id: string;
    name: string;
    strategy_type: string;
    instrument: string;
  };
  similarity: {
    level: DiversificationLevel;
    matches: DiversificationMatch[];
  };
  account_exposure: {
    account_id: number;
    account_name: string;
    enabled_count: number;
    instruments: string[];
    strategy_types: string[];
  } | null;
  warnings: DiversificationWarning[];
}

export interface WinnerPerformanceEntry {
  id: number;
  winner_id: string;
  eval_date: string;
  current_net_profit: number | null;
  current_sharpe: number | null;
  current_profit_factor: number | null;
  current_max_drawdown: number | null;
  current_win_rate: number | null;
  current_total_trades: number | null;
  current_apex_score: number | null;
  profit_delta: number | null;
  sharpe_delta: number | null;
  apex_score_delta: number | null;
  degradation_flag: boolean;
  degradation_reason: string | null;
}

export interface DegradedWinner {
  winner_id: string;
  winner_name: string;
  strategy_type_id: string;
  instrument_id: string;
  eval_date: string;
  degradation_reason: string;
  current_sharpe: number | null;
  current_apex_score: number | null;
}

// ═══════════════════════════════════════════════════════════════════════════
// Prop Farm Types
// ═══════════════════════════════════════════════════════════════════════════

export interface PropFarmAccount {
  id: number;
  /** The tracking API accepts supported provider identifiers beyond the scored PropFirm union. */
  firm: string;
  account_name: string | null;
  account_size: number;
  drawdown_type: 'trailing' | 'eod' | null;
  winner_id: string | null;
  winner_name: string | null;
  sim_account_id: number | null;
  sim_account_name: string | null;
  strategy_type: string | null;
  instrument: string | null;
  status: 'eval' | 'eval_passed' | 'pa_pending' | 'pa_active' | 'funded' | 'blown' | 'payout_received' | 'closed';
  eval_cost: number | null;
  activation_cost: number | null;
  eval_start_date: string | null;
  eval_pass_date: string | null;
  pa_activation_date: string | null;
  first_payout_date: string | null;
  blown_date: string | null;
  current_balance: number | null;
  total_payouts: number;
  notes: string | null;
  created_at: string;
  updated_at: string;
  balance_updated_at: string | null;
  high_water_mark: number | null;
  drawdown_remaining: number | null;
}

export interface PropFarmSummary {
  total_invested: number;
  total_payouts: number;
  net_pnl: number;
  roi_pct: number;
  total_accounts: number;
  active_accounts: number;
  eval_accounts: number;
  pa_accounts: number;
  funded_accounts: number;
  blown_accounts: number;
  firm_breakdown: Array<{
    firm: string;
    invested: number;
    payouts: number;
    net_pnl: number;
    total_accounts: number;
    active_accounts: number;
  }>;
}

// One row per funded account, as computed by the Python payout-eligibility job
// (engine/src/jobs/payout_eligibility.py). Every rule lives there; this is a
// read-only projection. NUMERIC columns arrive from postgres as strings.
export interface PayoutEligibility {
  account_id: number;
  account_name: string | null;
  firm: string;
  status: string;
  snapshot_date: string;
  verdict: 'eligible' | 'not_eligible' | 'cannot_determine';
  /** Whole days since snapshot_date; null when the API could not determine it (#1424). */
  snapshot_age_days: number | null;
  /** True when the snapshot is older than the producer's expected cadence, or its age is unknown. */
  stale: boolean;
  /** Verdict safe to act on: the raw verdict when fresh, 'unknown' when stale. */
  effective_verdict: 'eligible' | 'not_eligible' | 'cannot_determine' | 'unknown';
  withdrawable_amount: string | null;
  payout_ordinal: number | null;
  total_profit: string | null;
  max_day_profit: string | null;
  max_day_date: string | null;
  consistency_ratio: string | null;
  consistency_threshold: string | null;
  qualifying_days: number | null;
  qualifying_days_required: number | null;
  buffer_above_floor: string | null;
  binding_constraint: string | null;
  binding_constraint_detail: string | null;
  next_eligible_date: string | null;
  data_quality_flags: string[] | null;
  computed_at: string;
}

export interface PropFarmPayout {
  id: number;
  account_id: number;
  account_name: string;
  firm: string;
  amount: number;
  payout_date: string;
  processing_days: number | null;
  notes: string | null;
  created_at: string;
}

export interface PropFarmDecision {
  id: number;
  decision_date: string;
  accounts_purchased: number;
  total_spent: number;
  strategies_selected: unknown;
  rationale: string | null;
  portfolio_status: unknown;
  created_at: string;
}

// ═══════════════════════════════════════════════════════════════════════════
// Multi-Firm Scoring Types
// ═══════════════════════════════════════════════════════════════════════════

export type PropFirm = 'apex' | 'tradeify' | 'bulenox' | 'mffu' | 'lucid';

export interface WinnerFirmScore {
  id: number;
  winner_id: string;
  firm: string;
  eval_score: number | null;
  eval_pass_rate: number | null;
  eval_avg_days: number | null;
  pa_score: number | null;
  pa_survival_rate: number | null;
  pa_avg_cycles: number | null;
  compatible: boolean;
  scored_at: string | null;
  // Apex baseline scores from winners/runs tables (joined by API)
  apex_potential_score: number | null;
  apex_pass_rate: number | null;
  apex_eval_score: number | null;
  apex_pa_score: number | null;
  apex_payout_score: number | null;
  contract_size: number | null;
}

// Issue #42: best-firm-for-winner recommendation payload
export interface BestFirmCost {
  eval: number;
  activation: number;
  monthly: number;
  first_payout_cap: number;
  total_to_funded: number;
  structure: 'one-time' | 'monthly';
}

export interface BestFirmAccountRef {
  sim_account_id: number;
  sim_account_name: string;
  account_name: string;
  status: string;
  account_size?: number;
}

export interface BestFirmRanking {
  firm: string;
  firm_label: string;
  account_size: number;
  score: number;
  ranking_score: number;
  eval_pass_rate: number | null;
  eval_avg_days: number | null;
  pa_survival_rate: number | null;
  compatible: boolean;
  headroom_enabled: number;
  open_account_count: number;
  cost: BestFirmCost | null;
  blocked_reason: string | null;
}

export interface BestFirmResponse {
  winner: {
    id: string;
    name: string;
    strategy_type: string;
    instrument: string;
    contract_size: number | null;
  };
  recommendation: {
    firm: string;
    firm_label: string;
    account_size: number;
    score: number;
    ranking_score: number;
    eval_pass_rate: number | null;
    eval_avg_days: number | null;
    pa_survival_rate: number | null;
    pa_avg_cycles: number | null;
    cost: BestFirmCost | null;
    reasons: string[];
    diversification: {
      enabled_count: number;
      open_account_count: number;
      recommended_account: BestFirmAccountRef | null;
      all_available_accounts: BestFirmAccountRef[];
      pivot_reason: string | null;
    };
    blocked_reason: string | null;
  };
  ranking: BestFirmRanking[];
}

export interface PropFarmCandidate {
  id: string;
  name: string;
  strategy_type_id: string;
  instrument_id: string;
  parameters: Record<string, unknown>;
  apex_potential_score: number | null;
  apex_pass_rate: number | null;
  optimization_score: number;
  base_timeframe: string;
  contract_size: number;
  max_drawdown: number | null;
  phase1_score: number | null;
  phase2_score: number | null;
  phase3_score: number | null;
  // Firm-specific fields (present when ?firm= is set)
  firm?: string;
  firm_eval_score?: number | null;
  firm_eval_pass_rate?: number | null;
  firm_eval_avg_days?: number | null;
  firm_pa_score?: number | null;
  firm_pa_survival_rate?: number | null;
  firm_pa_avg_cycles?: number | null;
  firm_compatible?: boolean;
  firm_scored_at?: string | null;
  firm_data_end?: string | null;
  firm_error?: string | null;
  firm_score_status?: 'pending' | 'scored' | 'stale' | 'error' | 'incompatible';
}

export interface FirmScoreCoverage {
  total_active_winners: number;
  by_firm: Array<{
    firm: string;
    account_size: number;
    scored: number;
    pending: number;
    stale: number;
    errors: number;
    incompatible: number;
    coverage_pct: number;
    last_scored: string | null;
  }>;
  last_run: {
    id: number;
    started_at: string;
    finished_at: string;
    scored: number;
    errors: number;
    skipped: number;
    time_budget_hit: boolean;
    unscored_remaining: number;
    run_mode: string;
    duration_min: number;
  } | null;
  recent_runs: Array<{
    started_at: string;
    scored: number;
    errors: number;
    unscored_remaining: number;
    run_mode: string;
  }>;
}

// ═══════════════════════════════════════════════════════════════════════════
// Risk / Concentration Types (issue #38)
// ═══════════════════════════════════════════════════════════════════════════

export interface RiskCorrelationStrategy {
  id: number;
  winner_name: string;
  strategy_type: string;
  instrument: string;
  account: string;
  is_enabled: boolean;
  trade_count: number;
}

export interface RiskCorrelationResponse {
  days: string[];
  strategies: RiskCorrelationStrategy[];
  matrix: (number | null)[][];
}

export interface RiskInstrumentConcentration {
  instrument: string;
  enabled_count: number;
  strategies: Array<{
    strategy_id: number;
    winner_name: string;
    strategy_type: string;
    account: string;
  }>;
}

export interface RiskStrategyTypeConcentration {
  strategy_type: string;
  enabled_count: number;
  strategies: Array<{
    strategy_id: number;
    winner_name: string;
    instrument: string;
    account: string;
  }>;
}

export interface RiskExposurePoint {
  minute_of_day: number;
  avg_positions: number;
  max_positions: number;
}
