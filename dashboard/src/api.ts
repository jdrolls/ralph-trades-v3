/**
 * Ralph Trades V3 - API Client
 */

// Default to a relative base so browser requests hit the same-origin `/api/*`
// rewrite in next.config.js (→ http://localhost:4000), making the dashboard
// host-agnostic behind the Cloudflare tunnel. All callers are client components,
// so an absolute origin is never needed (and would point at the viewer's host).
const API_URL = process.env.NEXT_PUBLIC_API_URL || '';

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
  // Apex metrics (Base)
  apex_phase: number | null;
  apex_pass_rate: number | null;
  apex_contracts: number | null;
  apex_avg_days: number | null;
  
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

// API Functions
export const api = {
  stats: () => fetchAPI<Stats>('/api/stats'),
  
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
  
  bandits: () => fetchAPI<Array<{
    strategy_type_id: string;
    instrument_id: string;
    regime_name: string;
    total_trials: number;
    total_wins: number;
    win_rate: number;
  }>>('/api/bandits'),
  
  // Apex endpoints
  apexPhase1: () => fetchAPI<Winner[]>('/api/apex/phase1'),
  apexPhase2: () => fetchAPI<Winner[]>('/api/apex/phase2'),
  apexPhase3: () => fetchAPI<Winner[]>('/api/apex/phase3'),
};
