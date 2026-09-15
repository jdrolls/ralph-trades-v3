import { createHash } from 'node:crypto';

export const DISCOVERY_CONTRACT_VERSION = 'discovery-evidence/v1' as const;
export const DISCOVERY_POLICY_VERSION = 'fast-pass-recent-strength-risk/v1' as const;

export type DiscoveryCandidate = Record<string, unknown> & {
  candidate_id?: string | null;
  winner_id?: string | null;
  winner_name?: string | null;
  diversity_key?: string | null;
  research?: Record<string, unknown>;
  product?: Record<string, unknown>;
  execution?: Record<string, unknown>;
  economic?: Record<string, unknown>;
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
  if (value === null || value === undefined || value === '') return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function hash(value: unknown): string {
  return createHash('sha256').update(JSON.stringify(value)).digest('hex');
}

function metric(candidate: DiscoveryCandidate, key: string): number | null {
  const research = candidate.research ?? {};
  const recent = (research.recent ?? {}) as Record<string, unknown>;
  const forward = (research.forward ?? {}) as Record<string, unknown>;
  return numberOrNull(research[key] ?? recent[key] ?? forward[key]);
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
    const status = String(candidate.research?.status ?? 'available');
    return !['ineligible', 'rejected', 'invalid'].includes(status);
  });
  const ordered = [...eligible].sort((a, b) => {
    const strength = (metric(b, 'strength') ?? -Infinity) - (metric(a, 'strength') ?? -Infinity);
    if (strength) return strength;
    const pass = (metric(b, 'pass_probability_5_sessions') ?? -Infinity) - (metric(a, 'pass_probability_5_sessions') ?? -Infinity);
    if (pass) return pass;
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
  return selected.map((candidate, index) => ({ ...candidate, rank: index + 1 }));
}

export function buildDiscoveryResponse(
  publication: DiscoveryPublication,
  publicationId: string,
  limit: number,
  offset: number,
) {
  const ranked = rankDiscoveryCandidates(publication);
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
    pagination: { limit, offset, total: ranked.length, result_set_hash: resultSetHash, order: 'recent_strength,eval_pass_probability_5_sessions,total_pass_probability,candidate_id' },
  };
}
