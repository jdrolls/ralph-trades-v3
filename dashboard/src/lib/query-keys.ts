export const queryKeys = {
  engineStatus: ['engine-status'] as const,
  liveStatus: ['live-status'] as const,
  livePositions: ['live-positions'] as const,
  liveOrders: (limit = 50, strategyId?: number) =>
    ['live-orders', limit, strategyId ?? null] as const,
  liveStrategyDetail: (id: number) => ['live-strategy-detail', id] as const,
  liveStrategyHistory: (id: number, offset = 0) => ['live-strategy-history', id, offset] as const,
  liveStrategies: ['live-strategies'] as const,
  homeToday: ['home-today'] as const,
  statsEnhanced: ['stats-enhanced'] as const,
  activity: (limit: number) => ['activity', limit] as const,
  scoreDistribution: (period: string) => ['score-distribution', period] as const,
  propFarm: (filter: unknown) => ['prop-farm', filter] as const,
  health: ['health'] as const,
};
