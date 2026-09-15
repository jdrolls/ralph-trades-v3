import { Hono } from 'hono';
import { sql } from '../db';
import { requireBearerAuth } from '../middleware/auth';
import { buildDiscoveryResponse, DISCOVERY_CONTRACT_VERSION, validateDiscoveryPublication, type DiscoveryPublication } from '../lib/discovery-contract';

const router = new Hono();
router.use('/api/discovery/shortlist', requireBearerAuth);

export type DiscoveryReplayContext = { mode: 'pinned_snapshot' | 'current_discovery'; refreshed: false };

/** Latest discovery is fail-closed once the publication or any qualified row is stale. */
export function discoveryFreshnessError(
  publication: DiscoveryPublication,
  now: Date = new Date(),
  pinned = false,
): string | null {
  if (pinned) return null;
  const asOf = Date.parse(publication.as_of ?? '');
  const threshold = Number((publication.policy?.thresholds as Record<string, unknown> | undefined)?.max_source_age_days);
  if (!Number.isFinite(asOf) || !Number.isFinite(threshold) || threshold < 0) return 'invalid_freshness_contract';
  const publicationAge = (now.getTime() - asOf) / 86_400_000;
  if (publicationAge < 0 || publicationAge > threshold) return 'publication_age_exceeded';
  const candidates = publication.items ?? publication.candidates ?? [];
  const qualified = candidates.filter((candidate) => candidate.research?.recommendation_eligible === true && candidate.research?.status === 'qualified');
  // source_age_days was measured at publication time; preserve the whole pinned
  // ordering by expiring the publication at the earliest qualified candidate.
  if (qualified.some((candidate) => {
    const stored = candidate.research?.source_age_days;
    return typeof stored !== 'number' || !Number.isFinite(stored) || stored < 0 || publicationAge + stored > threshold;
  })) return 'qualified_candidate_age_exceeded';
  return null;
}

function bounded(value: string | undefined, fallback: number, max: number): number | null {
  if (value === undefined) return fallback;
  if (!/^\d+$/.test(value)) return null;
  const n = Number(value);
  return Number.isSafeInteger(n) && n >= 0 && n <= max ? n : null;
}

router.get('/api/discovery/shortlist', async (c) => {
  const allowed = new Set(['publication_id', 'limit', 'offset', 'goal', 'product', 'plan', 'account_type', 'firm', 'drawdown_type', 'platform', 'instrument', 'session', 'account_size', 'evaluation_fee', 'activation_fee']);
  const unknown = [...new URL(c.req.url).searchParams.keys()].find((key) => !allowed.has(key));
  if (unknown) return c.json({ error: 'unsupported_discovery_parameter', parameter: unknown }, 400);
  const limit = bounded(c.req.query('limit'), 5, 5);
  const offset = bounded(c.req.query('offset'), 0, 100000);
  if (limit === null || offset === null || limit < 1) return c.json({ error: 'invalid_pagination' }, 400);
  const accountSize = c.req.query('account_size');
  const evaluationFee = c.req.query('evaluation_fee');
  const activationFee = c.req.query('activation_fee');
  if (accountSize !== undefined && (!/^\d+$/.test(accountSize) || (!Number.isSafeInteger(Number(accountSize)) || Number(accountSize) < 1))) return c.json({ error: 'invalid_account_size' }, 400);
  for (const [name, value] of [['evaluation_fee', evaluationFee], ['activation_fee', activationFee]] as const) {
    if (value !== undefined && (!/^\d+(?:\.\d+)?$/.test(value) || !Number.isFinite(Number(value)))) return c.json({ error: `invalid_${name}` }, 400);
  }
  const selectors = ['goal', 'product', 'plan', 'account_type', 'firm', 'drawdown_type', 'platform', 'instrument', 'session'] as const;
  for (const selector of selectors) {
    const value = c.req.query(selector);
    if (value !== undefined && !value.trim()) return c.json({ error: `invalid_${selector}` }, 400);
  }
  const requestedId = c.req.query('publication_id')?.trim() || null;
  if (requestedId && !/^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$/.test(requestedId)) {
    return c.json({ error: 'invalid_publication_id' }, 400);
  }
  try {
    const rows = requestedId
      ? await sql`SELECT publication_id::text, payload FROM discovery_evidence_publications WHERE publication_id::text = ${requestedId} LIMIT 1`
      : await sql`SELECT publication_id::text, payload FROM discovery_evidence_publications ORDER BY published_at DESC, publication_id DESC LIMIT 1`;
    if (!rows.length) return c.json({ error: 'discovery_publication_unavailable', contract_version: DISCOVERY_CONTRACT_VERSION }, 503);
    const row = rows[0] as { publication_id: string; payload: DiscoveryPublication };
    const validationError = validateDiscoveryPublication(row.payload, row.publication_id);
    if (validationError) return c.json({ error: 'invalid_discovery_publication', reason: validationError, contract_version: DISCOVERY_CONTRACT_VERSION }, 503);
    const freshnessError = discoveryFreshnessError(row.payload, new Date(), Boolean(requestedId));
    if (freshnessError) return c.json({ error: 'discovery_publication_stale', reason: freshnessError, as_of: row.payload.as_of, contract_version: DISCOVERY_CONTRACT_VERSION }, 503);
    let publication = row.payload;
    const goal = c.req.query('goal');
    const product = c.req.query('product');
    const instrument = c.req.query('instrument');
    const session = c.req.query('session');
    const plan = c.req.query('plan');
    const accountType = c.req.query('account_type');
    const firm = c.req.query('firm');
    const drawdown = c.req.query('drawdown_type');
    const platform = c.req.query('platform');
    if (goal || product || plan || accountType || firm || drawdown || platform || instrument || session) {
      const items = (publication.items ?? publication.candidates ?? []).filter((candidate) => {
        const strategy = (candidate.strategy ?? {}) as Record<string, unknown>;
        const candidateProduct = (candidate.product ?? {}) as Record<string, unknown>;
        return (!goal || candidateProduct.goal === goal || strategy.goal === goal)
          && (!product || candidateProduct.product === product)
          && (!plan || candidateProduct.plan === plan)
          && (!accountType || candidateProduct.account_type === accountType)
          && (!firm || candidateProduct.firm === firm)
          && (!drawdown || candidateProduct.drawdown_type === drawdown)
          && (!platform || candidateProduct.platform === platform)
          && (!instrument || strategy.instrument === instrument)
          && (!session || strategy.session === session);
      });
      publication = { ...publication, items, population: { ...publication.population, filtered_candidate_count: items.length } };
    }
    const response = buildDiscoveryResponse(publication, row.publication_id, limit, offset);
    const selectedCandidates = publication.items ?? publication.candidates ?? [];
    const candidateSizes = selectedCandidates
      .map((candidate) => (candidate.product as Record<string, unknown> | undefined)?.account_size)
      .filter((value): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value > 0);
    const requestedSize = accountSize ? Number(accountSize) : null;
    const compatibility = requestedSize === null || candidateSizes.length === 0 || candidateSizes.length !== selectedCandidates.length
      ? 'unknown' as const
      : candidateSizes.every((size) => size === requestedSize) ? 'compatible' as const : 'incompatible' as const;
    const supplied = accountSize !== undefined || evaluationFee !== undefined || activationFee !== undefined;
    return c.json({ ...response, replay_context: { mode: requestedId ? 'pinned_snapshot' : 'current_discovery', refreshed: false }, economic_overlay: {
      status: supplied ? 'supplied' : 'unknown',
      account_size: requestedSize,
      compatibility,
      compatibility_scope: 'account_size_only',
      account_fit_status: 'not_assessed',
      costs: { evaluation_fee: evaluationFee === undefined ? null : Number(evaluationFee), activation_fee: activationFee === undefined ? null : Number(activationFee) },
      cost_status: evaluationFee === undefined && activationFee === undefined ? 'unknown' : 'user_supplied',
      affects_ranking: false,
    } });
  } catch (error) {
    console.error('Discovery shortlist query failed:', error);
    return c.json({ error: 'discovery_publication_unavailable', contract_version: DISCOVERY_CONTRACT_VERSION }, 503);
  }
});

export default router;
