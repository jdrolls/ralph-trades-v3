import { Hono } from 'hono';
import { sql } from '../db';
import { requireBearerAuth } from '../middleware/auth';
import {
  EVIDENCE_TIERS,
  OPPORTUNITY_POLICY_VERSION,
  OPPORTUNITY_STAGES,
  STRATEGY_SCOPE_VERSION,
  buildOpportunityResponse,
  decodeOpportunityCursor,
  type EvidenceTier,
  type OpportunityEvidenceRow,
  type OpportunityRequest,
  type OpportunityStage,
} from '../lib/opportunity-contract';

const router = new Hono();
router.use('/api/opportunities', requireBearerAuth);

const TOKEN = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$/;
const SNAPSHOT_ID = /^(?:[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}|\d+:\d+:(?:\d+(?:,\d+)*)?)$/;
const SHA256 = /^[a-f0-9]{64}$/;
const UTC_ISO = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?Z$/;

const PRODUCT_IDENTITIES = new Set([
  'apex|performance-account|25k-eod-trailing|25000',
  'apex|performance-account|50k-eod-trailing|50000',
  'apex|performance-account|100k-eod-trailing|100000',
  'apex|performance-account|150k-eod-trailing|150000',
  'tradeify|select|flex-5-day-post-2026-09-01|50000',
  'tradeify|select|flex-5-day-post-2026-09-01|100000',
]);

type ParseResult = { ok: true; value: OpportunityRequest } | { ok: false; error: string };

function required(query: Record<string, string>, key: string): string | null {
  const value = query[key];
  return value && value.trim() ? value.trim() : null;
}

function positiveInteger(value: string | null, name: string, max: number): number | string {
  if (value === null || !/^\d+$/.test(value)) return `${name} must be a positive integer`;
  const parsed = Number(value);
  if (!Number.isSafeInteger(parsed) || parsed < 1 || parsed > max) {
    return `${name} must be between 1 and ${max}`;
  }
  return parsed;
}

export function parseOpportunityRequest(
  query: Record<string, string>,
  now = new Date(),
): ParseResult {
  const requiredKeys = [
    'as_of', 'snapshot_id', 'snapshot_hash', 'ranking_policy_version',
    'strategy_scope_version', 'strategy_scope_fingerprint',
    'firm', 'product', 'plan', 'account_size',
    'stage', 'currency', 'horizon_days', 'model_version', 'cost_model_version',
    'fill_model_version', 'rule_version', 'evidence_tier', 'max_data_age_days',
  ] as const;
  for (const key of requiredKeys) {
    if (!required(query, key)) return { ok: false, error: `${key} is required` };
  }

  const asOfRaw = required(query, 'as_of')!;
  if (!UTC_ISO.test(asOfRaw)) return { ok: false, error: 'as_of must be an explicit UTC ISO-8601 timestamp' };
  const asOf = new Date(asOfRaw);
  if (!Number.isFinite(asOf.getTime())) return { ok: false, error: 'as_of must be a valid timestamp' };
  if (asOf.getTime() > now.getTime()) return { ok: false, error: 'as_of cannot be in the future' };

  const snapshotId = required(query, 'snapshot_id')!;
  const snapshotHash = required(query, 'snapshot_hash')!;
  if (snapshotId.length > 256 || !SNAPSHOT_ID.test(snapshotId)) {
    return { ok: false, error: 'snapshot_id has invalid characters or length' };
  }
  if (!SHA256.test(snapshotHash)) return { ok: false, error: 'snapshot_hash must be a SHA-256 digest' };
  if (query.ranking_policy_version !== OPPORTUNITY_POLICY_VERSION) {
    return { ok: false, error: `ranking_policy_version must be ${OPPORTUNITY_POLICY_VERSION}` };
  }
  if (query.strategy_scope_version !== STRATEGY_SCOPE_VERSION) {
    return { ok: false, error: `strategy_scope_version must be ${STRATEGY_SCOPE_VERSION}` };
  }
  if (!SHA256.test(query.strategy_scope_fingerprint)) {
    return { ok: false, error: 'strategy_scope_fingerprint must be a SHA-256 digest' };
  }

  for (const key of ['firm', 'product', 'plan', 'model_version', 'cost_model_version', 'fill_model_version', 'rule_version'] as const) {
    if (!TOKEN.test(query[key])) return { ok: false, error: `${key} has invalid characters or length` };
  }
  const accountSize = positiveInteger(required(query, 'account_size'), 'account_size', 1_000_000);
  if (typeof accountSize === 'string') return { ok: false, error: accountSize };
  const horizonDays = positiveInteger(required(query, 'horizon_days'), 'horizon_days', 3650);
  if (typeof horizonDays === 'string') return { ok: false, error: horizonDays };
  const maxDataAgeDays = positiveInteger(required(query, 'max_data_age_days'), 'max_data_age_days', 3650);
  if (typeof maxDataAgeDays === 'string') return { ok: false, error: maxDataAgeDays };

  const stage = query.stage as OpportunityStage;
  if (!(OPPORTUNITY_STAGES as readonly string[]).includes(stage)) {
    return { ok: false, error: `stage must be ${OPPORTUNITY_STAGES.join(', ')}` };
  }
  const evidenceTier = query.evidence_tier as EvidenceTier;
  if (!(EVIDENCE_TIERS as readonly string[]).includes(evidenceTier)) {
    return { ok: false, error: `evidence_tier must be ${EVIDENCE_TIERS.join(', ')}` };
  }
  if (!/^[A-Z]{3}$/.test(query.currency)) {
    return { ok: false, error: 'currency must be a three-letter uppercase code' };
  }
  if (query.currency !== 'USD') return { ok: false, error: 'currency USD is the only supported unit' };

  const productIdentity = `${query.firm}|${query.product}|${query.plan}|${accountSize}`;
  if (!PRODUCT_IDENTITIES.has(productIdentity)) {
    return { ok: false, error: 'unsupported or contradictory firm/product/plan/account_size identity' };
  }

  const limitRaw = query.limit ?? '25';
  const limit = positiveInteger(limitRaw, 'limit', 100);
  if (typeof limit === 'string') return { ok: false, error: limit };
  let offset: number;
  let cursorResultSetHash: string | null;
  try {
    const decoded = decodeOpportunityCursor(query.cursor, {
      snapshot_id: snapshotId,
      snapshot_hash: snapshotHash,
      as_of: asOf.toISOString(),
      strategy_scope_fingerprint: query.strategy_scope_fingerprint,
    });
    offset = decoded.offset;
    cursorResultSetHash = decoded.resultSetHash;
  } catch (error) {
    return { ok: false, error: error instanceof Error ? error.message : 'invalid cursor' };
  }
  const portfolioSnapshot = query.portfolio_snapshot_id?.trim() || null;
  if (portfolioSnapshot && !TOKEN.test(portfolioSnapshot)) {
    return { ok: false, error: 'portfolio_snapshot_id has invalid characters or length' };
  }

  return {
    ok: true,
    value: {
      as_of: asOf.toISOString(),
      snapshot_id: snapshotId,
      snapshot_hash: snapshotHash,
      ranking_policy_version: OPPORTUNITY_POLICY_VERSION,
      strategy_scope_version: STRATEGY_SCOPE_VERSION,
      strategy_scope_fingerprint: query.strategy_scope_fingerprint,
      firm: query.firm,
      product: query.product,
      plan: query.plan,
      account_size: accountSize,
      stage,
      currency: query.currency,
      horizon_days: horizonDays,
      model_version: query.model_version,
      cost_model_version: query.cost_model_version,
      fill_model_version: query.fill_model_version,
      rule_version: query.rule_version,
      evidence_tier: evidenceTier,
      max_data_age_days: maxDataAgeDays,
      portfolio_snapshot_id: portfolioSnapshot,
      limit,
      offset,
      cursor_result_set_hash: cursorResultSetHash,
    },
  };
}

async function readOpportunityEvidence(request: OpportunityRequest): Promise<OpportunityEvidenceRow[]> {
  return sql.begin('read only isolation level repeatable read', async (tx) => {
    // postgres.js TransactionSql is callable at runtime; its TS Omit<> loses
    // the tag signature. Mirror the established decision-brief typed alias.
    const q = tx as unknown as typeof sql;
    return await q`
      WITH compatible AS (
        SELECT wee.*,
               COUNT(*) OVER (PARTITION BY wee.winner_id) AS duplicate_evidence_count,
               ROW_NUMBER() OVER (
                 PARTITION BY wee.winner_id
                 ORDER BY wee.available_at DESC, wee.evaluated_at DESC, wee.id DESC
               ) AS evidence_ordinal
        FROM winner_economic_evaluations wee
        JOIN economic_model_epochs eme ON eme.id = wee.epoch_id
        WHERE wee.firm = ${request.firm}
          AND wee.product = ${request.product}
          AND wee.plan = ${request.plan}
          AND wee.stage = ${request.stage}
          AND wee.account_size = ${request.account_size}
          AND wee.horizon_days = ${request.horizon_days}
          AND wee.currency = ${request.currency}
          AND wee.source_snapshot_id = ${request.snapshot_id}
          AND wee.source_snapshot_hash = ${request.snapshot_hash}
          AND wee.model_version = ${request.model_version}
          AND wee.cost_model_version = ${request.cost_model_version}
          AND wee.fill_model_version = ${request.fill_model_version}
          AND wee.rule_version = ${request.rule_version}
          AND wee.available_at <= ${request.as_of}
          AND wee.data_as_of <= ${request.as_of}
          AND eme.effective_at <= ${request.as_of}
          AND eme.data_as_of <= ${request.as_of}
          AND eme.model_version = wee.model_version
          AND eme.cost_model_version = wee.cost_model_version
          AND eme.fill_model_version = wee.fill_model_version
          AND eme.rule_version = wee.rule_version
          AND eme.source_snapshot_id = wee.source_snapshot_id
          AND eme.source_snapshot_hash = wee.source_snapshot_hash
          AND eme.source_revision = wee.source_revision
      )
      SELECT e.id AS evaluation_id, e.evaluation_key, e.winner_id,
             e.firm, e.product, e.plan, e.stage, e.account_size, e.horizon_days,
             e.currency, e.model_version, e.cost_model_version, e.fill_model_version,
             e.rule_version, e.source_snapshot_id, e.source_snapshot_hash,
             e.source_revision, e.data_start_at, e.data_end_at, e.data_as_of,
             e.evaluated_at, e.available_at, e.gross_cash_received,
             e.trader_cash_received, e.account_withdrawal_debits,
             e.evaluation_fees, e.activation_fees, e.renewal_fees,
             e.payout_fees, e.transaction_fees, e.total_fees,
             e.net_received_cash, e.expected_purchase_outlay,
             e.uncertainty_method, e.effective_sample_size, e.sample_count,
             e.censored_count, e.net_cash_stddev, e.net_cash_p05,
             e.net_cash_p50, e.net_cash_p95, e.integrity_status,
             e.integrity_reasons, e.source_completeness, e.lifecycle_result,
             e.provenance, e.duplicate_evidence_count,
             w.name AS winner_name, w.strategy_type_id, w.instrument_id,
             w.parameters, r.parameter_hash, w.best_session, w.winner_mode,
             w.created_at AT TIME ZONE 'UTC' AS winner_created_at,
             w.edge_status, w.edge_gate_version,
             w.edge_oos_start, w.edge_oos_end, w.oos_trade_count,
             w.oos_expectancy, w.oos_ci_low,
             recent.computed_at AS recent_computed_at,
             recent.recent_data_days, recent.recent_net_profit,
             recent.recent_total_trades,
             similar_evidence.outcome_groups AS similar_outcome_groups,
             similar_evidence.failure_groups AS similar_failure_groups,
             target.archetype_key, target.key_schema_version,
             target.execution_fingerprint, target.fingerprint_schema_version,
             target.strategy_type_id AS target_strategy_type_id,
             target.instrument_id AS target_instrument_id,
             target.contract_scale AS target_contract_scale,
             target.bracket_band AS target_bracket_band,
             target.lifecycle_status AS target_lifecycle_status,
             cert.status AS certificate_status,
             cert.resulting_lifecycle AS certificate_lifecycle,
             cert.event_type AS certificate_event_type,
             cert.created_at AS certificate_created_at
      FROM compatible e
      JOIN winners w ON w.id = e.winner_id
        AND w.created_at AT TIME ZONE 'UTC' <= ${request.as_of}::timestamptz
      JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
      LEFT JOIN LATERAL (
        SELECT wsh.computed_at AT TIME ZONE 'UTC' AS computed_at,
               wsh.recent_data_days, wsh.recent_net_profit,
               wsh.recent_total_trades
        FROM winner_score_history wsh
        WHERE wsh.winner_id = w.id
          AND wsh.computed_at AT TIME ZONE 'UTC' <= ${request.as_of}::timestamptz
          AND wsh.data_end AT TIME ZONE 'UTC' <= ${request.as_of}::timestamptz
          AND wsh.data_end AT TIME ZONE 'UTC' > (${request.as_of}::timestamptz - INTERVAL '30 days')
        ORDER BY wsh.computed_at DESC, wsh.id DESC
        LIMIT 1
      ) recent ON TRUE
      LEFT JOIN LATERAL (
        SELECT COUNT(*) AS outcome_groups,
               COUNT(*) FILTER (WHERE cohort.recent_net_profit <= 0) AS failure_groups
        FROM (
          SELECT DISTINCT ON (COALESCE(r2.trial_identity, r2.parameter_hash, w2.id::text))
                 COALESCE(r2.trial_identity, r2.parameter_hash, w2.id::text) AS outcome_group,
                 wsh2.recent_net_profit
          FROM winners w2
          JOIN runs r2 ON r2.id = w2.run_id AND r2.optimization_mode = w2.winner_mode
          JOIN winner_score_history wsh2 ON wsh2.winner_id = w2.id
          WHERE w2.strategy_type_id = w.strategy_type_id
            AND w2.instrument_id = w.instrument_id
            AND w2.best_session IS NOT DISTINCT FROM w.best_session
            AND w2.created_at AT TIME ZONE 'UTC' <= ${request.as_of}::timestamptz
            AND w2.winner_mode = w.winner_mode
            AND wsh2.computed_at AT TIME ZONE 'UTC' <= ${request.as_of}::timestamptz
            AND wsh2.data_end AT TIME ZONE 'UTC' <= ${request.as_of}::timestamptz
            AND wsh2.computed_at AT TIME ZONE 'UTC' > (${request.as_of}::timestamptz - INTERVAL '30 days')
          ORDER BY COALESCE(r2.trial_identity, r2.parameter_hash, w2.id::text),
                   wsh2.computed_at DESC, wsh2.id DESC
        ) cohort
      ) similar_evidence ON TRUE
      LEFT JOIN LATERAL (
        SELECT t.archetype_key, t.key_schema_version, t.execution_fingerprint,
               t.fingerprint_schema_version, t.strategy_type_id, t.instrument_id,
               t.contract_scale, t.bracket_band, t.lifecycle_status
        FROM archetype_catalog_targets t
        JOIN archetype_catalog_snapshots s ON s.id = t.snapshot_id
        WHERE s.created_at AT TIME ZONE 'UTC' <= ${request.as_of}::timestamptz
          AND t.key_schema_version = 'archetype-key/v1'
          AND t.fingerprint_schema_version = 'execution-fingerprint/v1'
          AND t.identity_unavailable = false
          AND t.strategy_type_id = w.strategy_type_id
          AND t.instrument_id = w.instrument_id
          AND (
            t.candidate_winner_ids @> jsonb_build_array(w.id::text)
            OR t.contributing_winner_ids @> jsonb_build_array(w.id::text)
          )
        ORDER BY s.created_at DESC, s.id DESC, t.target_id
        LIMIT 1
      ) target ON TRUE
      LEFT JOIN LATERAL (
        SELECT ace.status, ace.resulting_lifecycle, ace.event_type,
               ace.created_at AT TIME ZONE 'UTC' AS created_at
        FROM archetype_certificate_events ace
        WHERE ace.archetype_key = target.archetype_key
          AND ace.key_schema_version = target.key_schema_version
          AND ace.execution_fingerprint = target.execution_fingerprint
          AND ace.fingerprint_schema_version = target.fingerprint_schema_version
          AND ace.created_at AT TIME ZONE 'UTC' <= ${request.as_of}::timestamptz
        ORDER BY ace.created_at DESC, ace.id DESC
        LIMIT 1
      ) cert ON TRUE
      WHERE e.evidence_ordinal = 1
      ORDER BY e.net_received_cash DESC NULLS LAST, e.winner_id ASC
    ` as unknown as OpportunityEvidenceRow[];
  });
}

router.get('/api/opportunities', async (c) => {
  const query = Object.fromEntries(new URL(c.req.url).searchParams.entries());
  const parsed = parseOpportunityRequest(query);
  if (!parsed.ok) return c.json({ error: 'invalid_opportunity_request', reason: parsed.error }, 400);

  try {
    const rows = await readOpportunityEvidence(parsed.value);
    const body = buildOpportunityResponse(parsed.value, rows);
    const noRecommendation = !body.recommendation && parsed.value.evidence_tier !== 'all';
    return c.json(body, !body.availability.healthy || rows.length === 0 || noRecommendation ? 409 : 200);
  } catch (error) {
    console.error('Opportunity contract query failed:', error);
    return c.json({
      error: 'opportunity_source_unavailable',
      reason: 'The immutable opportunity evidence source could not be read.',
      contract_version: 'opportunity-contract/v1',
    }, 503);
  }
});

export default router;
