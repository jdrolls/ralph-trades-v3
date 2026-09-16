import React from 'react';
import { describe, expect, test } from 'bun:test';
import { renderToStaticMarkup } from 'react-dom/server';
import ExplorerIdentityMatches, { ExplorerSearchState, partitionExplorerResults } from './ExplorerIdentityMatches';
import ExplorerWinnerCard from './ExplorerWinnerCard';

describe('ExplorerIdentityMatches', () => {
  test('links an excluded discovery candidate and explains its rejection without a deployment claim', () => {
    const html = renderToStaticMarkup(React.createElement(ExplorerIdentityMatches, { matches: [{
      id: '2510b94e-bad5-491d-824b-35c26e293638',
      name: 'Quantum Sentinel-03fb',
      strategy_type_id: 'bb_fade',
      instrument_id: 'NG.v.0',
      status: 'discovered',
      sl_floor_status: 'pass',
      edge_status: 'edge_rejected',
      created_at: '2026-08-22T20:09:12Z',
      exclusion_reasons: ['Out-of-sample edge validation rejected'],
    }] }));

    expect(html).toContain('Excluded from the default Explorer list');
    expect(html).toContain('Out-of-sample edge validation rejected');
    expect(html).toContain('href="/explorer/2510b94e-bad5-491d-824b-35c26e293638"');
    expect(html).toContain('authoritative lifecycle and deployment status');
    expect(html).not.toContain('Validated strategy');
    expect(html).not.toContain('Deploy now');
  });

  test('keeps an eligible older strategy in the normal Explorer result set', () => {
    const shadow = {
      id: 'fc7a5340-f3a1-46dd-8cd5-f8194700e9ca',
      name: 'Shadow Samurai-58ba',
      strategy_type_id: 'stoch_pop',
      instrument_id: 'MGC.v.0',
      status: 'discovered',
      sl_floor_status: 'pass',
      edge_status: 'edge_validated',
      created_at: '2026-08-13T13:48:31Z',
      exclusion_reasons: [],
    };
    const results = partitionExplorerResults([shadow]);

    expect(results.eligible).toEqual([shadow]);
    expect(results.excluded).toEqual([]);

    const html = renderToStaticMarkup(React.createElement(ExplorerWinnerCard, { winner: shadow }));
    expect(html).toContain('Shadow Samurai-58ba');
    expect(html).toContain('href="/explorer/fc7a5340-f3a1-46dd-8cd5-f8194700e9ca"');
    expect(html).not.toContain('Excluded from the default Explorer list');
  });

  test('does not present a failed server search as a true empty result', () => {
    const html = renderToStaticMarkup(React.createElement(ExplorerSearchState, {
      query: 'Shadow Samurai-58ba', pending: false, failed: true, empty: true,
    }));
    expect(html).toContain('Strategy search is unavailable');
    expect(html).not.toContain('No strategies found');
  });
});
