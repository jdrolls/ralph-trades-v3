import React from 'react';
import { describe, expect, test } from 'bun:test';
import { renderToStaticMarkup } from 'react-dom/server';
import OpportunityLeaderboard from './OpportunityLeaderboard';

const row = {
  winner_id: 'winner-1', evaluation_key: 'economic-a', rank: 1, recommendation_eligible: true, readiness: 'execution_verified', reasons: [],
  identity: { winner_name: 'Cash strategy', strategy_type: 'orb', instrument: 'NQ.v.0', session: 'RTH' },
  economics: { net_received: 1500, trader_received: 1675, gross_received: 1700, expected_purchase_outlay: 100, currency: 'USD', first_payout_probability: 0.6, time_to_first_cash_days: 12, fees: { evaluation: 10, activation: 20, renewal: 30, payout: 40, transaction: 5, total: 105 } },
  uncertainty: { method: 'empirical', effective_sample_size: 4, p05: -200, p95: 4000 },
  recent_30d_evidence: { outcome_count: 20, net_result: -250 }, comparable_evidence: { independent_outcome_groups: 3, failure_groups: 1 },
  execution_proof: { type: 'archetype_certificate', status: 'certified', key: 'orb:NQ:RTH' }, provenance: { data_end: '2026-09-13', data_as_of: '2026-09-14' },
  exposure: { annotation: null, reason: 'portfolio_exposure_not_requested' },
  longer_oos_context: { trade_count: 50, expectancy: 12.5, window_start: '2026-01-01', window_end: '2026-06-01' },
  historical_edge: { verdict: 'edge_validated', model_version: 'edge-v1', window_start: '2026-01-01', window_end: '2026-06-01' },
  links: { explorer: '/explorer/winner-1' },
};
const response = { request: { horizon_days: 90, firm: 'apex', product: 'performance-account', plan: '50k-eod-trailing', account_size: 50000, evidence_tier: 'actionable' }, snapshot: { as_of: '2026-09-14' }, availability: { healthy: true, source_available: true, status: 'actionable', counts: { considered: 1, recommendation_eligible: 1, excluded: 0 }, reason_counts: {} }, recommendation: { winner_id: 'winner-1' }, items: [row] };

describe('OpportunityLeaderboard', () => {
  test('renders responsive layouts, decision fields, and accessible evidence disclosure', () => {
    const html = renderToStaticMarkup(React.createElement(OpportunityLeaderboard, { response }));
    expect(html).toContain('hidden overflow-x-auto lg:block');
    expect(html).toContain('lg:hidden');
    expect(html).toContain('Net received cash');
    expect(html).toContain('$1,500');
    expect(html).toContain('Actual received payouts are not included');
    expect(html).toContain('Evidence and provenance');
    expect(html).toContain('Execution diagnostics');
    expect(html).toContain('Recommended next account');
    expect(html).toContain('href="/explorer/winner-1"');
  });

  test('preserves server order and does not present an empty healthy pool on errors', () => {
    const second = { ...row, winner_id: 'winner-2', evaluation_key: 'economic-b', rank: 2, identity: { ...row.identity, winner_name: 'Second strategy' } };
    const html = renderToStaticMarkup(React.createElement(OpportunityLeaderboard, { response: { ...response, items: [row, second] } }));
    expect(html.indexOf('Cash strategy')).toBeLessThan(html.indexOf('Second strategy'));
    expect(renderToStaticMarkup(React.createElement(OpportunityLeaderboard, { error: 'request failed' }))).toContain('Unable to load opportunities');
    expect(renderToStaticMarkup(React.createElement(OpportunityLeaderboard, { response: { ...response, items: [], availability: { ...response.availability, healthy: true } } }))).toContain('No opportunities in this snapshot');
    const degraded = { ...response, items: [], availability: { ...response.availability, healthy: false, status: 'snapshot_changed_during_pagination' } };
    expect(renderToStaticMarkup(React.createElement(OpportunityLeaderboard, { response: degraded }))).toContain('snapshot changed during pagination');
  });

  test('keeps negative PA cash visible and does not label rows by approval tier', () => {
    const negative = { ...row, economics: { ...row.economics, net_received: -100 } };
    const experimental = {
      ...response,
      items: [negative],
    };
    const html = renderToStaticMarkup(React.createElement(OpportunityLeaderboard, { response: experimental }));
    expect(html).toContain('Executable order data');
    expect(html).not.toContain('Experimental');
    expect(html).toContain('text-red-300');
    expect(html).toContain('-$100');
  });

  test('uses evaluation pass probability as the evaluation objective', () => {
    const evaluation = {
      ...response,
      request: { ...response.request, stage: 'new_eval_attempt' },
      items: [{ ...row, economics: { ...row.economics, pass_probability: 0.72, evaluation: { pass_probability: 0.72 } } }],
    };
    const html = renderToStaticMarkup(React.createElement(OpportunityLeaderboard, { response: evaluation }));
    expect(html).toContain('Eval pass probability');
    expect(html).toContain('72.0%');
    expect(html).toContain('canonical objective');
  });
});
