import { Hono } from 'hono';
import { sql } from '../db';
import { requireBearerAuth, requireFindStrategyReadBearerAuth } from '../middleware/auth';
import {
  EVIDENCE_TIERS,
  OPPORTUNITY_CONTRACT_VERSION,
  OPPORTUNITY_POLICY_VERSION,
  OPPORTUNITY_OBJECTIVES,
  OPPORTUNITY_STAGES,
  STRATEGY_SCOPE_VERSION,
  buildOpportunityResponse,
  computeStrategyScopeFingerprint,
  decodeOpportunityCursor,
  type EvidenceTier,
  type OpportunityEvidenceRow,
  type OpportunityRequest,
  type OpportunityStage,
  type OpportunityObjective,
} from '../lib/opportunity-contract';

const router = new Hono();
// The canonical GET below is intentionally the sole exception to the shared
// internal bearer. Hono evaluates this wildcard for the exact base route too,
// so allow only that precise GET to continue to its scoped handler. Every
// other method or subpath remains internal-only.
router.use('/api/opportunities/*', async (c, next) => {
  const pathname = new URL(c.req.url).pathname;
  if (c.req.method === 'GET' && pathname === '/api/opportunities') return next();
  return requireBearerAuth(c, next);
});

const TOKEN = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$/;
const SNAPSHOT_ID = /^(?:[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}|\d+:\d+:(?:\d+(?:,\d+)*)?)$/;
const SHA256 = /^[a-f0-9]{64}$/;
const UTC_ISO = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?Z$/;
const DATE_ONLY_ISO = /^\d{4}-\d{2}-\d{2}$/;

const PRODUCT_IDENTITIES = new Set([
  // Evaluation identities are accepted by the contract even when no
  // publication exists yet; the resolver must report that fact explicitly.
  'apex|evaluation|50k-trailing-eod|50000',
  'apex|evaluation|50k-trailing-intraday|50000',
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
  objective_identity?: string;
  economic_context?: string | null;
  platform?: string | null;
  source_completeness?: number | string | null;
  inventory_complete?: boolean | null;
  declared_candidate_count?: number | string | null;
  evaluated_candidate_count?: number | string | null;
  fee_plan?: string | null;
  activation_fee?: string | number | null;
  evaluation_fee?: string | number | null;
  purchase_date?: string | null;
  evaluation_days_remaining?: number | string | null;
  catalog_as_of: string | Date;
  latest_available_at: string | Date;
  publication_available_at?: string | Date | null;
  latest_data_as_of: string | Date;
  latest_evaluated_at: string | Date;
  candidate_count: number | string;
  scope_rows: unknown;
};

const RESOLVER_TOKEN = /^[a-z0-9][a-z0-9._:/-]{0,255}$/;

function resolverBool(value: string | null, name: string): boolean | string {
  if (value === null) return false;
  if (value === 'true') return true;
  if (value === 'false') return false;
  return `${name} must be true or false`;
}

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

function newYorkDate(now = new Date()): string {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit',
  }).formatToParts(now);
  const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
  return `${values.year}-${values.month}-${values.day}`;
}

function validDateOnly(value: string): boolean {
  if (!DATE_ONLY_ISO.test(value)) return false;
  const [year, month, day] = value.split('-').map(Number);
  const date = new Date(Date.UTC(year, month - 1, day));
  return date.getUTCFullYear() === year && date.getUTCMonth() === month - 1 && date.getUTCDate() === day;
}

function calendarAgeDays(purchaseDate: string, today: string): number {
  const start = Date.parse(`${purchaseDate}T00:00:00Z`);
  const end = Date.parse(`${today}T00:00:00Z`);
  return Math.round((end - start) / 86_400_000);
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
               wee.rule_version, CASE WHEN wee.stage = 'new_eval_attempt' THEN wee.objective_identity ELSE NULL END AS objective_identity,
               wee.provenance ->> 'economic_context' AS economic_context,
               wee.provenance ->> 'platform' AS platform,
               (eme.publication_state = 'closed_evaluation') AS inventory_complete,
               eme.declared_candidate_count,
               jsonb_array_length(jsonb_path_query_array(eme.inventory, '$[*] ? (@.status == "evaluated")')) AS evaluated_candidate_count,
               wee.provenance -> 'fee_context' ->> 'fee_plan' AS fee_plan,
               wee.provenance -> 'fee_context' ->> 'activation_fee' AS activation_fee,
               wee.provenance -> 'fee_context' ->> 'evaluation_fee' AS evaluation_fee,
               CASE WHEN wee.stage = 'new_eval_attempt' THEN wee.provenance -> 'fee_context' ->> 'purchase_date' ELSE NULL END AS purchase_date,
               CASE WHEN wee.stage = 'new_eval_attempt' THEN wee.provenance -> 'fee_context' ->> 'evaluation_days_remaining' ELSE NULL END AS evaluation_days_remaining,
               wee.source_completeness, wee.evaluation_key, wee.winner_id,
               wee.available_at, eme.published_at AS publication_available_at, wee.data_as_of, wee.evaluated_at,
               ROW_NUMBER() OVER (
                 PARTITION BY wee.firm, wee.product, wee.plan,
                   wee.account_size, wee.stage, wee.horizon_days,
                   wee.currency, wee.source_snapshot_id,
                   wee.source_snapshot_hash, wee.model_version,
                   wee.cost_model_version, wee.fill_model_version,
                   wee.rule_version, CASE WHEN wee.stage = 'new_eval_attempt' THEN wee.objective_identity ELSE NULL END,
                   wee.provenance ->> 'economic_context', wee.provenance ->> 'platform',
                   wee.provenance -> 'fee_context' ->> 'fee_plan',
                   wee.provenance -> 'fee_context' ->> 'activation_fee',
                   wee.provenance -> 'fee_context' ->> 'evaluation_fee',
                   CASE WHEN wee.stage = 'new_eval_attempt' THEN wee.provenance -> 'fee_context' ->> 'purchase_date' ELSE NULL END,
                   CASE WHEN wee.stage = 'new_eval_attempt' THEN wee.provenance -> 'fee_context' ->> 'evaluation_days_remaining' ELSE NULL END,
                   wee.winner_id
                 ORDER BY wee.available_at DESC, wee.evaluated_at DESC, wee.id DESC
               ) AS evidence_ordinal,
               cutoff.as_of AS catalog_as_of
        FROM winner_economic_evaluations wee
        CROSS JOIN cutoff
        JOIN opportunity_readable_epochs eme ON eme.id = wee.epoch_id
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
             objective_identity, economic_context, platform, inventory_complete,
             fee_plan, activation_fee, evaluation_fee,
             purchase_date, evaluation_days_remaining,
             MAX(declared_candidate_count) AS declared_candidate_count,
             MAX(evaluated_candidate_count) AS evaluated_candidate_count,
             MIN(source_completeness) AS source_completeness,
             MAX(catalog_as_of) AS catalog_as_of,
             MAX(available_at) AS latest_available_at,
             MAX(publication_available_at) AS publication_available_at,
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
               model_version, cost_model_version, fill_model_version, rule_version,
               objective_identity, economic_context, platform, inventory_complete,
               fee_plan, activation_fee, evaluation_fee
               , purchase_date, evaluation_days_remaining
      ORDER BY latest_available_at DESC, latest_data_as_of DESC,
               firm ASC, product ASC, plan ASC, account_size ASC,
               stage ASC, horizon_days ASC, currency ASC,
               source_snapshot_id ASC, source_snapshot_hash ASC,
               model_version ASC, cost_model_version ASC,
               fill_model_version ASC, rule_version ASC
    ` as unknown as OpportunityCatalogRow[];
  });
}

// Resolve the user-facing account description to one immutable catalog pin.
// This is deliberately a read-only discovery layer; the strict endpoint below
// remains the only ranking implementation and the only replay interface.
router.get('/api/opportunities/resolve', async (c) => {
  const query = Object.fromEntries(new URL(c.req.url).searchParams.entries());
  const firm = required(query, 'firm')?.toLowerCase() ?? null;
  const accountSizeRaw = required(query, 'account_size');
  const accountSize = accountSizeRaw && /^\d+$/.test(accountSizeRaw) ? Number(accountSizeRaw) : NaN;
  const stage = required(query, 'stage') ?? 'new_eval_attempt';
  const drawdown = required(query, 'drawdown_type')?.toLowerCase() ?? null;
  const platform = required(query, 'platform')?.toLowerCase() ?? null;
  const feePlan = required(query, 'fee_plan')?.toLowerCase() ?? null;
  const activationFeeRaw = required(query, 'activation_fee') ?? (feePlan === 'no_activation_fee' ? '0' : null);
  const activationFee = activationFeeRaw !== null && /^\d+(?:\.\d+)?$/.test(activationFeeRaw) ? Number(activationFeeRaw) : null;
  const evaluationFeeRaw = required(query, 'evaluation_fee');
  const evaluationFee = evaluationFeeRaw !== null && /^\d+(?:\.\d+)?$/.test(evaluationFeeRaw) ? Number(evaluationFeeRaw) : null;
  const horizonRaw = required(query, 'horizon_days');
  const horizon = horizonRaw && /^\d+$/.test(horizonRaw) ? Number(horizonRaw) : null;
  const purchasedRaw = required(query, 'purchased');
  const untouchedRaw = required(query, 'untouched');
  const purchased = resolverBool(purchasedRaw, 'purchased');
  const untouched = resolverBool(untouchedRaw, 'untouched');
  const requestedEconomicContext = required(query, 'economic_context');
  const purchaseDate = required(query, 'purchase_date');
  if (!firm || !RESOLVER_TOKEN.test(firm)) {
    return c.json({ error: 'invalid_resolution_request', reason: 'firm is required' }, 400);
  }
  if (!Number.isSafeInteger(accountSize) || accountSize < 1) {
    return c.json({ error: 'invalid_resolution_request', reason: 'account_size must be a positive integer' }, 400);
  }
  if (horizonRaw !== null && (horizon === null || !Number.isSafeInteger(horizon) || horizon < 1)) {
    return c.json({ error: 'invalid_resolution_request', reason: 'horizon_days must be a positive integer' }, 400);
  }
  if (typeof purchased === 'string' || typeof untouched === 'string') {
    return c.json({ error: 'invalid_resolution_request', reason: typeof purchased === 'string' ? purchased : untouched }, 400);
  }
  if (!requestedEconomicContext && (purchasedRaw === null || untouchedRaw === null)) {
    return c.json({ error: 'invalid_resolution_request', reason: 'purchased and untouched are required (or provide economic_context)' }, 400);
  }
  if (!requestedEconomicContext && purchased !== untouched) {
    return c.json({ error: 'invalid_resolution_request', reason: 'purchased and untouched must describe one coherent account state' }, 400);
  }
  const economicContext = requestedEconomicContext
    ?? (purchased && untouched ? 'purchased_untouched' : 'new_purchase');
  if (requestedEconomicContext) {
    const expectedFlag = economicContext === 'purchased_untouched';
    if ((purchasedRaw !== null && purchased !== expectedFlag)
      || (untouchedRaw !== null && untouched !== expectedFlag)) {
      return c.json({ error: 'invalid_resolution_request', reason: 'economic_context conflicts with purchased/untouched state' }, 400);
    }
  }
  if (economicContext !== 'new_purchase' && economicContext !== 'purchased_untouched') {
    return c.json({ error: 'invalid_resolution_request', reason: 'economic_context must be new_purchase or purchased_untouched' }, 400);
  }
  let evaluationDaysRemaining: number | null = null;
  if (economicContext === 'purchased_untouched') {
    if (!purchaseDate) {
      return c.json({ error: 'purchase_date_required', reason: 'Provide the purchase date for the untouched evaluation.', purchased, untouched, economic_context: economicContext }, 409);
    }
    if (!validDateOnly(purchaseDate)) {
      return c.json({ error: 'invalid_resolution_request', reason: 'purchase_date must be a valid ISO calendar date (YYYY-MM-DD)' }, 400);
    }
    const today = newYorkDate();
    const age = calendarAgeDays(purchaseDate, today);
    if (age < 0) {
      return c.json({ error: 'invalid_resolution_request', reason: 'purchase_date cannot be in the future' }, 400);
    }
    if (age >= 30) {
      return c.json({ error: 'evaluation_expired', reason: 'The 30-day evaluation window has expired.', purchase_date: purchaseDate, evaluation_days_remaining: 0, purchased, untouched, economic_context: economicContext }, 409);
    }
    evaluationDaysRemaining = 30 - age;
  }
  if (stage !== 'new_eval_attempt') {
    return c.json({ error: 'unsupported_resolution_stage', reason: 'resolver currently supports new evaluation attempts only' }, 409);
  }
  if (drawdown && drawdown !== 'eod' && drawdown !== 'intraday') {
    return c.json({ error: 'invalid_resolution_request', reason: 'drawdown_type must be eod or intraday' }, 400);
  }
  if (drawdown === null) {
    return c.json({ error: 'ambiguous_product_variant', reason: 'Trailing drawdown may be intraday or EOD; choose one variant.', supported_variants: ['eod', 'intraday'], purchased, untouched, economic_context: economicContext }, 409);
  }
  if (!feePlan || !['standard', 'no_activation_fee'].includes(feePlan)) {
    return c.json({ error: 'ambiguous_fee_context', reason: 'Provide the evaluation fee plan.', supported_fee_plans: ['standard', 'no_activation_fee'], purchased, untouched, economic_context: economicContext }, 409);
  }
  if (activationFeeRaw !== null && (activationFee === null || !Number.isFinite(activationFee))) {
    return c.json({ error: 'invalid_resolution_request', reason: 'activation_fee must be a finite nonnegative amount' }, 400);
  }
  if (activationFeeRaw === null || activationFee === null) {
    return c.json({ error: 'fee_context_required', reason: 'Provide the authoritative activation fee for the purchased evaluation.', purchased, untouched, economic_context: economicContext }, 409);
  }
  if (evaluationFeeRaw !== null && (evaluationFee === null || !Number.isFinite(evaluationFee))) {
    return c.json({ error: 'invalid_resolution_request', reason: 'evaluation_fee must be a finite nonnegative amount' }, 400);
  }
  if (feePlan === 'no_activation_fee' && activationFee !== 0) {
    return c.json({ error: 'invalid_resolution_request', reason: 'No Activation Fee requires activation_fee=0' }, 400);
  }
  if (drawdown === 'intraday' && !platform) {
    return c.json({ error: 'ambiguous_product_variant', reason: 'Apex intraday evaluation rules depend on the trading platform; provide platform metadata.', supported_platforms: ['tradovate', 'rithmic', 'wealthcharts'], purchased, untouched, economic_context: economicContext }, 409);
  }
  if (platform && !['tradovate', 'rithmic', 'wealthcharts'].includes(platform)) {
    return c.json({ error: 'unsupported_product', reason: `Unsupported Apex evaluation platform: ${platform}`, supported_platforms: ['tradovate', 'rithmic', 'wealthcharts'], purchased, untouched, economic_context: economicContext }, 409);
  }
  try {
    const rows = await readOpportunityCatalog();
    const supported = rows.filter((row) => row.firm === firm && Number(row.account_size) === accountSize && row.stage === stage);
    const variants = [...new Set(
      [...PRODUCT_IDENTITIES]
        .filter((identity) => identity.startsWith(`${firm}|evaluation|`) && identity.endsWith(`|${accountSize}`))
        .map((identity) => identity.split('|')[2].includes('intraday') ? 'intraday' : 'eod'),
    )].sort();
    if (!variants.length) {
      return c.json({ error: 'unsupported_product', reason: 'No supported evaluation product exists for this firm and account size.', purchased, untouched, economic_context: economicContext }, 409);
    }
    const matching = supported.filter((row) => {
      if (!PRODUCT_IDENTITIES.has(`${row.firm}|${row.product}|${row.plan}|${Number(row.account_size)}`)) return false;
      if (row.stage !== 'new_eval_attempt' || row.product !== 'evaluation') return false;
      if (row.plan !== `${accountSize / 1000}k-trailing-${drawdown}`) return false;
      if (horizon !== null && Number(row.horizon_days) !== horizon) return false;
      if (row.economic_context !== economicContext) return false;
      if (drawdown === 'intraday' && row.platform !== platform) return false;
      if (row.fee_plan !== feePlan || Number(row.activation_fee) !== activationFee) return false;
      if (evaluationFee !== null && Number(row.evaluation_fee) !== evaluationFee) return false;
      if (economicContext === 'purchased_untouched'
        && (row.purchase_date !== purchaseDate || Number(row.evaluation_days_remaining) !== evaluationDaysRemaining)) return false;
      return row.inventory_complete === true && Number(row.source_completeness) >= 1;
    });
    if (!matching.length) {
      return c.json({
        error: 'no_evaluation_publication',
        reason: drawdown
          ? `No completed ${firm} ${accountSize} evaluation publication exists for the ${drawdown} drawdown variant.`
          : 'No completed evaluation publication exists for this account identity.',
        supported_variants: variants,
        publication: { source_available: rows.length > 0, status: 'unavailable' },
        purchased, untouched, economic_context: economicContext,
        ...(purchaseDate ? { purchase_date: purchaseDate, evaluation_days_remaining: evaluationDaysRemaining } : {}),
      }, 409);
    }
    const horizons = [...new Set(matching.map((row) => Number(row.horizon_days)))].sort((a, b) => a - b);
    if (horizon === null && horizons.length > 1) {
      return c.json({ error: 'ambiguous_publication', reason: 'Multiple decision horizons are published; provide horizon_days.', supported_horizons: horizons, purchased, untouched, economic_context: economicContext }, 409);
    }
    matching.sort((a, b) => Date.parse(String(b.publication_available_at ?? b.latest_available_at)) - Date.parse(String(a.publication_available_at ?? a.latest_available_at))
      || a.source_snapshot_id.localeCompare(b.source_snapshot_id));
    const row = matching[0];
    const scopeRows = catalogArray(row.scope_rows).filter((entry): entry is { evaluation_key: string; winner_id: string } => (
      Boolean(entry) && typeof entry === 'object'
      && typeof (entry as Record<string, unknown>).evaluation_key === 'string'
      && typeof (entry as Record<string, unknown>).winner_id === 'string'
    ));
    if (scopeRows.length !== Number(row.candidate_count) || scopeRows.length < 1
      || scopeRows.length !== Number(row.evaluated_candidate_count)) {
      return c.json({ error: 'publication_incomplete', reason: 'The compatible publication scope or inventory coverage is incomplete.', purchased, untouched, economic_context: economicContext }, 409);
    }
    const asOf = catalogIso(row.catalog_as_of);
    if (!asOf) throw new Error('invalid publication cutoff');
    const identity = {
      as_of: asOf, snapshot_id: row.source_snapshot_id, snapshot_hash: row.source_snapshot_hash,
      ranking_policy_version: OPPORTUNITY_POLICY_VERSION, strategy_scope_version: STRATEGY_SCOPE_VERSION,
      strategy_scope_fingerprint: computeStrategyScopeFingerprint(scopeRows as OpportunityEvidenceRow[]),
      firm: row.firm, product: row.product, plan: row.plan, account_size: Number(row.account_size),
      stage: row.stage, currency: row.currency, horizon_days: Number(row.horizon_days),
      model_version: row.model_version, cost_model_version: row.cost_model_version,
      fill_model_version: row.fill_model_version, rule_version: row.rule_version,
      evidence_tier: 'actionable', objective: row.stage === 'new_eval_attempt'
        ? 'eval_pass_probability' as const : 'pa_net_received_cash' as const,
      max_data_age_days: 7, limit: 25,
    };
    const params = new URLSearchParams(Object.entries(identity).map(([key, value]) => [key, String(value)]));
    return c.json({ contract_version: OPPORTUNITY_CONTRACT_VERSION, resolved: true, purchased, untouched, economic_context: economicContext,
      context: { objective: identity.objective,
        // Echo the immutable variant selected from the publication. These are
        // evidence fields, rather than a re-serialization of user input.
        drawdown_type: row.plan.endsWith('-intraday') ? 'intraday' : 'eod',
        platform: row.platform ?? null,
        economic_context: row.economic_context,
        fee_context: { fee_plan: row.fee_plan, activation_fee: Number(row.activation_fee), evaluation_fee: Number(row.evaluation_fee),
          ...(economicContext === 'purchased_untouched' ? { purchase_date: row.purchase_date, evaluation_days_remaining: Number(row.evaluation_days_remaining) } : {}) },
        evaluation_fee_treatment: economicContext === 'purchased_untouched' ? 'sunk_cost_disclosed' : 'included_in_publication' },
      publication: { status: 'available', source_snapshot_id: identity.snapshot_id, source_snapshot_hash: identity.snapshot_hash,
        as_of: identity.as_of, candidate_count: scopeRows.length, complete_within_scope: true, complete_inventory: true,
        declared_candidate_count: Number(row.declared_candidate_count), excluded_candidate_count: Number(row.declared_candidate_count) - scopeRows.length },
      request: identity, canonical_url: `/api/opportunities?${params.toString()}` });
  } catch (error) {
    console.error('Opportunity resolver query failed:', error);
    return c.json({ error: 'opportunity_resolver_unavailable', reason: 'The immutable opportunity identity source could not be read.', contract_version: OPPORTUNITY_CONTRACT_VERSION }, 503);
  }
});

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
  const objectiveRaw = required(query, 'objective');
  const objectiveAliases: Record<string, OpportunityObjective> = {
    eval_pass_probability: 'eval_pass_probability',
    pass_probability: 'eval_pass_probability',
    pa_net_received_cash: 'pa_net_received_cash',
    net_received_cash: 'pa_net_received_cash',
  };
  if (objectiveRaw && !objectiveAliases[objectiveRaw]) {
    return { ok: false, error: `objective must be ${OPPORTUNITY_OBJECTIVES.join(', ')}` };
  }
  const objective = objectiveRaw ? objectiveAliases[objectiveRaw] : undefined;
  if (objective && ((stage === 'new_eval_attempt') !== (objective === 'eval_pass_probability'))) {
    return { ok: false, error: 'objective and lifecycle stage are contradictory' };
  }
  if (!/^[A-Z]{3}$/.test(query.currency)) {
    return { ok: false, error: 'currency must be a three-letter uppercase code' };
  }
  if (query.currency !== 'USD') return { ok: false, error: 'currency USD is the only supported unit' };

  const productIdentity = `${query.firm}|${query.product}|${query.plan}|${accountSize}`;
  if (!PRODUCT_IDENTITIES.has(productIdentity)) {
    return { ok: false, error: 'unsupported or contradictory firm/product/plan/account_size identity' };
  }
  if ((query.product === 'evaluation') !== (stage === 'new_eval_attempt')) {
    return { ok: false, error: 'product and lifecycle stage are contradictory' };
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
      objective,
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
        JOIN opportunity_readable_epochs eme ON eme.id = wee.epoch_id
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
             CASE WHEN e.stage = 'new_eval_attempt' THEN e.provenance->'parameters'
                  ELSE w.parameters END AS parameters,
             CASE WHEN e.stage = 'new_eval_attempt' THEN e.provenance->>'parameter_hash'
                  ELSE r.parameter_hash END AS parameter_hash,
             CASE WHEN e.stage = 'new_eval_attempt' THEN e.provenance->>'evaluated_session'
                  ELSE w.best_session END AS best_session, w.winner_mode,
             w.created_at AT TIME ZONE 'UTC' AS winner_created_at,
             w.edge_status, w.edge_gate_version,
             w.edge_oos_start, w.edge_oos_end, w.oos_trade_count,
             w.oos_expectancy, w.oos_ci_low, r.max_drawdown,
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
          economic_context: row.economic_context ?? null,
          platform: row.platform ?? null,
          fee_plan: row.fee_plan ?? null,
          activation_fee: row.activation_fee == null ? null : Number(row.activation_fee),
          evaluation_fee: row.evaluation_fee == null ? null : Number(row.evaluation_fee),
          source_completeness: row.source_completeness == null ? null : Number(row.source_completeness),
          inventory_complete: row.inventory_complete === true,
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

router.get('/api/opportunities', requireFindStrategyReadBearerAuth, async (c) => {
  const query = Object.fromEntries(new URL(c.req.url).searchParams.entries());
  const parsed = parseOpportunityRequest(query);
  if (!parsed.ok) return c.json({ error: 'invalid_opportunity_request', reason: parsed.error }, 400);

  try {
    const rows = await readOpportunityEvidence(parsed.value);
    const body = buildOpportunityResponse(parsed.value, rows);
    const noRecommendation = !body.recommendation;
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
