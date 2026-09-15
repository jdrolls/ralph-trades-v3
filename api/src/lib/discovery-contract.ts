import { createHash } from 'node:crypto';

export const DISCOVERY_CONTRACT_VERSION = 'discovery-evidence/v1' as const;
export const DISCOVERY_POLICY_VERSION = 'fast-pass-recent-strength-risk/v1' as const;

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

function metric(candidate: DiscoveryCandidate, key: string): number | null {
  const research = candidate.research;
  const recent = (research.recent ?? {}) as Record<string, unknown>;
  const forward = (research.forward ?? {}) as Record<string, unknown>;
  return numberOrNull(research[key] ?? recent[key] ?? forward[key]);
}

function policyNumber(publication: DiscoveryPublication, key: string): number | null {
  return numberOrNull((publication.policy?.thresholds as Record<string, unknown> | undefined)?.[key]);
}

function recommendationEligible(publication: DiscoveryPublication, candidate: DiscoveryCandidate): boolean {
  if (publication.policy?.validation_status !== 'validated'
    || typeof publication.policy.validation_report_hash !== 'string'
    || !/^[a-f0-9]{64}$/.test(publication.policy.validation_report_hash)) return false;
  const research = candidate.research;
  const recent = (research.recent ?? {}) as Record<string, unknown>;
  const forward = (research.forward ?? {}) as Record<string, unknown>;
  const minTrades = policyNumber(publication, 'min_recent_trades');
  const maxAge = policyNumber(publication, 'max_source_age_days');
  const maxFailure = policyNumber(publication, 'max_failure_probability');
  const maxDrawdown = policyNumber(publication, 'max_drawdown');
  const minBlocks = policyNumber(publication, 'min_blocks');
  return research.recommendation_eligible === true
    && research.status === 'qualified'
    && recent.status === 'observed_positive'
    && forward.status === 'measured'
    && (numberOrNull(forward.total_pass_probability) ?? 0) > 0
    && (numberOrNull(recent.net_profit) ?? -Infinity) > 0
    && (minTrades === null || (numberOrNull(recent.trades) ?? -1) >= minTrades)
    && (maxAge === null || (numberOrNull(research.source_age_days) ?? Infinity) <= maxAge)
    && (maxFailure === null || (numberOrNull(forward.failure_probability) ?? Infinity) <= maxFailure)
    && (maxDrawdown === null || (numberOrNull(recent.max_drawdown) ?? Infinity) <= maxDrawdown)
    && (minBlocks === null || (numberOrNull(forward.blocks) ?? -1) >= minBlocks)
    && numberOrNull(recent.max_drawdown) !== null
    && numberOrNull(recent.trades) !== null
    && numberOrNull(forward.pass_probability_5_sessions) !== null;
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
  const eligible = source.filter((candidate) => {
    return recommendationEligible(publication, candidate);
  });
  const ordered = [...eligible].sort((a, b) => {
    const pass = (metric(b, 'pass_probability_5_sessions') ?? -Infinity) - (metric(a, 'pass_probability_5_sessions') ?? -Infinity);
    if (pass) return pass;
    const strength = (metric(b, 'strength') ?? -Infinity) - (metric(a, 'strength') ?? -Infinity);
    if (strength) return strength;
    const drawdown = (metric(a, 'max_drawdown') ?? Infinity) - (metric(b, 'max_drawdown') ?? Infinity);
    if (drawdown) return drawdown;
    const total = (metric(b, 'total_pass_probability') ?? -Infinity) - (metric(a, 'total_pass_probability') ?? -Infinity);
    if (total) return total;
    return id(a).localeCompare(id(b));
  });
  const selected: DiscoveryCandidate[] = [];
  const seen = new Set<string>();
  for (const candidate of ordered) {
    const key = String(candidate.diversity_key ?? id(candidate));
    if (seen.has(key)) continue;
    seen.add(key);
    selected.push({ ...candidate, reasons: reasonList(candidate) });
  }
  if (publication.policy?.shortlist_style === 'speed_with_tradeoff_alternatives' && selected.length) {
    const alternatives: DiscoveryCandidate[] = [{ ...selected[0], perspective: 'fast_pass', selection_reason: 'Highest five-session pass estimate among candidates meeting the recent-strength and risk gates.' }];
    const add = (key: string, ascending: boolean, perspective: string, reason: string) => {
      const remaining = selected.filter(candidate => !alternatives.some(chosen => id(chosen) === id(candidate)) && metric(candidate, key) !== null);
      remaining.sort((a, b) => (ascending ? 1 : -1) * (metric(a, key)! - metric(b, key)!) || id(a).localeCompare(id(b)));
      if (remaining.length) alternatives.push({ ...remaining[0], perspective, selection_reason: reason });
    };
    add('total_pass_probability', false, 'reliability', 'Highest total-pass estimate among the remaining diverse qualified candidates; compare its slower short-deadline performance.');
    add('max_drawdown', true, 'lower_drawdown', 'Lowest recent drawdown among the remaining diverse qualified candidates; compare its pass speed and sample limitations.');
    for (const candidate of selected) if (!alternatives.some(chosen => id(chosen) === id(candidate))) alternatives.push({ ...candidate, perspective: 'additional_fast_pass' });
    return alternatives.map((candidate, index) => ({ ...candidate, rank: index + 1 }));
  }
  return selected.map((candidate, index) => ({ ...candidate, rank: index + 1 }));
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
  if (!['validated', 'requires_historical_validation'].includes(String(publication.policy?.validation_status))) return 'invalid_policy_validation_status';
  if (publication.policy?.version !== DISCOVERY_POLICY_VERSION) return 'policy_version_mismatch';
  if (publication.policy.validation_status === 'validated'
    && (typeof publication.policy.validation_report_hash !== 'string'
      || !/^[a-f0-9]{64}$/.test(publication.policy.validation_report_hash))) return 'validation_report_hash_missing_or_invalid';
  const thresholds = publication.policy.thresholds;
  if (!thresholds || typeof thresholds !== 'object' || Array.isArray(thresholds)) return 'policy_thresholds_missing';
  for (const key of ['min_recent_trades', 'max_source_age_days', 'max_failure_probability', 'max_drawdown', 'min_blocks']) {
    const value = numberOrNull((thresholds as Record<string, unknown>)[key]);
    if (value === null || value < 0 || !Number.isInteger(value) && ['min_recent_trades', 'min_blocks'].includes(key)) return `invalid_threshold_${key}`;
    if (['max_failure_probability'].includes(key) && value > 1) return `invalid_threshold_${key}`;
  }
  const candidates = publication.items ?? publication.candidates;
  if (!Array.isArray(candidates)) return 'missing_candidates';
  if (publication.population?.candidate_count !== candidates.length) return 'population_count_mismatch';
  const population = publication.population;
  if (population?.inventory_count !== undefined || population?.excluded_count !== undefined) {
    const inventory = numberOrNull(population.inventory_count);
    const excluded = numberOrNull(population.excluded_count);
    if (inventory === null || excluded === null || !Number.isInteger(inventory) || !Number.isInteger(excluded)
      || excluded < 0 || inventory !== candidates.length + excluded
      || !Array.isArray(population.exclusions) || population.exclusions.length !== excluded) return 'population_reconciliation_failed';
  }
  const ids = new Set<string>();
  for (const candidate of candidates) {
    if (!id(candidate) || ids.has(id(candidate)) || !candidate.research || !candidate.product || !candidate.execution || !candidate.economic) return 'candidate_axes_missing_or_duplicate';
    ids.add(id(candidate));
    if (candidate.diversity_key !== undefined && (typeof candidate.diversity_key !== 'string' || !candidate.diversity_key.trim())) return 'invalid_diversity_key';
    const strategy = candidate.strategy as Record<string, unknown> | undefined;
    if (!strategy || typeof strategy.instrument !== 'string' || !strategy.instrument
      || typeof strategy.session !== 'string' || !strategy.session) return 'strategy_identity_missing';
    const recent = candidate.research.recent as Record<string, unknown> | undefined;
    const forward = candidate.research.forward as Record<string, unknown> | undefined;
    if (!recent || typeof recent !== 'object' || Array.isArray(recent) || !forward || typeof forward !== 'object' || Array.isArray(forward)) return 'research_evidence_missing';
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
      objective: 'fast_passing_subject_to_recent_strength_and_acceptable_risk',
      validation_status: 'requires_historical_validation',
      alternative_objectives: ['pass_reliability_first'],
    },
    population: publication.population ?? { candidate_count: (publication.items ?? publication.candidates ?? []).length },
    items: ranked.slice(offset, offset + limit),
    research_only: researchOnly.slice(offset, offset + limit),
    research_pagination: { limit, offset, total: researchOnly.length },
    pagination: { limit, offset, total: ranked.length, result_set_hash: resultSetHash, order: publication.policy?.shortlist_style === 'speed_with_tradeoff_alternatives' ? 'fast_pass,reliability_alternative,lower_drawdown_alternative,remaining_fast_pass' : 'eval_pass_probability_5_sessions,recent_strength,max_drawdown,total_pass_probability,candidate_id' },
  };
}
