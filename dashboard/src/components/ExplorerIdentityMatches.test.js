import React from 'react';
import { describe, expect, test } from 'bun:test';
import { renderToStaticMarkup } from 'react-dom/server';
import ExplorerIdentityMatches, { resolveExternalIdentityMatches } from './ExplorerIdentityMatches';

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

  test('explains an eligible exact match omitted by the 100-card population', () => {
    const [match] = resolveExternalIdentityMatches([], [{
      id: 'fcf35a41-15f4-44b5-8d55-abd76bdd48f9',
      name: 'Prime Dragon-67ca',
      strategy_type_id: 'mr',
      instrument_id: 'NG.v.0',
      status: 'discovered',
      sl_floor_status: 'pass',
      edge_status: 'edge_validated',
      created_at: '2026-08-13T13:48:31Z',
      exclusion_reasons: [],
    }]);

    expect(match.exclusion_reasons).toEqual(['Outside the 100 strategies currently loaded by Explorer']);
  });
});
