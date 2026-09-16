import { createHash } from 'node:crypto';

export const DISCOVERY_CONTRACT_VERSION = 'discovery-evidence/v1' as const;
export const DISCOVERY_POLICY_VERSION = 'account-fit-profitability/v1' as const;

export type DiscoveryCandidate = Record<string, unknown> & {
  candidate_id?: string | null;
  winner_id?: string | null;
  winner_name?: string | null;
  diversity_key?: string | null;
  research: Record<string, unknown> & { recommendation_eligible?: boolean };
  product: Record<string, unknown>;
  execution: Record<string, unknown>;
  economic: Record<string, unknown>;
  reasons?: string[];
};

export type DiscoveryPublication = {
  contract_version?: string;
  publication_id?: string;
  as_of?: string;
  source?: Record<string, unknown>;
  policy?: Record<string, unknown>;
  population?: Record<string, unknown>;
  items?: DiscoveryCandidate[];
  candidates?: DiscoveryCandidate[];
};

function numberOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function hash(value: unknown): string {
  return createHash('sha256').update(JSON.stringify(value)).digest('hex');
}

type DiscoveryObjective = 'eval_pass_probability' | 'pa_net_received_cash';

function objectiveFor(candidate: DiscoveryCandidate): DiscoveryObjective | null {
  const product = candidate.product ?? {};
  const mode = String(product.account_type ?? product.goal ?? candidate.winner_mode ?? '').toLowerCase();
  if (['eval', 'evaluation', 'new_eval_attempt'].includes(mode)) return 'eval_pass_probability';
  if (['pa', 'funded', 'fresh_pa_conditional', 'performance-account', 'performance_account'].includes(mode)) return 'pa_net_received_cash';
  return null;
}

function objectiveValue(candidate: DiscoveryCandidate, objective: DiscoveryObjective): number | null {
  const research = candidate.research ?? {};
  const forward = (research.forward ?? {}) as Record<string, unknown>;
  const economic = candidate.economic ?? {};
  const declared = candidate.objective as Record<string, unknown> | undefined;
  if (declared?.name === objective) return numberOrNull(declared.value);
  if (objective === 'eval_pass_probability') {
    return numberOrNull(forward.pass_probability_5_sessions)
      ?? numberOrNull(forward.pass_probability)
      ?? numberOrNull(research.pass_probability);
  }
  return numberOrNull(economic.net_received_cash)
    ?? numberOrNull(economic.net_cash_mean)
    ?? numberOrNull(research.net_received_cash);
}

function drawdown(candidate: DiscoveryCandidate): number | null {
  const research = candidate.research ?? {};
  const recent = (research.recent ?? {}) as Record<string, unknown>;
  return numberOrNull(candidate.max_drawdown)
    ?? numberOrNull(recent.max_drawdown)
    ?? numberOrNull(research.max_drawdown);
}

function netResult(candidate: DiscoveryCandidate): number | null {
  const research = candidate.research ?? {};
  const recent = (research.recent ?? {}) as Record<string, unknown>;
  const economic = candidate.economic ?? {};
  return numberOrNull(economic.net_received_cash)
    ?? numberOrNull(economic.net_cash_mean)
    ?? numberOrNull(recent.net_profit)
    ?? numberOrNull(research.net_received_cash);
}

function survival(candidate: DiscoveryCandidate): number | null {
  const research = candidate.research ?? {};
  const forward = (research.forward ?? {}) as Record<string, unknown>;
  return numberOrNull(candidate.survival_probability)
    ?? numberOrNull(forward.survival_probability)
    ?? numberOrNull(forward.survival_rate);
}

function failure(candidate: DiscoveryCandidate): number | null {
  const research = candidate.research ?? {};
  const forward = (research.forward ?? {}) as Record<string, unknown>;
  return numberOrNull(candidate.failure_probability)
    ?? numberOrNull(forward.failure_probability);
}

function id(candidate: DiscoveryCandidate): string {
  return String(candidate.candidate_id ?? candidate.winner_id ?? '');
}

function reasonList(candidate: DiscoveryCandidate): string[] {
  const research = candidate.research ?? {};
  const recent = (research.recent ?? {}) as Record<string, unknown>;
  const forward = (research.forward ?? {}) as Record<string, unknown>;
  const reasons = Array.isArray(candidate.reasons)
    ? candidate.reasons.filter((v): v is string => typeof v === 'string')
    : [];
  if (numberOrNull(recent.strength) !== null) reasons.push('recent_strength_included');
  if (numberOrNull(forward.pass_probability_5_sessions) !== null) reasons.push('eval_pass_probability_included');
  if (candidate.execution?.status && candidate.execution.status !== 'ready') reasons.push('execution_readiness_separate');
  if (candidate.economic?.status === 'unknown' || candidate.economic?.costs == null) reasons.push('costs_unknown_until_supplied');
  return [...new Set(reasons)].sort();
}

/** Rank a pinned publication. All tie breakers are explicit so page boundaries never drift. */
export function rankDiscoveryCandidates(publication: DiscoveryPublication): DiscoveryCandidate[] {
  const source = publication.items ?? publication.candidates ?? [];
  const objectives = new Set(source.map(objectiveFor).filter((value): value is DiscoveryObjective => value !== null));
  if (objectives.size > 1) throw new Error('mixed_objective_population');
  const ordered = [...source].filter((candidate) => {
    const objective = objectiveFor(candidate);
    return objective !== null && objectiveValue(candidate, objective) !== null;
  }).sort((a, b) => {
    const objective = objectiveFor(a)!;
    const bObjective = objectiveFor(b)!;
    const value = (objectiveValue(b, bObjective) ?? -Infinity) - (objectiveValue(a, objective) ?? -Infinity);
    if (value) return value;
    if (objective === 'pa_net_received_cash') {
      const survivalDelta = (survival(b) ?? -Infinity) - (survival(a) ?? -Infinity);
      if (survivalDelta) return survivalDelta;
      const failureDelta = (failure(a) ?? Infinity) - (failure(b) ?? Infinity);
      if (failureDelta) return failureDelta;
    } else {
      const netDelta = (netResult(b) ?? -Infinity) - (netResult(a) ?? -Infinity);
      if (netDelta) return netDelta;
    }
    const dd = (drawdown(a) ?? Infinity) - (drawdown(b) ?? Infinity);
    return dd || id(a).localeCompare(id(b));
  });
  return ordered.map((candidate, index) => {
    const objective = objectiveFor(candidate)!;
    const value = objectiveValue(candidate, objective);
    return {
      ...candidate,
      objective: { name: objective, value, positive: value !== null && value > 0 },
      recommendation_eligible: value !== null && value > 0,
      reasons: reasonList(candidate),
      rank: index + 1,
    };
  });
}

export function researchOnlyCandidates(publication: DiscoveryPublication): DiscoveryCandidate[] {
  const rankedIds = new Set(rankDiscoveryCandidates(publication).map(id));
  return (publication.items ?? publication.candidates ?? [])
    .filter((candidate) => !rankedIds.has(id(candidate)))
    .map((candidate) => ({ ...candidate, research_only: true, reasons: reasonList(candidate) }));
}

export function validateDiscoveryPublication(publication: DiscoveryPublication, publicationId: string): string | null {
  if (publication.contract_version !== DISCOVERY_CONTRACT_VERSION) return 'contract_version_mismatch';
  if (publication.publication_id !== publicationId) return 'publication_id_mismatch';
  if (!publication.as_of || Number.isNaN(Date.parse(publication.as_of)) || !publication.source?.snapshot_id || typeof publication.source?.snapshot_hash !== 'string' || !/^[a-f0-9]{64}$/.test(publication.source.snapshot_hash) || !publication.source?.revision) return 'incomplete_source_identity';
  if (publication.policy?.version !== DISCOVERY_POLICY_VERSION) return 'policy_version_mismatch';
  // Historical validation state, report hashes, and threshold values are
  // retained as provenance. They describe research quality and must not veto
  // account objective ranking.
  const candidates = publication.items ?? publication.candidates;
  if (!Array.isArray(candidates)) return 'missing_candidates';
  const objectives = candidates.map(objectiveFor);
  if (objectives.some((objective) => objective === null)) return 'objective_identity_missing';
  if (new Set(objectives).size > 1) return 'mixed_objective_population';
  if (publication.population?.candidate_count !== candidates.length) return 'population_count_mismatch';
  const population = publication.population;
  if (population?.inventory_count !== undefined || population?.excluded_count !== undefined) {
    const inventory = numberOrNull(population.inventory_count);
    const excluded = numberOrNull(population.excluded_count);
    if (inventory === null || excluded === null || !Number.isInteger(inventory) || !Number.isInteger(excluded)
      || excluded < 0 || inventory !== candidates.length + excluded
      || !Array.isArray(population.exclusions) || population.exclusions.length !== excluded) return 'population_reconciliation_failed';
  }
  // Legacy v1 publications were Apex-only. Any multi-firm payload must carry
  // the winner×product reconciliation below; otherwise malformed product rows
  // could bypass catalog identity validation while claiming the same contract.
  if (population?.winner_inventory_count === undefined
    && candidates.some((candidate) => {
      const firm = (candidate.product as Record<string, unknown> | undefined)?.firm;
      return firm !== undefined && firm !== 'apex';
    })) {
    return 'multi_firm_population_reconciliation_missing';
  }
  if (population?.winner_inventory_count !== undefined) {
    const inventory = numberOrNull(population.winner_inventory_count);
    const published = numberOrNull(population.published_winner_count);
    const winnerExcluded = numberOrNull(population.winner_excluded_count);
    const scenarioExcluded = numberOrNull(population.scenario_excluded_count);
    const productAvailability = population.product_availability;
    if ([inventory, published, winnerExcluded, scenarioExcluded].some((value) => value === null || !Number.isInteger(value) || Number(value) < 0)
      || Number(published) + Number(winnerExcluded) !== Number(inventory)
      || !Array.isArray(population.winner_exclusions) || population.winner_exclusions.length !== winnerExcluded
      || !Array.isArray(population.scenario_exclusions) || population.scenario_exclusions.length !== scenarioExcluded
      || !Array.isArray(productAvailability) || productAvailability.length < 1
      || Number(published) * productAvailability.length !== candidates.length + Number(scenarioExcluded)) return 'population_reconciliation_failed';
    const productIdentity = (value: unknown): string | null => {
      if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
      const product = value as Record<string, unknown>;
      const strings = ['firm', 'product', 'plan', 'platform', 'drawdown_type', 'rule_version'] as const;
      if (strings.some((field) => typeof product[field] !== 'string' || !(product[field] as string).trim())
        || !Number.isInteger(product.account_size) || Number(product.account_size) < 1
        || product.goal !== 'evaluation' || product.account_type !== 'evaluation'
        || !['intraday', 'eod'].includes(String(product.drawdown_type))) return null;
      return JSON.stringify(strings.map((field) => product[field]).concat(String(product.account_size)));
    };
    const candidateCounts = new Map<string, number>();
    const winnerProducts = new Set<string>();
    const publishedWinnerIds = new Set<string>();
    for (const candidate of candidates) {
      const key = productIdentity(candidate.product);
      const winnerId = typeof candidate.winner_id === 'string' && candidate.winner_id ? candidate.winner_id : null;
      if (key === null || winnerId === null || winnerProducts.has(`${winnerId}\u0000${key}`)) return 'product_identity_invalid';
      winnerProducts.add(`${winnerId}\u0000${key}`);
      publishedWinnerIds.add(winnerId);
      candidateCounts.set(key, (candidateCounts.get(key) ?? 0) + 1);
    }
    let productCandidateCount = 0;
    const catalogKeys = new Set<string>();
    for (const entry of productAvailability) {
      if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return 'population_reconciliation_failed';
      const availability = entry as Record<string, unknown>;
      const count = numberOrNull(availability.candidate_count);
      const key = productIdentity(availability.product);
      if (count === null || !Number.isInteger(count) || count < 0
        || !['available', 'unavailable'].includes(String(availability.status))
        || key === null || catalogKeys.has(key)
        || (count > 0) !== (availability.status === 'available')
        || (candidateCounts.get(key) ?? 0) !== count) return 'population_reconciliation_failed';
      catalogKeys.add(key);
      productCandidateCount += count;
    }
    if (productCandidateCount !== candidates.length) return 'population_reconciliation_failed';
    for (const exclusion of population.scenario_exclusions as unknown[]) {
      if (!exclusion || typeof exclusion !== 'object' || Array.isArray(exclusion)) return 'population_reconciliation_failed';
      const row = exclusion as Record<string, unknown>;
      const key = productIdentity(row.product);
      const winnerId = typeof row.winner_id === 'string' && row.winner_id ? row.winner_id : null;
      if (key === null || winnerId === null || !catalogKeys.has(key)
        || winnerProducts.has(`${winnerId}\u0000${key}`)) return 'population_reconciliation_failed';
      winnerProducts.add(`${winnerId}\u0000${key}`);
      publishedWinnerIds.add(winnerId);
    }
    if (publishedWinnerIds.size !== Number(published)
      || winnerProducts.size !== Number(published) * catalogKeys.size) return 'population_reconciliation_failed';
  }
  const ids = new Set<string>();
  for (const candidate of candidates) {
    if (!id(candidate) || ids.has(id(candidate)) || !candidate.research || !candidate.product || !candidate.execution || !candidate.economic) return 'candidate_axes_missing_or_duplicate';
    ids.add(id(candidate));
    if (candidate.diversity_key !== undefined && (typeof candidate.diversity_key !== 'string' || !candidate.diversity_key.trim())) return 'invalid_diversity_key';
    const strategy = candidate.strategy as Record<string, unknown> | undefined;
    if (!strategy || typeof strategy.instrument !== 'string' || !strategy.instrument
      || typeof strategy.session !== 'string' || !strategy.session) return 'strategy_identity_missing';
    const recent = (candidate.research.recent ?? {}) as Record<string, unknown>;
    const forward = (candidate.research.forward ?? {}) as Record<string, unknown>;
    if (typeof recent !== 'object' || Array.isArray(recent)) return 'research_evidence_invalid';
    if (typeof forward !== 'object' || Array.isArray(forward)) return 'research_evidence_invalid';
    for (const value of [recent.net_profit, recent.max_drawdown, recent.trades, forward.pass_probability_5_sessions, forward.failure_probability]) {
      if (value !== null && value !== undefined && numberOrNull(value) === null) return 'invalid_research_metric';
    }
    for (const key of ['pass_probability_5_sessions', 'failure_probability', 'total_pass_probability', 'pass_probability_5_sessions_upper', 'failure_probability_lower']) {
      const raw = (forward as Record<string, unknown>)[key];
      if (raw !== null && raw !== undefined && numberOrNull(raw) === null) return 'invalid_research_metric';
      const value = numberOrNull((forward as Record<string, unknown>)[key]);
      if (value !== null && (value < 0 || value > 1)) return 'invalid_probability';
    }
    for (const raw of [recent.trades, forward.blocks, forward.sample_count, forward.effective_sample_size, forward.total_starts, forward.censored_starts]) {
      if (raw !== null && raw !== undefined && (numberOrNull(raw) === null || !Number.isInteger(raw) || Number(raw) < 0)) return 'invalid_sample_count';
    }
    if (numberOrNull(recent.max_drawdown) !== null && Number(recent.max_drawdown) < 0) return 'invalid_drawdown';
  }
  return null;
}

export function buildDiscoveryResponse(
  publication: DiscoveryPublication,
  publicationId: string,
  limit: number,
  offset: number,
) {
  const ranked = rankDiscoveryCandidates(publication);
  const researchOnly = researchOnlyCandidates(publication);
  const resultSetHash = `sha256:${hash({ publication_id: publicationId, ids: ranked.map(id) })}`;
  return {
    contract_version: DISCOVERY_CONTRACT_VERSION,
    policy_version: DISCOVERY_POLICY_VERSION,
    publication_id: publicationId,
    as_of: publication.as_of ?? null,
    source: publication.source ?? null,
    policy: publication.policy ?? {
      version: DISCOVERY_POLICY_VERSION,
      objective: 'account_fit_profitability_with_deterministic_mode_default',
      validation_status: 'requires_historical_validation',
      alternative_objectives: ['pass_reliability_first'],
    },
    population: publication.population ?? { candidate_count: (publication.items ?? publication.candidates ?? []).length },
    items: ranked.slice(offset, offset + limit),
    research_only: researchOnly.slice(offset, offset + limit),
    research_pagination: { limit, offset, total: researchOnly.length },
    recommendation: ranked.find((candidate) => (candidate.objective as { positive?: boolean } | undefined)?.positive === true) ?? null,
    pagination: { limit, offset, total: ranked.length, result_set_hash: resultSetHash, order: 'objective_desc,survival_desc,failure_asc,drawdown_asc,candidate_id' },
  };
}
