import { Hono } from 'hono';
import { sql } from '../db';
import { requireBearerAuth } from '../middleware/auth';
import { buildDiscoveryResponse, DISCOVERY_CONTRACT_VERSION, type DiscoveryPublication } from '../lib/discovery-contract';

const router = new Hono();
router.use('/api/discovery/shortlist', requireBearerAuth);

function bounded(value: string | undefined, fallback: number, max: number): number | null {
  if (value === undefined) return fallback;
  if (!/^\d+$/.test(value)) return null;
  const n = Number(value);
  return Number.isSafeInteger(n) && n >= 0 && n <= max ? n : null;
}

router.get('/api/discovery/shortlist', async (c) => {
  const limit = bounded(c.req.query('limit'), 5, 5);
  const offset = bounded(c.req.query('offset'), 0, 100000);
  if (limit === null || offset === null || limit < 1) return c.json({ error: 'invalid_pagination' }, 400);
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
    return c.json(buildDiscoveryResponse(row.payload, row.publication_id, limit, offset));
  } catch (error) {
    console.error('Discovery shortlist query failed:', error);
    return c.json({ error: 'discovery_publication_unavailable', contract_version: DISCOVERY_CONTRACT_VERSION }, 503);
  }
});

export default router;
