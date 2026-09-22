import { Hono } from 'hono';
import { sql } from '../db';
import { requireBearerAuth, requireFindStrategyReadBearerAuth } from '../middleware/auth';
import { buildDiscoveryResponse, DISCOVERY_CONTRACT_VERSION, DISCOVERY_NORMALIZED_CONTRACT_VERSION,
  validateDiscoveryPublication, validateNormalizedDiscoveryPublication,
  normalizedResultSetHash,
  type DiscoveryCandidate, type DiscoveryPublication } from '../lib/discovery-contract';

const router = new Hono();
// The canonical GET carries the scoped credential on its handler. Any other
// method on this exact path remains on the internal boundary rather than
// allowing the read credential to authorize a mutation-shaped request.
router.use('/api/discovery/shortlist', async (c, next) => {
  if (c.req.method === 'GET') return next();
  return requireBearerAuth(c, next);
});

export type DiscoveryReplayContext = { mode: 'pinned_snapshot' | 'current_discovery'; refreshed: false };

/** Freshness is returned as diagnostics; it is not a recommendation veto. */
export function discoveryFreshnessDiagnostics(
  publication: DiscoveryPublication,
  now: Date = new Date(),
): { valid: boolean; as_of: string | null; age_days: number | null; max_source_age_days: number | null; stale: boolean | null } {
  const asOf = Date.parse(publication.as_of ?? '');
  const threshold = Number((publication.policy?.thresholds as Record<string, unknown> | undefined)?.max_source_age_days);
  const ageDays = Number.isFinite(asOf) ? Math.max(0, (now.getTime() - asOf) / 86_400_000) : null;
  const maxDays = Number.isFinite(threshold) && threshold >= 0 ? threshold : null;
  return { valid: ageDays !== null && maxDays !== null, as_of: publication.as_of ?? null, age_days: ageDays,
    max_source_age_days: maxDays, stale: ageDays === null || maxDays === null ? null : ageDays > maxDays };
}

function bounded(value: string | undefined, fallback: number, max: number): number | null {
  if (value === undefined) return fallback;
  if (!/^\d+$/.test(value)) return null;
  const n = Number(value);
  return Number.isSafeInteger(n) && n >= 0 && n <= max ? n : null;
}

const POSTGRES_INTEGER_MAX = 2_147_483_647;

function normalizedItemError(item: unknown): string | null {
  if (!item || typeof item !== 'object' || Array.isArray(item)) return 'item_not_object';
  const row = item as Record<string, unknown>;
  if (typeof row.candidate_id !== 'string' || !row.candidate_id.trim()
    || typeof row.winner_id !== 'string' || !row.winner_id.trim()) return 'item_identity_missing';
  for (const axis of ['product', 'strategy', 'research', 'execution', 'economic'] as const) {
    if (!row[axis] || typeof row[axis] !== 'object' || Array.isArray(row[axis])) return `item_${axis}_missing`;
  }
  const objective = row.objective;
  if (!objective || typeof objective !== 'object' || Array.isArray(objective)
    || typeof (objective as Record<string, unknown>).positive !== 'boolean') return 'item_objective_missing';
  return null;
}

router.get('/api/discovery/shortlist', requireFindStrategyReadBearerAuth, async (c) => {
  const allowed = new Set(['publication_id', 'limit', 'offset', 'goal', 'product', 'plan', 'account_type', 'firm', 'drawdown_type', 'platform', 'instrument', 'session', 'account_size', 'evaluation_fee', 'activation_fee']);
  const unknown = [...new URL(c.req.url).searchParams.keys()].find((key) => !allowed.has(key));
  if (unknown) return c.json({ error: 'unsupported_discovery_parameter', parameter: unknown }, 400);
  const limit = bounded(c.req.query('limit'), 5, 5);
  // The full expected universe is roughly 400k winner/product rows. Keep
  // replay-compatible offset pagination, but cap adversarial deep scans close
  // to that measured envelope instead of permitting multi-million-row OFFSETs.
  const offset = bounded(c.req.query('offset'), 0, 500_000);
  if (limit === null || offset === null || limit < 1) return c.json({ error: 'invalid_pagination' }, 400);
  const accountSize = c.req.query('account_size');
  const evaluationFee = c.req.query('evaluation_fee');
  const activationFee = c.req.query('activation_fee');
  if (accountSize !== undefined && (!/^\d+$/.test(accountSize) || (!Number.isSafeInteger(Number(accountSize)) || Number(accountSize) < 1 || Number(accountSize) > POSTGRES_INTEGER_MAX))) return c.json({ error: 'invalid_account_size' }, 400);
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
  const goal = c.req.query('goal') ?? null;
  const product = c.req.query('product') ?? null;
  const instrument = c.req.query('instrument') ?? null;
  const session = c.req.query('session') ?? null;
  const plan = c.req.query('plan') ?? null;
  const accountType = c.req.query('account_type') ?? null;
  const firm = c.req.query('firm') ?? null;
  const drawdown = c.req.query('drawdown_type') ?? null;
  const platform = c.req.query('platform') ?? null;
  const requestedSize = accountSize ? Number(accountSize) : null;
  try {
    return await sql.begin('read only isolation level repeatable read', async (tx) => {
      const q = tx as unknown as typeof sql;
      let rows = requestedId
      ? await q`SELECT p.publication_id::text, p.payload, a.archived_at,
                         a.artifact_sha256, a.item_count AS archived_item_count
                         ,c.attempt_id::text AS committed_attempt_id,
                          c.item_count AS committed_item_count, c.manifest_hash AS committed_manifest_hash
                    FROM discovery_evidence_publications p
                    LEFT JOIN discovery_publication_archive_receipts a USING (publication_id)
                    LEFT JOIN discovery_publication_commits c USING (publication_id)
                   WHERE p.publication_id::text = ${requestedId} LIMIT 1`
      : await q`SELECT p.publication_id::text, p.payload, a.archived_at,
                         a.artifact_sha256, a.item_count AS archived_item_count
                         ,c.attempt_id::text AS committed_attempt_id,
                          c.item_count AS committed_item_count, c.manifest_hash AS committed_manifest_hash
                    FROM discovery_evidence_publications p
                    LEFT JOIN discovery_publication_archive_receipts a USING (publication_id)
                    JOIN discovery_publication_commits c USING (publication_id)
                   WHERE p.contract_version = ${DISCOVERY_NORMALIZED_CONTRACT_VERSION}
                   ORDER BY c.source_as_of DESC, c.committed_at DESC, p.publication_id DESC LIMIT 1`;
      if (!requestedId && !rows.length) {
        rows = await q`SELECT p.publication_id::text, p.payload, a.archived_at,
                              a.artifact_sha256, a.item_count AS archived_item_count
                         FROM discovery_evidence_publications p
                         LEFT JOIN discovery_publication_archive_receipts a USING (publication_id)
                        WHERE p.contract_version = ${DISCOVERY_CONTRACT_VERSION}
                        ORDER BY p.published_at DESC, p.publication_id DESC LIMIT 1`;
      }
    if (!rows.length) return c.json({ error: 'discovery_publication_unavailable', contract_version: DISCOVERY_CONTRACT_VERSION }, 503);
    const row = rows[0] as { publication_id: string; payload: DiscoveryPublication;
      archived_at?: string | null; artifact_sha256?: string | null; archived_item_count?: number | null;
      committed_attempt_id?: string | null; committed_item_count?: number | null; committed_manifest_hash?: string | null };
    if (row.payload.contract_version === DISCOVERY_NORMALIZED_CONTRACT_VERSION) {
      const validationError = validateNormalizedDiscoveryPublication(row.payload, row.publication_id);
      if (validationError) return c.json({ error: 'invalid_discovery_publication', reason: validationError,
        contract_version: DISCOVERY_NORMALIZED_CONTRACT_VERSION }, 503);
      const freshness = discoveryFreshnessDiagnostics(row.payload);
      if (!freshness.valid) return c.json({ error: 'invalid_discovery_publication',
        reason: 'invalid_freshness_contract', contract_version: DISCOVERY_NORMALIZED_CONTRACT_VERSION }, 503);
      if (!row.committed_attempt_id || row.committed_item_count === null || row.committed_item_count === undefined
        || !row.committed_manifest_hash) {
        return c.json({ error: 'invalid_discovery_publication', reason: 'publication_commit_missing',
          contract_version: DISCOVERY_NORMALIZED_CONTRACT_VERSION }, 503);
      }
      if (row.archived_at) return c.json({ error: 'discovery_publication_archived',
        contract_version: DISCOVERY_NORMALIZED_CONTRACT_VERSION,
        publication_id: row.publication_id, archived_at: row.archived_at,
        candidate_count: row.archived_item_count,
        artifact_sha256: row.artifact_sha256,
        restoration: 'verify and restore the checksummed discovery evidence artifact per RUNBOOK' },
      requestedId ? 410 : 503);
      const filter = { publicationId: row.publication_id, goal, product, plan, accountType, firm,
        drawdown, platform, instrument, session, requestedSize };
      if (row.committed_manifest_hash !== null && row.committed_manifest_hash !== undefined
        && row.committed_manifest_hash !== ((row.payload as Record<string, unknown>).storage as Record<string, unknown>).manifest_hash) {
        return c.json({ error: 'invalid_discovery_publication', reason: 'commit_manifest_mismatch',
          contract_version: DISCOVERY_NORMALIZED_CONTRACT_VERSION }, 503);
      }
      const latestAttemptRows = await q`
        SELECT attempt_id::text, status, requested_at, started_at, finished_at,
               committed_publication_id::text, failure_code, failure_detail,
               data_as_of, source_revision, source_snapshot_id, expected_item_count, metadata
          FROM discovery_refresh_attempts
         ORDER BY requested_at DESC, attempt_id DESC LIMIT 1`;
      const latestFailureRows = await q`
        SELECT failure_id::text, attempt_id::text, run_id, stage, failure_code,
               failure_detail, retryable, metadata, failed_at
          FROM discovery_refresh_failures
         ORDER BY failed_at DESC, failure_id DESC LIMIT 1`;
      const selectedAttemptRows = row.committed_attempt_id ? await q`
        SELECT attempt_id::text, status, requested_at, started_at, finished_at,
               committed_publication_id::text, failure_code, failure_detail,
               data_as_of, source_revision, source_snapshot_id, expected_item_count, metadata
          FROM discovery_refresh_attempts
         WHERE attempt_id = ${row.committed_attempt_id}::uuid LIMIT 1` : [];
      const rankedCountRows = await q`
        SELECT count(*)::text AS total
          FROM discovery_publication_items
         WHERE publication_id = ${filter.publicationId}::uuid AND rank > 0
           AND (${filter.goal}::text IS NULL OR selector_goal = ${filter.goal})
           AND (${filter.product}::text IS NULL OR selector_product = ${filter.product})
           AND (${filter.plan}::text IS NULL OR selector_plan = ${filter.plan})
           AND (${filter.accountType}::text IS NULL OR selector_account_type = ${filter.accountType})
           AND (${filter.firm}::text IS NULL OR selector_firm = ${filter.firm})
           AND (${filter.drawdown}::text IS NULL OR selector_drawdown_type = ${filter.drawdown})
           AND (${filter.platform}::text IS NULL OR selector_platform = ${filter.platform})
           AND (${filter.instrument}::text IS NULL OR selector_instrument = ${filter.instrument})
           AND (${filter.session}::text IS NULL OR selector_session = ${filter.session})
           AND (${filter.requestedSize}::integer IS NULL OR selector_account_size = ${filter.requestedSize})`;
      const researchCountRows = await q`
        SELECT count(*)::text AS total
          FROM discovery_publication_items
         WHERE publication_id = ${filter.publicationId}::uuid AND rank = 0
           AND (${filter.goal}::text IS NULL OR selector_goal = ${filter.goal})
           AND (${filter.product}::text IS NULL OR selector_product = ${filter.product})
           AND (${filter.plan}::text IS NULL OR selector_plan = ${filter.plan})
           AND (${filter.accountType}::text IS NULL OR selector_account_type = ${filter.accountType})
           AND (${filter.firm}::text IS NULL OR selector_firm = ${filter.firm})
           AND (${filter.drawdown}::text IS NULL OR selector_drawdown_type = ${filter.drawdown})
           AND (${filter.platform}::text IS NULL OR selector_platform = ${filter.platform})
           AND (${filter.instrument}::text IS NULL OR selector_instrument = ${filter.instrument})
           AND (${filter.session}::text IS NULL OR selector_session = ${filter.session})
           AND (${filter.requestedSize}::integer IS NULL OR selector_account_size = ${filter.requestedSize})`;
      const rankedRows = await q`
        SELECT item, rank FROM discovery_publication_items
         WHERE publication_id = ${filter.publicationId}::uuid AND rank > 0
           AND (${filter.goal}::text IS NULL OR selector_goal = ${filter.goal})
           AND (${filter.product}::text IS NULL OR selector_product = ${filter.product})
           AND (${filter.plan}::text IS NULL OR selector_plan = ${filter.plan})
           AND (${filter.accountType}::text IS NULL OR selector_account_type = ${filter.accountType})
           AND (${filter.firm}::text IS NULL OR selector_firm = ${filter.firm})
           AND (${filter.drawdown}::text IS NULL OR selector_drawdown_type = ${filter.drawdown})
           AND (${filter.platform}::text IS NULL OR selector_platform = ${filter.platform})
           AND (${filter.instrument}::text IS NULL OR selector_instrument = ${filter.instrument})
           AND (${filter.session}::text IS NULL OR selector_session = ${filter.session})
           AND (${filter.requestedSize}::integer IS NULL OR selector_account_size = ${filter.requestedSize})
         ORDER BY rank, item_key LIMIT ${limit} OFFSET ${offset}`;
      const researchRows = await q`
        SELECT item FROM discovery_publication_items
         WHERE publication_id = ${filter.publicationId}::uuid AND rank = 0
           AND (${filter.goal}::text IS NULL OR selector_goal = ${filter.goal})
           AND (${filter.product}::text IS NULL OR selector_product = ${filter.product})
           AND (${filter.plan}::text IS NULL OR selector_plan = ${filter.plan})
           AND (${filter.accountType}::text IS NULL OR selector_account_type = ${filter.accountType})
           AND (${filter.firm}::text IS NULL OR selector_firm = ${filter.firm})
           AND (${filter.drawdown}::text IS NULL OR selector_drawdown_type = ${filter.drawdown})
           AND (${filter.platform}::text IS NULL OR selector_platform = ${filter.platform})
           AND (${filter.instrument}::text IS NULL OR selector_instrument = ${filter.instrument})
           AND (${filter.session}::text IS NULL OR selector_session = ${filter.session})
           AND (${filter.requestedSize}::integer IS NULL OR selector_account_size = ${filter.requestedSize})
         ORDER BY item_key LIMIT ${limit} OFFSET ${offset}`;
      const recommendationRows = await q`
        SELECT item, rank FROM discovery_publication_items
         WHERE publication_id = ${filter.publicationId}::uuid AND rank > 0
           AND COALESCE((item->'objective'->>'positive')::boolean, false)
           AND (${filter.goal}::text IS NULL OR selector_goal = ${filter.goal})
           AND (${filter.product}::text IS NULL OR selector_product = ${filter.product})
           AND (${filter.plan}::text IS NULL OR selector_plan = ${filter.plan})
           AND (${filter.accountType}::text IS NULL OR selector_account_type = ${filter.accountType})
           AND (${filter.firm}::text IS NULL OR selector_firm = ${filter.firm})
           AND (${filter.drawdown}::text IS NULL OR selector_drawdown_type = ${filter.drawdown})
           AND (${filter.platform}::text IS NULL OR selector_platform = ${filter.platform})
           AND (${filter.instrument}::text IS NULL OR selector_instrument = ${filter.instrument})
           AND (${filter.session}::text IS NULL OR selector_session = ${filter.session})
           AND (${filter.requestedSize}::integer IS NULL OR selector_account_size = ${filter.requestedSize})
         ORDER BY rank, item_key LIMIT 1`;
      const ranked = (rankedRows as unknown as Array<{ item: DiscoveryCandidate; rank: number }>).map((entry) => ({ ...entry.item, rank: entry.rank }));
      const researchOnly = (researchRows as unknown as Array<{ item: DiscoveryCandidate }>).map((entry) => ({ ...entry.item, research_only: true }));
      const rankedTotal = Number((rankedCountRows[0] as { total?: string } | undefined)?.total ?? 0);
      const researchTotal = Number((researchCountRows[0] as { total?: string } | undefined)?.total ?? 0);
      const manifest = ((row.payload as Record<string, unknown>).storage as Record<string, unknown>).manifest_hash;
      const expectedCount = row.committed_item_count ?? row.payload.population?.candidate_count;
      const hasSelector = [goal, product, plan, accountType, firm, drawdown, platform, instrument, session, requestedSize].some((value) => value !== null);
      if (!Number.isSafeInteger(rankedTotal) || rankedTotal < 0 || !Number.isSafeInteger(researchTotal) || researchTotal < 0
        || (!hasSelector && (!Number.isSafeInteger(Number(expectedCount)) || rankedTotal + researchTotal !== Number(expectedCount)))) {
        return c.json({ error: 'discovery_publication_unavailable', contract_version: DISCOVERY_NORMALIZED_CONTRACT_VERSION }, 503);
      }
      for (const entry of [...ranked, ...researchOnly, ...recommendationRows.map((entry) => (entry as { item: unknown }).item)]) {
        const itemError = normalizedItemError(entry);
        if (itemError) return c.json({ error: 'invalid_discovery_publication', reason: itemError,
          contract_version: DISCOVERY_NORMALIZED_CONTRACT_VERSION }, 503);
      }
      const supplied = accountSize !== undefined || evaluationFee !== undefined || activationFee !== undefined;
      const returnedSizes = ranked.map((candidate) => (candidate.product as Record<string, unknown>).account_size)
        .filter((value): value is number => typeof value === 'number');
      const compatibility = requestedSize === null || returnedSizes.length === 0 ? 'unknown' as const
        : returnedSizes.every((size) => size === requestedSize) ? 'compatible' as const : 'incompatible' as const;
      return c.json({ contract_version: DISCOVERY_NORMALIZED_CONTRACT_VERSION,
        policy_version: row.payload.policy?.version, publication_id: row.publication_id,
        as_of: row.payload.as_of ?? null, source: row.payload.source ?? null,
        // Keep the old field for clients that only need global refresh health,
        // while making its scope explicit for pinned replay callers.
        refresh_status: latestAttemptRows.length ? latestAttemptRows[0] : null,
        latest_refresh_status: { attempt: latestAttemptRows.length ? latestAttemptRows[0] : null,
          failure: latestFailureRows.length ? latestFailureRows[0] : null },
        selected_publication_status: selectedAttemptRows.length ? selectedAttemptRows[0] : null,
        policy: row.payload.policy, population: { ...row.payload.population,
          filtered_candidate_count: rankedTotal + researchTotal,
          filter_status: rankedTotal + researchTotal > 0 ? 'available' : 'no_matching_candidates' },
        items: ranked, research_only: researchOnly,
        research_pagination: { limit, offset, total: researchTotal },
        recommendation: recommendationRows.length
          ? { ...(recommendationRows[0] as { item: DiscoveryCandidate }).item,
              rank: (recommendationRows[0] as { rank: number }).rank } : null,
        pagination: { limit, offset, total: rankedTotal, result_set_hash: normalizedResultSetHash(row.publication_id, String(manifest),
          { goal, product, plan, account_type: accountType, firm, drawdown_type: drawdown, platform, instrument, session, account_size: requestedSize }),
          order: 'objective_desc,survival_desc,failure_asc,net_desc,drawdown_asc,candidate_id' },
        freshness, replay_context: { mode: requestedId ? 'pinned_snapshot' : 'current_discovery', refreshed: false },
        economic_overlay: { status: supplied ? 'supplied' : 'unknown', account_size: requestedSize,
          compatibility, compatibility_scope: 'account_size_only', account_fit_status: 'not_assessed',
          costs: { evaluation_fee: evaluationFee === undefined ? null : Number(evaluationFee),
            activation_fee: activationFee === undefined ? null : Number(activationFee) },
          cost_status: evaluationFee === undefined && activationFee === undefined ? 'unknown' : 'user_supplied',
          affects_ranking: false } });
    }
    const validationError = validateDiscoveryPublication(row.payload, row.publication_id);
    if (validationError) return c.json({ error: 'invalid_discovery_publication', reason: validationError, contract_version: DISCOVERY_CONTRACT_VERSION }, 503);
    const freshness = discoveryFreshnessDiagnostics(row.payload);
    if (!freshness.valid) return c.json({ error: 'invalid_discovery_publication', reason: 'invalid_freshness_contract', contract_version: DISCOVERY_CONTRACT_VERSION }, 503);
    let publication = row.payload;
    if (goal || product || plan || accountType || firm || drawdown || platform || instrument || session || accountSize) {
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
          && (!accountSize || candidateProduct.account_size === Number(accountSize))
          && (!instrument || strategy.instrument === instrument)
          && (!session || strategy.session === session);
      });
      const productAvailability = Array.isArray(publication.population?.product_availability)
        ? publication.population.product_availability as Array<Record<string, unknown>> : [];
      const requestedProductAvailability = productAvailability.filter((entry) => {
        const identity = (entry.product ?? {}) as Record<string, unknown>;
        return (!goal || identity.goal === goal)
          && (!accountType || identity.account_type === accountType)
          && (!firm || identity.firm === firm)
          && (!product || identity.product === product)
          && (!plan || identity.plan === plan)
          && (!drawdown || identity.drawdown_type === drawdown)
          && (!platform || identity.platform === platform)
          && (!accountSize || identity.account_size === Number(accountSize));
      });
      publication = { ...publication, items, population: { ...publication.population,
        filtered_candidate_count: items.length,
        requested_product_availability: requestedProductAvailability,
        filter_status: items.length ? 'available'
          : !requestedProductAvailability.length ? 'unsupported_product'
          : requestedProductAvailability.some((entry) => entry.status === 'available')
            ? 'no_matching_candidates' : 'unavailable',
      } };
    }
    const response = buildDiscoveryResponse(publication, row.publication_id, limit, offset);
    const selectedCandidates = publication.items ?? publication.candidates ?? [];
    const candidateSizes = selectedCandidates
      .map((candidate) => (candidate.product as Record<string, unknown> | undefined)?.account_size)
      .filter((value): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value > 0);
    const compatibility = requestedSize === null || candidateSizes.length === 0 || candidateSizes.length !== selectedCandidates.length
      ? 'unknown' as const
      : candidateSizes.every((size) => size === requestedSize) ? 'compatible' as const : 'incompatible' as const;
    const supplied = accountSize !== undefined || evaluationFee !== undefined || activationFee !== undefined;
    return c.json({ ...response, freshness, replay_context: { mode: requestedId ? 'pinned_snapshot' : 'current_discovery', refreshed: false }, economic_overlay: {
      status: supplied ? 'supplied' : 'unknown',
      account_size: requestedSize,
      compatibility,
      compatibility_scope: 'account_size_only',
      account_fit_status: 'not_assessed',
      costs: { evaluation_fee: evaluationFee === undefined ? null : Number(evaluationFee), activation_fee: activationFee === undefined ? null : Number(activationFee) },
      cost_status: evaluationFee === undefined && activationFee === undefined ? 'unknown' : 'user_supplied',
      affects_ranking: false,
    } });
    });
  } catch (error) {
    console.error('Discovery shortlist query failed:', error);
    return c.json({ error: 'discovery_publication_unavailable', contract_version: DISCOVERY_CONTRACT_VERSION }, 503);
  }
});

export default router;
