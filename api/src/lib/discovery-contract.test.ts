import { describe, expect, test } from 'bun:test';
import { buildDiscoveryResponse, rankDiscoveryCandidates, validateDiscoveryPublication,
  validateNormalizedDiscoveryPublication, normalizedResultSetHash } from './discovery-contract';

const policy = { version: 'account-fit-profitability/v1', validation_status: 'validated', validation_report_hash: 'b'.repeat(64), thresholds: { min_recent_trades: 10, max_source_age_days: 7, max_failure_probability: 0.5, max_drawdown: 1000, min_blocks: 1 } };

const candidate = (id: string, strength: number | null, pass: number | null, diversity_key = id) => ({
  candidate_id: id, diversity_key, strategy: { instrument: "NQ", session: "GLOBEX" }, product: { goal: "evaluation", product: "evaluation" },
  research: { recommendation_eligible: true, status: 'qualified', source_age_days: 1, recent: { status: 'observed_positive', strength, net_profit: strength === null ? null : strength, max_drawdown: 10, trades: 20 }, forward: { status: 'measured', total_pass_probability: 0.8, pass_probability_5_sessions: pass, failure_probability: 0.1, blocks: 1 } },
  execution: { status: 'research_only' }, economic: { status: 'unknown', costs: null },
});

describe('fee-independent discovery contract', () => {
  test('ranks deadline probability after recent strength gates and keeps execution separate', () => {
    const ranked = rankDiscoveryCandidates({ policy, items: [candidate('slow', 80, 0.9), candidate('fast', 90, 0.5)] });
    expect(ranked.map((row) => row.candidate_id)).toEqual(['slow', 'fast']);
    expect(ranked[0].reasons).toEqual(['costs_unknown_until_supplied', 'eval_pass_probability_included', 'execution_readiness_separate', 'recent_strength_included']);
  });

  test('does not pad or deduplicate the technically valid inventory', () => {
    const ranked = rankDiscoveryCandidates({ policy, items: [candidate('a', 10, 0.5, 'orb:NQ'), candidate('b', 9, 0.9, 'orb:NQ')] });
    expect(ranked).toHaveLength(2);
  });

  test('pinned publication gives stable pagination and keeps missing costs unknown', () => {
    const publication = { publication_id: 'pub-1', as_of: '2026-09-15T00:00:00Z', source: { snapshot_id: 's', snapshot_hash: 'x', revision: 'r' }, policy, items: [candidate('a', 1, 0.1)] };
    const first = buildDiscoveryResponse(publication, 'pub-1', 1, 0);
    const second = buildDiscoveryResponse(publication, 'pub-1', 1, 0);
    expect(first.pagination.result_set_hash).toBe(second.pagination.result_set_hash);
    expect(first.items[0].economic).toEqual({ status: 'unknown', costs: null });
    expect(first.policy.validation_status).toBe('validated');
  });

  test('unvalidated policy does not veto an account objective recommendation', () => {
    const ranked = rankDiscoveryCandidates({ policy: { ...policy, validation_status: 'requires_historical_validation' }, items: [candidate('a', 5, 0.9)] });
    expect(ranked[0].recommendation_eligible).toBe(true);
  });

  test('uses the publisher-declared account objective without substituting another estimand', () => {
    const declared = candidate('declared', 5, null);
    (declared as any).objective = { name: 'eval_pass_probability', value: 0.62 };
    declared.research.forward = { status: 'unavailable', total_pass_probability: 0.99 };
    const ranked = rankDiscoveryCandidates({ policy, items: [declared] });
    expect(ranked[0].objective).toMatchObject({ name: 'eval_pass_probability', value: 0.62, positive: true });
  });

  test('prefers the documented five-session eval probability fallback', () => {
    const row = candidate('eval', 5, 0.62);
    (row.research.forward as any).pass_probability = 0.91;
    expect(rankDiscoveryCandidates({ policy, items: [row] })[0].objective)
      .toMatchObject({ name: 'eval_pass_probability', value: 0.62 });
  });
});

test('normalized publications require complete winner and product accounting', () => {
  const publication = {
    contract_version: 'discovery-evidence/v2',
    publication_id: '11111111-1111-4111-8111-111111111111',
    as_of: '2026-09-16T20:00:00Z',
    source: { snapshot_id: 'market-data-generation:g', snapshot_hash: 'a'.repeat(64), revision: 'r' },
    policy: { ...policy, objective: 'eval_pass_probability', validation_status: 'not_required' },
    population: { candidate_count: 9, winner_inventory_count: 2,
      published_winner_count: 1, winner_excluded_count: 1, accounted_winner_count: 2,
      scenario_excluded_count: 0, product_catalog_count: 9, product_candidate_counts: { apex: 9 },
      failed_count: 0, unprocessed_count: 0 },
    storage: { kind: 'normalized_rows/v1', manifest_hash: 'b'.repeat(64) },
  };
  expect(validateNormalizedDiscoveryPublication(publication, publication.publication_id)).toBeNull();
  expect(validateNormalizedDiscoveryPublication({ ...publication,
    population: { ...publication.population, failed_count: 1 } }, publication.publication_id))
    .toBe('population_reconciliation_failed');
  expect(validateNormalizedDiscoveryPublication({ ...publication,
    population: { ...publication.population, scenario_excluded_count: 1 } }, publication.publication_id))
    .toBe('population_reconciliation_failed');
});

test('normalized validation rejects malformed identity and product counts', () => {
  const valid = {
    contract_version: 'discovery-evidence/v2', publication_id: 'pub', as_of: '2026-09-16T20:00:00Z',
    source: { snapshot_id: 'snapshot', snapshot_hash: 'a'.repeat(64), revision: 'r' },
    policy: { version: 'account-fit-profitability/v1', objective: 'eval_pass_probability', validation_status: 'not_required', thresholds: {} },
    population: { candidate_count: 1, winner_inventory_count: 1, published_winner_count: 1,
      winner_excluded_count: 0, accounted_winner_count: 1, scenario_excluded_count: 0,
      product_catalog_count: 1, product_candidate_counts: { apex: 1 }, failed_count: 0, unprocessed_count: 0 },
    storage: { kind: 'normalized_rows/v1', manifest_hash: 'b'.repeat(64) },
  };
  expect(validateNormalizedDiscoveryPublication({ ...valid, as_of: 1 } as never, 'pub')).toBe('incomplete_source_identity');
  expect(validateNormalizedDiscoveryPublication({ ...valid, population: { ...valid.population, product_candidate_counts: { apex: 2 } } }, 'pub')).toBe('product_candidate_counts_invalid');
});

test('normalized result hashes include selector identity', () => {
  const all = normalizedResultSetHash('pub', 'a'.repeat(64), { firm: null });
  const apex = normalizedResultSetHash('pub', 'a'.repeat(64), { firm: 'apex' });
  expect(all).not.toBe(apex);
  expect(all).toMatch(/^sha256:[a-f0-9]{64}$/);
});


test('rejects numeric strings and missing filter identity', () => {
  const p = { contract_version: 'discovery-evidence/v1', publication_id: 'pub', as_of: '2026-09-15T00:00:00Z', source: { snapshot_id: 's', snapshot_hash: 'a'.repeat(64), revision: 'r' }, policy: { ...policy, thresholds: { ...policy.thresholds, min_recent_trades: '10' } }, population: { candidate_count: 1 }, items: [candidate('a', 80, 0.8)] };
  expect(validateDiscoveryPublication(p, 'pub')).toBeNull();
  const valid = { ...p, policy };
  const noStrategy = { ...valid, items: [{ ...valid.items[0], strategy: undefined }] };
  expect(validateDiscoveryPublication(noStrategy, 'pub')).toBe('strategy_identity_missing');
});

test('research results remain bounded and pageable without recommendations', () => {
  const p = { policy: { ...policy, validation_status: 'requires_historical_validation' }, items: [candidate('a', 80, 0.8), candidate('b', 70, 0.7)] };
  const first = buildDiscoveryResponse(p, 'pub', 1, 0);
  const second = buildDiscoveryResponse(p, 'pub', 1, 1);
  expect(first.items.map(x => x.candidate_id)).toEqual(['a']);
  expect(second.items.map(x => x.candidate_id)).toEqual(['b']);
  expect(first.research_only).toEqual([]);
  expect(first.research_pagination.total).toBe(0);
});


test('rejects invalid source hashes and unreconciled publication populations', () => {
  const p = { contract_version: 'discovery-evidence/v1', publication_id: 'pub', as_of: '2026-09-15T00:00:00Z', source: { snapshot_id: 's', snapshot_hash: 'bad', revision: 'r' }, policy, population: { candidate_count: 1 }, items: [candidate('a', 80, 0.8)] };
  expect(validateDiscoveryPublication(p, 'pub')).toBe('incomplete_source_identity');
  expect(validateDiscoveryPublication({ ...p, source: { ...p.source, snapshot_hash: 'a'.repeat(64) }, population: { candidate_count: 2 } }, 'pub')).toBe('population_count_mismatch');
});

  test('rejects a publication that mixes incomparable eval and PA objectives', () => {
  const evalRow = candidate('eval', 80, 0.8);
  const paRow: any = candidate('pa', 80, null);
  paRow.product = { goal: 'pa', product: 'performance-account' };
  paRow.economic = { net_received_cash: 500 };
  const publication = { contract_version: 'discovery-evidence/v1', publication_id: 'pub', as_of: '2026-09-15T00:00:00Z', source: { snapshot_id: 's', snapshot_hash: 'a'.repeat(64), revision: 'r' }, policy, population: { candidate_count: 2 }, items: [evalRow, paRow] };
  expect(validateDiscoveryPublication(publication, 'pub')).toBe('mixed_objective_population');
  });

  test('rejects non-Apex rows that bypass the multi-firm population contract', () => {
    const row = candidate('goat-row', 80, 0.8);
    row.product = { ...row.product, firm: 'goat' };
    const p = { contract_version: 'discovery-evidence/v1', publication_id: 'pub', as_of: '2026-09-15T00:00:00Z', source: { snapshot_id: 's', snapshot_hash: 'a'.repeat(64), revision: 'r' }, policy, population: { candidate_count: 1 }, items: [row] };
    expect(validateDiscoveryPublication(p, 'pub')).toBe('multi_firm_population_reconciliation_missing');
  });

test('rejects candidates whose lifecycle objective cannot be identified', () => {
  const row: any = candidate('unknown', 80, 0.8);
  row.product = {};
  const publication = { contract_version: 'discovery-evidence/v1', publication_id: 'pub', as_of: '2026-09-15T00:00:00Z', source: { snapshot_id: 's', snapshot_hash: 'a'.repeat(64), revision: 'r' }, policy, population: { candidate_count: 1 }, items: [row] };
  expect(validateDiscoveryPublication(publication, 'pub')).toBe('objective_identity_missing');
});


test('offers deterministic diverse reliability and lower-drawdown alternatives', () => {
  const fast = candidate('fast', 80, 0.9);
  const reliability = candidate('reliable', 60, 0.6);
  const risk = candidate('risk', 30, 0.4);
  const other = candidate('other', 70, 0.8);
  Object.assign(reliability.research.forward, { total_pass_probability: 0.99 });
  Object.assign(fast.research.forward, { total_pass_probability: 0.91 });
  risk.research.recent.max_drawdown = 2;
  const ranked = rankDiscoveryCandidates({ policy: { ...policy, shortlist_style: 'speed_with_tradeoff_alternatives' }, items: [other, risk, fast, reliability] });
  expect(ranked.map(row => row.candidate_id)).toEqual(['fast', 'other', 'reliable', 'risk']);
});

test('high cash and execution proof cannot rescue recent losses or stale positive evidence', () => {
  const losing = candidate('losing', 0, 0.9);
  losing.research.recent.net_profit = -1272.881;
  losing.research.recent.max_drawdown = 2141.2437;
  losing.research.recent.trades = 19;
  losing.research.recent.status = 'observed_nonpositive';
  losing.execution.status = 'ready';
  Object.assign(losing.economic, { net_cash_mean: 1541.684211 });
  const stale = candidate('stale', 99, 0.99);
  stale.research.source_age_days = 30;
  const thin = candidate('thin', 90, 0.95);
  thin.research.recent.trades = 2;
  const positive = candidate('positive', 50, 0.5);
  expect(rankDiscoveryCandidates({ policy, items: [losing, stale, thin, positive] }).map(row => row.candidate_id)).toEqual(['stale', 'thin', 'losing', 'positive']);
});

test('rejects inconsistent exclusion accounting and fractional sample counts', () => {
  const p = { contract_version: 'discovery-evidence/v1', publication_id: 'pub', as_of: '2026-09-15T00:00:00Z', source: { snapshot_id: 's', snapshot_hash: 'a'.repeat(64), revision: 'r' }, policy, population: { candidate_count: 1, inventory_count: 2, excluded_count: 1, exclusions: [] }, items: [candidate('a', 80, 0.8)] };
  expect(validateDiscoveryPublication(p, 'pub')).toBe('population_reconciliation_failed');
  p.population.exclusions.push({ reason: 'unavailable' } as never);
  expect(validateDiscoveryPublication(p, 'pub')).toBeNull();
  p.items[0].research.forward.blocks = 1.5;
  expect(validateDiscoveryPublication(p, 'pub')).toBe('invalid_sample_count');
});

test('zero observed total passes cannot receive an evaluation endorsement', () => {
  const noPass = candidate('no-pass', 90, 0);
  noPass.research.forward.total_pass_probability = 0;
  expect(rankDiscoveryCandidates({ policy, items: [noPass] })[0].recommendation_eligible).toBe(false);
});


test('validated policies require a report hash at both validation and ranking boundaries', () => {
  const publication = { contract_version: 'discovery-evidence/v1', publication_id: 'pub', as_of: '2026-09-15T00:00:00Z', source: { snapshot_id: 's', snapshot_hash: 'a'.repeat(64), revision: 'r' }, policy, population: { candidate_count: 1 }, items: [candidate('a', 80, 0.8)] };
  for (const validation_report_hash of [undefined, null, '', 'not-a-hash', 'b'.repeat(63), 42]) {
    const invalid = { ...publication, policy: { ...policy, validation_report_hash } };
    expect(validateDiscoveryPublication(invalid, 'pub')).toBeNull();
    expect(rankDiscoveryCandidates(invalid)).toHaveLength(1);
  }
  expect(validateDiscoveryPublication(publication, 'pub')).toBeNull();
  expect(rankDiscoveryCandidates(publication)).toHaveLength(1);
  const researchOnly = { ...publication, policy: { ...policy, validation_status: 'requires_historical_validation', validation_report_hash: null } };
  expect(validateDiscoveryPublication(researchOnly, 'pub')).toBeNull();
  expect(rankDiscoveryCandidates(researchOnly)).toHaveLength(1);
});
