import React from 'react';
import { describe, expect, test } from 'bun:test';
import { renderToStaticMarkup } from 'react-dom/server';
import CategoryLeaderboard from './CategoryLeaderboard';
import { buildFirmCategoryPath, buildFirmCategorySearchParams } from '@/lib/api';

const row = {
  strategy_type_id: 'orb', instrument_id: 'NQ.v.0', timeframe: '1m',
  category_key: 'orb:NQ.v.0:1m', firm: 'apex', phase: 'eval',
  variant_count: 4, compatible_count: 3, best_winner_id: 'winner-1',
  best_winner_name: 'Honest winner', best_winner_params: {}, display_score: 100,
  ranking_score: 2.5, discovery_score: 99.33,
  ranking_provenance: 'uncapped current risk adjusted',
  display_score_provenance: 'capped display score', pass_rate: 82, duration: 4.3,
  duration_label: 'Average eval days to pass', duration_unit: 'days', rescored_at: '2026-07-14T00:00:00Z',
  fresh_data_end: '2026-07-13T00:00:00Z', staleness_days: 2, stale: false,
  eligibility_status: 'Eligible', status_reason: 'Current causal evidence is eligible',
};

const render = (category) => renderToStaticMarkup(React.createElement(CategoryLeaderboard, {
  categories: [category], loading: false, expandedKey: null, onToggle: () => {}, page: 1, pageSize: 25,
}));

describe('firm-category dashboard contract', () => {
  test('firm switching and all server filters map into the canonical request', () => {
    const query = buildFirmCategorySearchParams({
      firm: 'tradeify', phase: 'pa', strategy: 'orb', instrument: 'NQ.v.0',
      hide_stale: true, eligible_only: true, sort: 'score', order: 'desc',
    });
    expect(query.get('phase')).toBe('pa');
    expect(query.get('strategy')).toBe('orb');
    expect(query.get('instrument')).toBe('NQ.v.0');
    expect(query.get('hide_stale')).toBe('true');
    expect(query.get('eligible_only')).toBe('true');
    expect(buildFirmCategoryPath({ firm: 'tradeify', phase: 'pa' }).startsWith('/api/categories/firm/tradeify?')).toBe(true);
  });

  test('one renderer exposes consistent desktop columns and mobile labels', () => {
    const html = render(row);
    for (const label of ['Representative', 'Status', 'Score', 'Pass Rate', 'Duration', 'Updated / cutoff', 'Variants', 'Compatible']) expect(html).toContain(label);
    expect(html).toContain('hidden lg:block');
    expect(html).toContain('lg:hidden');
    expect(html).toContain('Honest winner');
  });

  test('stale state and freshness provenance are visible in both layouts', () => {
    const html = render({ ...row, eligibility_status: 'Stale', stale: true, status_reason: 'Current score data is stale' });
    expect(html.match(/Stale/g)?.length).toBeGreaterThanOrEqual(2);
    expect(html).toContain('Data cutoff');
    expect(html).toContain('uncapped current risk adjusted');
  });

  test('expansion is keyboard-addressable and documents the normalized replacement', () => {
    const html = renderToStaticMarkup(React.createElement(CategoryLeaderboard, {
      categories: [row], loading: false, expandedKey: row.category_key, onToggle: () => {}, page: 1, pageSize: 25,
    }));
    expect(html).toContain('aria-expanded="true"');
    expect(html).toContain('deliberately replaces Apex-only variant scoring');
  });
});
