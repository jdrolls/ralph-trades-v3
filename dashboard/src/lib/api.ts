/**
 * Ralph Trades V3 - API Client
 */

// Use relative URLs - Next.js rewrites proxy /api/* to the Hono API server
// This works both locally (via rewrite to localhost:4000) and via Cloudflare tunnel
const API_URL = '';

async function fetchAPI<T>(endpoint: string, options?: RequestInit): Promise<T> {
  const res = await fetch(`${API_URL}${endpoint}`, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...options?.headers,
    },
  });
  
  if (!res.ok) {
    throw new Error(`API Error: ${res.status}`);
  }
  
  return res.json();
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
  };
  top_performers: Array<{
    id: string;
    strategy_type_id: string;
    instrument_id: string;
    apex_phase: number;
    optimization_score: number;
  }>;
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
  
  // V3.4.2 Phase scores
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
  apex_phase1_avg_days?: number;
  apex_phase2_avg_days?: number;
  apex_phase3_avg_days?: number;
  
  // V3.8 Timeframe exploration
  base_timeframe?: string;
  required_timeframes?: string[];
}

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

export interface ActivityItem {
  run_id: string;
  strategy_type_id: string;
  instrument_id: string;
  passed: boolean;
  score: number;
  timestamp: string;
  failure_reason?: string;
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
}

// API Functions
export const api = {
  stats: () => fetchAPI<Stats>('/api/stats'),
  statsEnhanced: () => fetchAPI<EnhancedStats>('/api/stats/enhanced'),
  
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
  
  // V3.4.2 Learning endpoints (V3.4.5: Enhanced with time filter support)
  scoreDistribution: (period?: '7d' | '30d' | '90d' | 'all') => 
    fetchAPI<{
      distribution: Array<{ bucket: number; count: number; percentage: number }>;
      metadata: { total_count: number; avg_score: number; median_score: number; period: string };
    }>(`/api/learning/score-distribution${period ? `?period=${period}` : ''}`),
  regimePerformance: () => fetchAPI<RegimePerformance[]>('/api/learning/regime-performance'),
  activity: (limit = 20) => fetchAPI<ActivityItem[]>(`/api/learning/activity?limit=${limit}`),
  
  // Heatmaps
  heatmap: () => fetchAPI<HeatmapCell[]>('/api/heatmap'),
  heatmapPhase1: () => fetchAPI<HeatmapCell[]>('/api/heatmap/phase1'),
  heatmapPhase2: () => fetchAPI<HeatmapCell[]>('/api/heatmap/phase2'),
  heatmapPhase3: () => fetchAPI<HeatmapCell[]>('/api/heatmap/phase3'),
  
  regimes: () => fetchAPI<Regime[]>('/api/regimes'),
  
  regimesCurrent: () => fetchAPI<Array<{ instrument_id: string; regime_name: string; color: string }>>(
    '/api/regimes/current'
  ),
  
  instruments: () => fetchAPI<Array<{ id: string; symbol: string; description: string }>>(
    '/api/instruments'
  ),
  
  strategies: () => fetchAPI<Array<{ id: string; name: string; category: string }>>(
    '/api/strategies'
  ),
  
  bandits: () => fetchAPI<BanditWeight[]>('/api/bandits'),
  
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
    return fetchAPI<{ categories: Category[] } & PaginatedResponse<Category>>(
      `/api/categories?${searchParams}`
    );
  },
  
  categoryVariants: (strategy: string, instrument: string, timeframe: string, limit = 50) =>
    fetchAPI<{ variants: CategoryVariant[] }>(
      `/api/categories/${encodeURIComponent(strategy)}/${encodeURIComponent(instrument)}/${encodeURIComponent(timeframe)}/variants?limit=${limit}`
    ),

  // V3.4.4 Refinement Mode Control
  getEngineMode: () => fetchAPI<{
    mode: 'discovery' | 'refinement';
    discovery_workers: number;
    refinement_workers: number;
    last_update: string | null;
    started_at?: string;
    stopped_at?: string;
  }>('/api/engine/mode'),
  
  startRefinement: (options?: { discovery_workers?: number; refinement_workers?: number }) => 
    fetchAPI<{
      success: boolean;
      message: string;
      mode: { mode: string; discovery_workers: number; refinement_workers: number };
      queue: { pending: number; in_progress: number; completed: number };
    }>('/api/refinement/start', {
      method: 'POST',
      body: JSON.stringify(options || {}),
    }),
  
  stopRefinement: (options?: { discovery_workers?: number }) => 
    fetchAPI<{
      success: boolean;
      message: string;
      mode: { mode: string; discovery_workers: number; refinement_workers: number };
    }>('/api/refinement/stop', {
      method: 'POST',
      body: JSON.stringify(options || {}),
    }),
};
