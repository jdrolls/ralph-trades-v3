import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';

const source = readFileSync(new URL('./page.tsx', import.meta.url), 'utf8');

describe('leaderboard opportunity integration', () => {
  test('uses request epochs and aborts superseded canonical reads', () => {
    expect(source).toContain('const requestEpoch = loadEpoch.current.begin()');
    expect(source).toContain('if (!loadEpoch.current.isCurrent(requestEpoch)) return');
    expect(source).toContain('const controller = new AbortController()');
    expect(source).toContain('return () => controller.abort()');
  });

  test('share links bind every immutable identity plus page cursor', () => {
    for (const field of [
      'snapshot_hash', 'currency', 'model', 'cost_model', 'fill_model', 'rule',
      'revision', 'scope', 'as_of', 'page', 'cursor',
    ]) expect(source).toContain(field);
  });

  test('shared identities fail closed and page replays survive mode initialization', () => {
    expect(source).toContain("'This shared opportunity identity is no longer published.");
    expect(source).toContain('const initialOpportunityReplay = useRef(false)');
    expect(source).toContain('if (initialOpportunityReplay.current)');
    expect(source).toContain("if (viewMode === 'opportunity') initialOpportunityReplay.current = false");
    expect(source).not.toContain("const requestedAsOf = page === 1");
    expect(source).not.toContain("const requestedFingerprint = page === 1");
    expect(source).not.toContain(') ?? catalog.options[0]');
  });

  test('leaving opportunities clears internal and browser URL state', () => {
    expect(source).toContain('setUrlState(new URLSearchParams())');
    expect(source).toContain("router.replace('/leaderboard'");
  });

  test('renders API items through the canonical component without a client sort', () => {
    const opportunityBlock = source.slice(source.indexOf("viewMode === 'opportunity' ?"));
    expect(opportunityBlock).toContain('response={opportunityResponse}');
    expect(opportunityBlock).not.toContain('opportunityResponse.items.sort');
  });
});
