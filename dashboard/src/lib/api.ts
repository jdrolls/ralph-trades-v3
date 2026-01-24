/**
 * Ralph Trades V3 - API Client
 */

const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:4000';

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
  score_distribution: Array<{ bucket: number; count: number }>;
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
}

export interface LeaderboardEntry extends Winner {
  optimization_score: number;
  phase1_score: number;
  phase2_score: number;
  phase3_score: number;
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

export interface LeaderboardParams {
  limit?: number;
  offset?: number;
  strategy?: string;
  instrument?: string;
  phase?: string;
  sort?: string;
  order?: 'asc' | 'desc';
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
    if (params?.phase) searchParams.set('phase', params.phase);
    if (params?.sort) searchParams.set('sort', params.sort);
    if (params?.order) searchParams.set('order', params.order);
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
  
  // V3.4.2 Learning endpoints
  scoreDistribution: () => fetchAPI<Array<{ bucket: number; count: number }>>('/api/learning/score-distribution'),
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
};
