import { Hono } from 'hono';
import { sql } from '../db';
import { requireBearerAuth } from '../middleware/auth';
import {
  EVIDENCE_TIERS,
  OPPORTUNITY_CONTRACT_VERSION,
  OPPORTUNITY_POLICY_VERSION,
  OPPORTUNITY_STAGES,
  STRATEGY_SCOPE_VERSION,
  buildOpportunityResponse,
  computeStrategyScopeFingerprint,
  decodeOpportunityCursor,
  type EvidenceTier,
  type OpportunityEvidenceRow,
  type OpportunityRequest,
  type OpportunityStage,
} from '../lib/opportunity-contract';

const router = new Hono();
router.use('/api/opportunities', requireBearerAuth);
router.use('/api/opportunities/*', requireBearerAuth);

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

type OpportunityCatalogRow = {
  firm: string;
  product: string;
  plan: string;
  account_size: number | string;
  stage: OpportunityStage;
  horizon_days: number | string;
  currency: string;
  source_snapshot_id: string;
  source_snapshot_hash: string;
  source_revisions: unknown;
  model_version: string;
  cost_model_version: string;
  fill_model_version: string;
  rule_version: string;
  catalog_as_of: string | Date;
  latest_available_at: string | Date;
  latest_data_as_of: string | Date;
  latest_evaluated_at: string | Date;
  candidate_count: number | string;
  scope_rows: unknown;
};

function catalogArray(value: unknown): unknown[] {
  if (Array.isArray(value)) return value;
  if (typeof value !== 'string') return [];
  try {
    const parsed = JSON.parse(value);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function catalogIso(value: unknown): string | null {
  const date = new Date(value as string | Date);
  return Number.isFinite(date.getTime()) ? date.toISOString() : null;
}

async function readOpportunityCatalog(): Promise<OpportunityCatalogRow[]> {
  return sql.begin('read only isolation level repeatable read', async (tx) => {
    const q = tx as unknown as typeof sql;
    return await q`
      WITH cutoff AS (
        SELECT DATE_TRUNC('milliseconds', CURRENT_TIMESTAMP) AS as_of
      ), catalog_evidence AS (
        SELECT wee.firm, wee.product, wee.plan, wee.account_size,
               wee.stage, wee.horizon_days, wee.currency,
               wee.source_snapshot_id, wee.source_snapshot_hash,
               wee.source_revision, wee.model_version,
               wee.cost_model_version, wee.fill_model_version,
               wee.rule_version, wee.evaluation_key, wee.winner_id,
               wee.available_at, wee.data_as_of, wee.evaluated_at,
               ROW_NUMBER() OVER (
                 PARTITION BY wee.firm, wee.product, wee.plan,
                   wee.account_size, wee.stage, wee.horizon_days,
                   wee.currency, wee.source_snapshot_id,
                   wee.source_snapshot_hash, wee.model_version,
                   wee.cost_model_version, wee.fill_model_version,
                   wee.rule_version, wee.winner_id
                 ORDER BY wee.available_at DESC, wee.evaluated_at DESC, wee.id DESC
               ) AS evidence_ordinal,
               cutoff.as_of AS catalog_as_of
        FROM winner_economic_evaluations wee
        CROSS JOIN cutoff
        JOIN economic_active_model_epoch eme ON eme.id = wee.epoch_id
        JOIN winners w ON w.id = wee.winner_id
        JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
        WHERE wee.available_at <= cutoff.as_of
          AND wee.data_as_of <= cutoff.as_of
          AND eme.effective_at <= cutoff.as_of
          AND eme.data_as_of <= cutoff.as_of
          AND eme.model_version = wee.model_version
          AND eme.cost_model_version = wee.cost_model_version
          AND eme.fill_model_version = wee.fill_model_version
          AND eme.rule_version = wee.rule_version
          AND eme.source_revision = wee.source_revision
          AND eme.source_snapshot_id = wee.source_snapshot_id
          AND eme.source_snapshot_hash = wee.source_snapshot_hash
          AND w.created_at <= cutoff.as_of
      )
      SELECT firm, product, plan, account_size, stage, horizon_days, currency,
             source_snapshot_id, source_snapshot_hash,
             ARRAY_AGG(DISTINCT source_revision ORDER BY source_revision) AS source_revisions,
             model_version, cost_model_version, fill_model_version, rule_version,
             MAX(catalog_as_of) AS catalog_as_of,
             MAX(available_at) AS latest_available_at,
             MAX(data_as_of) AS latest_data_as_of,
             MAX(evaluated_at) AS latest_evaluated_at,
             COUNT(*) AS candidate_count,
             JSONB_AGG(
               JSONB_BUILD_OBJECT('evaluation_key', evaluation_key, 'winner_id', winner_id::text)
               ORDER BY evaluation_key, winner_id
             ) AS scope_rows
      FROM catalog_evidence
      WHERE evidence_ordinal = 1
      GROUP BY firm, product, plan, account_size, stage, horizon_days, currency,
               source_snapshot_id, source_snapshot_hash,
               model_version, cost_model_version, fill_model_version, rule_version
      ORDER BY latest_available_at DESC, latest_data_as_of DESC,
               firm ASC, product ASC, plan ASC, account_size ASC,
               stage ASC, horizon_days ASC, currency ASC,
               source_snapshot_id ASC, source_snapshot_hash ASC,
               model_version ASC, cost_model_version ASC,
               fill_model_version ASC, rule_version ASC
    ` as unknown as OpportunityCatalogRow[];
  });
}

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

// GET /api/opportunities/catalog
//
// This is a discovery read model, not a second ranking policy. It advertises
// only immutable identities that the canonical endpoint can actually accept,
// including the exact strategy-scope fingerprint needed for the request.
router.get('/api/opportunities/catalog', async (c) => {
  try {
    const rows = await readOpportunityCatalog();
    const options = rows
      .filter((row) => PRODUCT_IDENTITIES.has(
        `${row.firm}|${row.product}|${row.plan}|${Number(row.account_size)}`,
      ))
      .map((row) => {
        const scopeRows = catalogArray(row.scope_rows)
          .filter((entry): entry is { evaluation_key: string; winner_id: string } => (
            Boolean(entry)
            && typeof entry === 'object'
            && typeof (entry as Record<string, unknown>).evaluation_key === 'string'
            && typeof (entry as Record<string, unknown>).winner_id === 'string'
          ));
        const candidateCount = Number(row.candidate_count);
        if (!Number.isSafeInteger(candidateCount) || candidateCount < 1
          || scopeRows.length !== candidateCount) {
          throw new Error('Opportunity catalog scope rows are malformed or incomplete.');
        }
        const scopeFingerprint = computeStrategyScopeFingerprint(scopeRows as OpportunityEvidenceRow[]);
        const asOf = catalogIso(row.catalog_as_of);
        if (!asOf) throw new Error('Opportunity catalog cutoff is invalid.');
        const option = {
          firm: row.firm,
          product: row.product,
          plan: row.plan,
          account_size: Number(row.account_size),
          stage: row.stage,
          horizon_days: Number(row.horizon_days),
          currency: row.currency,
          snapshot_id: row.source_snapshot_id,
          snapshot_hash: row.source_snapshot_hash,
          source_revisions: catalogArray(row.source_revisions).filter(
            (revision): revision is string => typeof revision === 'string',
          ),
          model_version: row.model_version,
          cost_model_version: row.cost_model_version,
          fill_model_version: row.fill_model_version,
          rule_version: row.rule_version,
          as_of: asOf,
          strategy_scope_fingerprint: scopeFingerprint,
          candidate_count: candidateCount,
          latest_available_at: catalogIso(row.latest_available_at),
          latest_data_as_of: catalogIso(row.latest_data_as_of),
          latest_evaluated_at: catalogIso(row.latest_evaluated_at),
        };
        const validated = parseOpportunityRequest({
          as_of: option.as_of,
          snapshot_id: option.snapshot_id,
          snapshot_hash: option.snapshot_hash,
          ranking_policy_version: OPPORTUNITY_POLICY_VERSION,
          strategy_scope_version: STRATEGY_SCOPE_VERSION,
          strategy_scope_fingerprint: option.strategy_scope_fingerprint,
          firm: option.firm,
          product: option.product,
          plan: option.plan,
          account_size: String(option.account_size),
          stage: option.stage,
          currency: option.currency,
          horizon_days: String(option.horizon_days),
          model_version: option.model_version,
          cost_model_version: option.cost_model_version,
          fill_model_version: option.fill_model_version,
          rule_version: option.rule_version,
          evidence_tier: 'all',
          max_data_age_days: '7',
          limit: '1',
        }, new Date(asOf));
        if (!validated.ok) throw new Error(`Opportunity catalog identity is invalid: ${validated.error}`);
        return option;
      })
      // Keep the response deterministic even if a driver does not preserve
      // the SQL ORDER BY when returning mocked or cached rows.
      .sort((left, right) => {
        const dateCompare = (a: string | null, b: string | null) =>
          (b ? Date.parse(b) : Number.NEGATIVE_INFINITY)
          - (a ? Date.parse(a) : Number.NEGATIVE_INFINITY);
        return dateCompare(left.latest_available_at, right.latest_available_at)
          || dateCompare(left.latest_data_as_of, right.latest_data_as_of)
          || left.firm.localeCompare(right.firm)
          || left.product.localeCompare(right.product)
          || left.plan.localeCompare(right.plan)
          || left.account_size - right.account_size
          || left.stage.localeCompare(right.stage)
          || left.horizon_days - right.horizon_days
          || left.currency.localeCompare(right.currency)
          || left.snapshot_id.localeCompare(right.snapshot_id)
          || left.snapshot_hash.localeCompare(right.snapshot_hash)
          || left.model_version.localeCompare(right.model_version)
          || left.cost_model_version.localeCompare(right.cost_model_version)
          || left.fill_model_version.localeCompare(right.fill_model_version)
          || left.rule_version.localeCompare(right.rule_version);
      });
    const status = options.length ? 'available' : 'no_available_identities';
    return c.json({
      contract_version: OPPORTUNITY_CONTRACT_VERSION,
      ranking_policy_version: OPPORTUNITY_POLICY_VERSION,
      strategy_scope_version: STRATEGY_SCOPE_VERSION,
      generated_at: options[0]?.as_of ?? new Date().toISOString(),
      availability: {
        healthy: options.length > 0,
        status,
        source_available: rows.length > 0,
        identity_count: options.length,
      },
      options,
    }, options.length ? 200 : 409);
  } catch (error) {
    console.error('Opportunity catalog query failed:', error);
    return c.json({
      error: 'opportunity_catalog_unavailable',
      reason: 'The immutable opportunity identity source could not be read.',
      contract_version: OPPORTUNITY_CONTRACT_VERSION,
    }, 503);
  }
});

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
