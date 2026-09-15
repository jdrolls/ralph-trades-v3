import { describe, expect, test } from 'bun:test';
import { buildDiscoveryResponse, rankDiscoveryCandidates } from './discovery-contract';

const candidate = (id: string, strength: number | null, pass: number | null, diversity_key = id) => ({
  candidate_id: id, diversity_key,
  research: { recommendation_eligible: true, status: 'qualified', recent: { status: 'observed_positive', strength, net_profit: strength === null ? null : strength, max_drawdown: 10, trades: 20 }, forward: { pass_probability_5_sessions: pass } },
  execution: { status: 'research_only' }, economic: { status: 'unknown', costs: null },
});

describe('fee-independent discovery contract', () => {
  test('ranks recent strength then deadline probability and keeps execution separate', () => {
    const ranked = rankDiscoveryCandidates({ items: [candidate('slow', 80, 0.9), candidate('fast', 90, 0.5)] });
    expect(ranked.map((row) => row.candidate_id)).toEqual(['slow', 'fast']);
    expect(ranked[0].reasons).toEqual(['costs_unknown_until_supplied', 'eval_pass_probability_included', 'execution_readiness_separate', 'recent_strength_included']);
  });

  test('does not pad a shortlist and collapses duplicate diversity keys', () => {
    const ranked = rankDiscoveryCandidates({ items: [candidate('a', 10, 0.5, 'orb:NQ'), candidate('b', 9, 0.9, 'orb:NQ')] });
    expect(ranked).toHaveLength(1);
  });

  test('pinned publication gives stable pagination and keeps missing costs unknown', () => {
    const publication = { publication_id: 'pub-1', as_of: '2026-09-15T00:00:00Z', items: [candidate('a', 1, 0.1)] };
    const first = buildDiscoveryResponse(publication, 'pub-1', 1, 0);
    const second = buildDiscoveryResponse(publication, 'pub-1', 1, 0);
    expect(first.pagination.result_set_hash).toBe(second.pagination.result_set_hash);
    expect(first.items[0].economic).toEqual({ status: 'unknown', costs: null });
    expect(first.policy.validation_status).toBe('requires_historical_validation');
  });
});
