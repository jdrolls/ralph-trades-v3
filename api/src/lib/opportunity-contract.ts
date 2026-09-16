import { createHash } from 'node:crypto';

export const OPPORTUNITY_CONTRACT_VERSION = 'opportunity-contract/v1' as const;
// Keep v1: this is the immutable economic model/cost identity fence. Objective
// selection is explicitly carried in the response and its semantics changed
// without changing the underlying net-cash evidence contract.
export const OPPORTUNITY_POLICY_VERSION = 'net-received-cash/v1' as const;
export const STRATEGY_SCOPE_VERSION = 'published-strategy-session-sizing/v1' as const;

export const OPPORTUNITY_STAGES = [
  'new_eval_attempt', 'fresh_pa_conditional',
] as const;
export const EVIDENCE_TIERS = ['actionable', 'experimental', 'all'] as const;
export const OPPORTUNITY_OBJECTIVES = ['eval_pass_probability', 'pa_net_received_cash'] as const;
const INTEGRITY_STATUSES = new Set(['valid', 'partial', 'unavailable', 'deferred', 'invalid']);

export type OpportunityStage = (typeof OPPORTUNITY_STAGES)[number];
export type EvidenceTier = (typeof EVIDENCE_TIERS)[number];
export type OpportunityObjective = (typeof OPPORTUNITY_OBJECTIVES)[number];

export type OpportunityRequest = {
  as_of: string;
  snapshot_id: string;
  snapshot_hash: string;
  ranking_policy_version: typeof OPPORTUNITY_POLICY_VERSION;
  strategy_scope_version: typeof STRATEGY_SCOPE_VERSION;
  strategy_scope_fingerprint: string;
  firm: string;
  product: string;
  plan: string;
  account_size: number;
  stage: OpportunityStage;
  currency: string;
  horizon_days: number;
  model_version: string;
  cost_model_version: string;
  fill_model_version: string;
  rule_version: string;
  evidence_tier: EvidenceTier;
  objective?: OpportunityObjective;
  max_data_age_days: number;
  portfolio_snapshot_id: string | null;
  limit: number;
  offset: number;
  cursor_result_set_hash?: string | null;
};

export type OpportunityEvidenceRow = Record<string, unknown> & {
  evaluation_id: number | string;
  evaluation_key: string;
  winner_id: string;
  winner_name?: string | null;
  strategy_type_id?: string | null;
  instrument_id?: string | null;
  parameters?: unknown;
  parameter_hash?: string | null;
  best_session?: string | null;
  winner_mode?: string | null;
  winner_created_at?: string | Date | null;
  edge_status?: string | null;
  edge_gate_version?: string | null;
  edge_oos_start?: string | Date | null;
  edge_oos_end?: string | Date | null;
  oos_trade_count?: number | string | null;
  oos_expectancy?: number | string | null;
  oos_ci_low?: number | string | null;
  max_drawdown?: number | string | null;
  firm: string;
  product: string;
  plan: string;
  stage: string;
  account_size: number | string;
  horizon_days: number | string;
  currency: string;
  model_version: string;
  cost_model_version: string;
  fill_model_version: string;
  rule_version: string;
  source_snapshot_id: string;
  source_snapshot_hash: string;
  source_revision: string;
  data_start_at?: string | Date | null;
  data_end_at?: string | Date | null;
  data_as_of: string | Date;
  evaluated_at: string | Date;
  available_at: string | Date;
  gross_cash_received?: number | string | null;
  trader_cash_received?: number | string | null;
  account_withdrawal_debits?: number | string | null;
  evaluation_fees?: number | string | null;
  activation_fees?: number | string | null;
  renewal_fees?: number | string | null;
  payout_fees?: number | string | null;
  transaction_fees?: number | string | null;
  total_fees?: number | string | null;
  net_received_cash?: number | string | null;
  expected_purchase_outlay?: number | string | null;
  uncertainty_method?: string | null;
  effective_sample_size?: number | string | null;
  sample_count?: number | string | null;
  censored_count?: number | string | null;
  net_cash_stddev?: number | string | null;
  net_cash_p05?: number | string | null;
  net_cash_p50?: number | string | null;
  net_cash_p95?: number | string | null;
  integrity_status: string;
  integrity_reasons?: unknown;
  source_completeness?: number | string | null;
  lifecycle_result?: unknown;
  provenance?: unknown;
  recent_computed_at?: string | Date | null;
  recent_data_days?: number | string | null;
  recent_net_profit?: number | string | null;
  recent_total_trades?: number | string | null;
  similar_outcome_groups?: number | string | null;
  similar_failure_groups?: number | string | null;
  archetype_key?: string | null;
  key_schema_version?: string | null;
  execution_fingerprint?: string | null;
  fingerprint_schema_version?: string | null;
  certificate_status?: string | null;
  certificate_lifecycle?: string | null;
  certificate_event_type?: string | null;
  certificate_created_at?: string | Date | null;
  duplicate_evidence_count?: number | string | null;
  target_strategy_type_id?: string | null;
  target_instrument_id?: string | null;
  target_contract_scale?: string | null;
  target_bracket_band?: string | null;
  target_lifecycle_status?: string | null;
};

function finite(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null;
  const result = Number(value);
  return Number.isFinite(result) ? result : null;
}

function iso(value: unknown): string | null {
  if (value === null || value === undefined || value === '') return null;
  const result = new Date(value as string | number | Date);
  return Number.isFinite(result.getTime()) ? result.toISOString() : null;
}

function object(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((entry): entry is string => typeof entry === 'string') : [];
}

function numbers(value: unknown): number[] {
  return Array.isArray(value)
    ? value.map(finite).filter((entry): entry is number => entry !== null)
    : [];
}

function percentile(values: number[], fraction: number): number | null {
  if (!values.length) return null;
  const sorted = [...values].sort((left, right) => left - right);
  const position = (sorted.length - 1) * fraction;
  const lower = Math.floor(position);
  const upper = Math.min(lower + 1, sorted.length - 1);
  return sorted[lower] + (sorted[upper] - sorted[lower]) * (position - lower);
}

function canonicalize(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonicalize);
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value as Record<string, unknown>)
      .sort(([left], [right]) => left.localeCompare(right))
      .map(([key, entry]) => [key, canonicalize(entry)]));
  }
  return value;
}

function sha256(value: unknown): string {
  return createHash('sha256').update(JSON.stringify(canonicalize(value))).digest('hex');
}

function stableFingerprint(row: OpportunityEvidenceRow): string {
  const provenance = object(row.provenance);
  const payload = {
    parameter_hash: row.parameter_hash ?? null,
    session: row.best_session ?? null,
    strategy_contracts: provenance.strategy_contracts ?? null,
    execution_contract: provenance.execution_contract ?? null,
  };
  return `sha256:${sha256(payload)}`;
}

export function computeStrategyScopeFingerprint(rows: OpportunityEvidenceRow[]): string {
  const identities = rows.map((row) => ({
    evaluation_key: row.evaluation_key,
    winner_id: row.winner_id,
  })).sort((left, right) => left.evaluation_key.localeCompare(right.evaluation_key)
    || left.winner_id.localeCompare(right.winner_id));
  return sha256({ scope_version: STRATEGY_SCOPE_VERSION, identities });
}

function executionTargetIdentity(row: OpportunityEvidenceRow) {
  const parameters = object(row.parameters);
  const provenance = object(row.provenance);
  const contractCount = finite(provenance.strategy_contracts);
  const stopTicks = finite(parameters.sl_ticks);
  return {
    strategy_type_id: row.strategy_type_id ?? null,
    instrument_id: row.instrument_id ?? null,
    contract_scale: contractCount === null ? null : contractCount < 1 ? 'micro' : 'standard',
    bracket_band: stopTicks === null ? null : stopTicks <= 16 ? 'tight' : stopTicks <= 40 ? 'mid' : 'wide',
  };
}

function lifecycleNumber(row: OpportunityEvidenceRow, ...keys: string[]): number | null {
  const lifecycle = object(row.lifecycle_result);
  for (const key of keys) {
    const value = finite(lifecycle[key]);
    if (value !== null) return value;
  }
  return null;
}

function objectiveFor(request: OpportunityRequest): OpportunityObjective {
  return request.objective ?? (request.stage === 'new_eval_attempt'
    ? 'eval_pass_probability' : 'pa_net_received_cash');
}

function objectiveValue(row: OpportunityEvidenceRow, objective: OpportunityObjective): number | null {
  if (objective === 'pa_net_received_cash') return finite(row.net_received_cash);
  return lifecycleNumber(row, 'pass_probability', 'pass_rate', 'total_pass_probability');
}

function drawdownValue(row: OpportunityEvidenceRow): number | null {
  return finite(row.max_drawdown) ?? lifecycleNumber(row, 'max_drawdown', 'drawdown', 'max_loss');
}

function subtractUtcDays(value: string | null, days: number): string | null {
  if (!value || !Number.isFinite(days) || days < 1) return null;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return null;
  date.setUTCDate(date.getUTCDate() - Math.max(0, Math.trunc(days) - 1));
  return date.toISOString();
}

function rowIdentityMatches(request: OpportunityRequest, row: OpportunityEvidenceRow): boolean {
  return row.firm === request.firm
    && row.product === request.product
    && row.plan === request.plan
    && row.stage === request.stage
    && Number(row.account_size) === request.account_size
    && Number(row.horizon_days) === request.horizon_days
    && row.currency === request.currency
    && row.model_version === request.model_version
    && row.cost_model_version === request.cost_model_version
    && row.fill_model_version === request.fill_model_version
    && row.rule_version === request.rule_version
    && row.source_snapshot_id === request.snapshot_id
    && row.source_snapshot_hash === request.snapshot_hash;
}

export function buildOpportunityResponse(
  request: OpportunityRequest,
  rawRows: OpportunityEvidenceRow[],
  computedAt = new Date(),
) {
  const asOfMs = new Date(request.as_of).getTime();
  const dataAgeLimitMs = request.max_data_age_days * 86_400_000;
  const actualScopeFingerprint = computeStrategyScopeFingerprint(rawRows);
  const scopeMatches = actualScopeFingerprint === request.strategy_scope_fingerprint;
  const objective = objectiveFor(request);

  const mapped = rawRows.map((row) => {
    const reasons = [...strings(row.integrity_reasons)];
    const identityValid = rowIdentityMatches(request, row);
    if (!identityValid) reasons.push('incompatible_request_identity');
    if ((finite(row.duplicate_evidence_count) ?? 0) > 1) {
      reasons.push('duplicate_evidence_resolved_latest');
    }

    const dataEnd = iso(row.data_end_at);
    const dataEndMs = dataEnd ? new Date(dataEnd).getTime() : Number.NaN;
    const dataAsOf = iso(row.data_as_of);
    const evaluatedAt = iso(row.evaluated_at);
    const availableAt = iso(row.available_at);
    const winnerCreatedAt = iso(row.winner_created_at);
    const invalidCoreTime = !dataAsOf || !evaluatedAt || !availableAt;
    const futureCoreTime = [dataAsOf, evaluatedAt, availableAt, winnerCreatedAt]
      .some((value) => value !== null && new Date(value).getTime() > asOfMs);
    const futureData = Number.isFinite(dataEndMs) && dataEndMs > asOfMs;
    const stale = !Number.isFinite(dataEndMs) || asOfMs - dataEndMs > dataAgeLimitMs;
    if (!dataEnd) reasons.push('missing_data_cutoff');
    else if (futureData) reasons.push('future_data_cutoff');
    else if (stale) reasons.push('stale_market_data');
    if (invalidCoreTime) reasons.push('invalid_evidence_timestamp');
    if (futureCoreTime) reasons.push('evidence_not_known_as_of');
    if (!scopeMatches) reasons.push('strategy_scope_fingerprint_mismatch');

    const cash = {
      gross_received: finite(row.gross_cash_received),
      trader_received: finite(row.trader_cash_received),
      account_withdrawal_debits: finite(row.account_withdrawal_debits),
      fees: {
        evaluation: finite(row.evaluation_fees),
        activation: finite(row.activation_fees),
        renewal: finite(row.renewal_fees),
        payout: finite(row.payout_fees),
        transaction: finite(row.transaction_fees),
        total: finite(row.total_fees),
      },
      net_received: finite(row.net_received_cash),
      expected_purchase_outlay: finite(row.expected_purchase_outlay),
    };
    const missingCore = [
      cash.trader_received, cash.account_withdrawal_debits, cash.fees.total,
      cash.net_received, finite(row.sample_count),
    ].some((value) => value === null);
    if (missingCore) reasons.push('missing_core_economic_evidence');

    const integrityStatus = row.integrity_status;
    const integrityValid = identityValid
      && (integrityStatus === 'valid' || integrityStatus === 'partial')
      && !missingCore && !futureData && !invalidCoreTime && !futureCoreTime
      && scopeMatches;
    if (!['valid', 'partial'].includes(integrityStatus)) {
      reasons.push(INTEGRITY_STATUSES.has(integrityStatus)
        ? `integrity_${integrityStatus}` : 'integrity_unknown');
    }

    const targetIdentity = executionTargetIdentity(row);
    const certificateKnownAt = iso(row.certificate_created_at);
    const certificateKnownAsOf = certificateKnownAt !== null
      && new Date(certificateKnownAt).getTime() <= asOfMs;
    const exactTarget = row.target_strategy_type_id === targetIdentity.strategy_type_id
      && row.target_instrument_id === targetIdentity.instrument_id
      && row.target_contract_scale === targetIdentity.contract_scale
      && row.target_bracket_band === targetIdentity.bracket_band;
    const exactProof = row.key_schema_version === 'archetype-key/v1'
      && row.fingerprint_schema_version === 'execution-fingerprint/v1'
      && exactTarget
      && row.target_lifecycle_status === 'certified'
      && certificateKnownAsOf
      && row.certificate_status === 'archetype_verified'
      && row.certificate_lifecycle === 'certified'
      && /^sha256:[a-f0-9]{64}$/.test(row.execution_fingerprint ?? '');
    if (!exactProof) {
      reasons.push(row.certificate_created_at && !certificateKnownAsOf
        ? 'execution_proof_not_known_as_of'
        : row.certificate_lifecycle === 'superseded'
        ? 'execution_certificate_superseded'
        : 'execution_proof_unavailable');
    }
    if (row.edge_status === 'edge_rejected' || row.edge_status === 'edge_rejected_final') {
      reasons.push('historical_edge_rejected_visible');
    }

    const lifecycle = object(row.lifecycle_result);
    const provenance = object(row.provenance);
    const firstPayoutProbability = lifecycleNumber(
      row, 'first_payout_probability', 'first_receipt_probability', 'receipt_probability',
    );
    const repeatPayoutProbability = lifecycleNumber(row, 'repeat_payout_probability');
    const timeToFirstCash = numbers(lifecycle.time_to_first_receipt_days);
    const legacyFirstCash = finite(lifecycle.first_receipt_elapsed_days);
    if (!timeToFirstCash.length && legacyFirstCash !== null) timeToFirstCash.push(legacyFirstCash);
    if (firstPayoutProbability === null) reasons.push('first_payout_probability_unavailable');
    if (repeatPayoutProbability === null) reasons.push('repeat_payout_probability_unavailable');
    if (!timeToFirstCash.length) reasons.push('time_to_first_cash_distribution_unavailable');
    const recentAt = iso(row.recent_computed_at);
    const recentKnownAsOf = recentAt !== null && new Date(recentAt).getTime() <= asOfMs;
    if (recentAt && !recentKnownAsOf) reasons.push('recent_evidence_not_known_as_of');
    const recentCount = finite(row.recent_total_trades);
    const horizonDays = Number(row.horizon_days);
    const purchaseOutlay = cash.expected_purchase_outlay;
    const recentDays = finite(row.recent_data_days);
    const recentNet = recentKnownAsOf ? finite(row.recent_net_profit) : null;
    const normalizedBaseline = cash.net_received !== null && horizonDays > 0
      ? cash.net_received * 30 / horizonDays : null;
    const objectiveResult = objectiveValue(row, objective);
    const objectivePositive = objectiveResult !== null && objectiveResult > 0;
    // #1942 explicitly retires execution certificates, historical assignment
    // and edge verdicts, sample floors, recent-strength thresholds, and age as
    // approval gates. They remain visible in reasons/reason_counts so an aged
    // score cannot be mistaken for current evidence. Technical integrity and
    // a positive account objective are the recommendation gate.
    const recommendationEligible = integrityValid && objectivePositive;
    const uniqueReasons = [...new Set(reasons)].sort();

    return {
      winner_id: row.winner_id,
      evaluation_key: row.evaluation_key,
      rank: null as number | null,
      recommendation_eligible: recommendationEligible,
      objective: {
        name: objective,
        value: objectiveResult,
        positive: objectivePositive,
        tie_breakers: objective === 'eval_pass_probability'
          ? ['net_received_cash', 'max_drawdown', 'winner_id']
          : ['survival_probability', 'failure_probability', 'max_drawdown', 'winner_id'],
      },
      readiness: exactProof ? 'execution_verified' : 'research_only',
      reasons: uniqueReasons,
      identity: {
        winner_name: row.winner_name ?? null,
        strategy_type: row.strategy_type_id ?? null,
        instrument: row.instrument_id ?? null,
        parameter_hash: row.parameter_hash ?? null,
        parameters: row.parameters ?? null,
        session: row.best_session ?? null,
        strategy_session_sizing_fingerprint: stableFingerprint(row),
        scope_version: STRATEGY_SCOPE_VERSION,
      },
      economics: {
        ...cash,
        ...(row.stage === 'new_eval_attempt' ? {
          evaluation: {
            pass_probability: lifecycleNumber(row, 'pass_rate'),
            mean_days_to_pass_conditional: (lifecycleNumber(row, 'pass_count') ?? 0) > 0
              ? lifecycleNumber(row, 'avg_days_to_pass') : null,
            failed_count: lifecycleNumber(row, 'fail_count'),
            expired_count: lifecycleNumber(row, 'expired_count'),
            economic_context: provenance.economic_context ?? null,
            fee_context: provenance.fee_context ?? null,
            mean_sunk_costs: lifecycleNumber(row, 'mean_sunk_prop_costs'),
            cash_is_post_activation_receipts: true,
          },
        } : {}),
        first_payout_probability: firstPayoutProbability,
        repeat_payout_probability: repeatPayoutProbability,
        survival_probability: lifecycleNumber(row, 'survival_rate', 'survival_rate_90d'),
        failure_probability: lifecycleNumber(row, 'failure_probability'),
        max_drawdown: drawdownValue(row),
        mean_payout_count: lifecycleNumber(row, 'mean_payout_count'),
        time_to_first_cash_days: percentile(timeToFirstCash, 0.5),
        time_to_first_cash_distribution: {
          values_days: timeToFirstCash,
          p05: percentile(timeToFirstCash, 0.05),
          p50: percentile(timeToFirstCash, 0.5),
          p95: percentile(timeToFirstCash, 0.95),
          observation_unit: lifecycle.observation_unit ?? null,
          reason: timeToFirstCash.length ? null : 'time_to_first_cash_distribution_unavailable',
        },
        horizon_days: horizonDays,
        currency: row.currency,
      },
      efficiency: {
        net_cash_per_purchase_dollar: cash.net_received !== null
          && purchaseOutlay !== null && purchaseOutlay > 0
          ? cash.net_received / purchaseOutlay : null,
        purchase_dollar_denominator: purchaseOutlay,
        capital_efficiency_reason: purchaseOutlay !== null && purchaseOutlay > 0
          ? null : 'positive_purchase_outlay_unavailable',
        net_cash_per_horizon_day: cash.net_received !== null && horizonDays > 0
          ? cash.net_received / horizonDays : null,
        horizon_day_denominator: horizonDays > 0 ? horizonDays : null,
      },
      uncertainty: {
        method: row.uncertainty_method ?? null,
        sample_count: finite(row.sample_count),
        effective_sample_size: finite(row.effective_sample_size),
        censored_count: finite(row.censored_count),
        standard_deviation: finite(row.net_cash_stddev),
        p05: finite(row.net_cash_p05),
        p50: finite(row.net_cash_p50),
        p95: finite(row.net_cash_p95),
      },
      recent_30d_evidence: {
        window_days: recentDays,
        window_start: recentKnownAsOf && recentDays !== null ? subtractUtcDays(dataEnd, recentDays) : null,
        window_end: recentKnownAsOf ? dataEnd : null,
        observed_at: recentKnownAsOf ? recentAt : null,
        outcome_count: recentKnownAsOf ? recentCount : null,
        net_result: recentNet,
        normalized_baseline_net_result: normalizedBaseline,
        degradation_vs_baseline: recentNet !== null && normalizedBaseline !== null
          ? recentNet - normalizedBaseline : null,
        reason: recentKnownAsOf && recentCount !== null ? null : 'recent_30d_evidence_unavailable',
      },
      comparable_evidence: {
        mapping_version: 'economic-similarity/coarse-strategy-instrument-session-v1',
        independent_outcome_groups: finite(row.similar_outcome_groups),
        failure_groups: finite(row.similar_failure_groups),
        dependence_treatment: 'same trial identity counted once; copied fills are not independent samples',
        shared_market_exposure: true,
        overlapping_observation_window: true,
        economic_adjustment_applied: false,
        limitation: 'parameter distance, sizing, and product-conditioned transfer are unavailable; this is diagnostic only',
      },
      longer_oos_context: {
        trade_count: finite(row.oos_trade_count),
        expectancy: finite(row.oos_expectancy),
        confidence_interval_low: finite(row.oos_ci_low),
        window_start: iso(row.edge_oos_start),
        window_end: iso(row.edge_oos_end),
      },
      integrity: {
        status: integrityStatus,
        hard_valid: integrityValid,
        source_completeness: finite(row.source_completeness),
        reasons: uniqueReasons,
      },
      historical_edge: {
        verdict: row.edge_status ?? null,
        model_version: row.edge_gate_version ?? null,
        window_start: iso(row.edge_oos_start),
        window_end: iso(row.edge_oos_end),
      },
      execution_proof: {
        valid: exactProof,
        type: row.archetype_key ? 'archetype_certificate' : null,
        key: row.archetype_key ?? null,
        fingerprint: row.execution_fingerprint ?? null,
        key_schema_version: row.key_schema_version ?? null,
        fingerprint_schema_version: row.fingerprint_schema_version ?? null,
        status: row.certificate_status ?? null,
        lifecycle: row.certificate_lifecycle ?? null,
        event_type: row.certificate_event_type ?? null,
        known_at: certificateKnownAsOf ? certificateKnownAt : null,
        scope: row.archetype_key ? 'exact published archetype fingerprint' : null,
      },
      exposure: {
        portfolio_snapshot_id: request.portfolio_snapshot_id,
        annotation: null,
        reason: request.portfolio_snapshot_id
          ? 'portfolio_exposure_snapshot_not_joined'
          : 'portfolio_exposure_not_requested',
      },
      provenance: {
        source_revision: row.source_revision,
        data_start: iso(row.data_start_at),
        data_end: dataEnd,
        data_as_of: dataAsOf,
        evaluated_at: evaluatedAt,
        available_at: availableAt,
        model_version: row.model_version,
        cost_model_version: row.cost_model_version,
        fill_model_version: row.fill_model_version,
        rule_version: row.rule_version,
        enrichment_authority: 'diagnostic_current_rows_as_known_by_as_of; excluded from economic ordering',
      },
      links: {
        explorer: `/explorer/${row.winner_id}`,
        economic_evidence: `urn:ralph:winner-economic-evaluation:${row.evaluation_key}`,
        execution_evidence: row.archetype_key && row.execution_fingerprint
          ? `urn:ralph:archetype-certificate:${row.archetype_key}:${row.execution_fingerprint}`
          : null,
      },
    };
  });

  mapped.sort((a, b) => {
    const aObjective = a.objective.value;
    const bObjective = b.objective.value;
    if (aObjective === null && bObjective !== null) return 1;
    if (aObjective !== null && bObjective === null) return -1;
    if (aObjective !== null && bObjective !== null && aObjective !== bObjective) return bObjective - aObjective;
    if (objective === 'eval_pass_probability') {
      const cash = (b.economics.net_received ?? -Infinity) - (a.economics.net_received ?? -Infinity);
      if (cash) return cash;
    } else {
      const survival = (b.economics.survival_probability ?? -Infinity) - (a.economics.survival_probability ?? -Infinity);
      if (survival) return survival;
      const failure = (a.economics.failure_probability ?? Infinity) - (b.economics.failure_probability ?? Infinity);
      if (failure) return failure;
    }
    const drawdown = (a.economics.max_drawdown ?? Infinity) - (b.economics.max_drawdown ?? Infinity);
    if (drawdown) return drawdown;
    return a.winner_id.localeCompare(b.winner_id);
  });
  let rank = 0;
  for (const item of mapped) {
    if (item.integrity.hard_valid) item.rank = ++rank;
  }

  const reasonCounts: Record<string, number> = {};
  for (const item of mapped) {
    for (const reason of item.reasons) reasonCounts[reason] = (reasonCounts[reason] ?? 0) + 1;
  }
  const recommendation = mapped.find((item) => item.recommendation_eligible) ?? null;
  const resultSetHash = sha256(mapped);
  const cursorValid = !request.cursor_result_set_hash
    || request.cursor_result_set_hash === resultSetHash;
  const start = request.offset;
  const items = cursorValid ? mapped.slice(start, start + request.limit) : [];
  const sourceAvailable = rawRows.length > 0;
  const dataCutoffs = mapped.map((row) => row.provenance.data_end).filter((value): value is string => Boolean(value));
  const completenessValues = mapped.map((row) => row.integrity.source_completeness)
    .filter((value): value is number => value !== null);

  return {
    contract_version: OPPORTUNITY_CONTRACT_VERSION,
    ranking_policy_version: OPPORTUNITY_POLICY_VERSION,
    objective,
    request,
    snapshot: {
      id: request.snapshot_id,
      source_snapshot_hash: request.snapshot_hash,
      as_of: request.as_of,
      data_cutoff: dataCutoffs.length ? dataCutoffs.sort()[0] : null,
      computed_at: computedAt.toISOString(),
      persisted: false,
      result_set_hash: resultSetHash,
      strategy_scope_fingerprint: actualScopeFingerprint,
      persistence_note: 'Hash-bound logical ranking over append-only economic evidence; mutable enrichment is diagnostic only.',
    },
    availability: {
      healthy: cursorValid && scopeMatches && sourceAvailable && Boolean(recommendation),
      status: !sourceAvailable ? 'no_compatible_evidence'
        : !cursorValid ? 'snapshot_changed_during_pagination'
        : !scopeMatches ? 'strategy_scope_fingerprint_mismatch'
        : recommendation ? 'objective_ranked' : 'no_eligible_recommendation',
      source_available: sourceAvailable,
      source_completeness: completenessValues.length
        ? Math.min(...completenessValues)
        : null,
      supported_horizons: [...new Set(mapped.map((row) => row.economics.horizon_days))].sort((a, b) => a - b),
      counts: {
        considered: mapped.length,
        integrity_valid: mapped.filter((row) => row.integrity.hard_valid).length,
        actionable: mapped.filter((row) => row.execution_proof.valid && row.integrity.hard_valid).length,
        recommendation_eligible: mapped.filter((row) => row.recommendation_eligible).length,
        excluded: mapped.filter((row) => !row.integrity.hard_valid).length,
      },
      reason_counts: reasonCounts,
      population: {
        scope: 'compatible_published_economic_evaluations',
        complete_within_scope: true,
        complete_inventory: false,
        inventory_note: 'Unavailable inventory rows are reconciled by the #1899 cutover manifest, not fabricated as economic evidence.',
      },
    },
    recommendation: cursorValid && scopeMatches && recommendation ? {
      winner_id: recommendation.winner_id,
      rank: recommendation.rank,
      tier: 'objective_ranked',
      readiness: recommendation.readiness,
      objective: recommendation.objective,
      objective_value: recommendation.objective.value,
      net_received_cash: recommendation.economics.net_received,
    } : null,
    pagination: {
      limit: request.limit,
      offset: start,
      total: mapped.length,
      has_more: cursorValid && start + items.length < mapped.length,
      next_cursor: cursorValid && start + items.length < mapped.length
        ? Buffer.from(JSON.stringify({
          snapshot_id: request.snapshot_id,
          snapshot_hash: request.snapshot_hash,
          as_of: request.as_of,
          strategy_scope_fingerprint: request.strategy_scope_fingerprint,
          result_set_hash: resultSetHash,
          offset: start + items.length,
        })).toString('base64url')
        : null,
    },
    items,
  };
}

export function decodeOpportunityCursor(
  raw: string | undefined,
  identity: Pick<OpportunityRequest, 'snapshot_id' | 'snapshot_hash' | 'as_of' | 'strategy_scope_fingerprint'>,
): { offset: number; resultSetHash: string | null } {
  if (!raw) return { offset: 0, resultSetHash: null };
  try {
    const parsed = JSON.parse(Buffer.from(raw, 'base64url').toString('utf8'));
    if (parsed?.snapshot_id !== identity.snapshot_id
      || parsed?.snapshot_hash !== identity.snapshot_hash
      || parsed?.as_of !== identity.as_of
      || parsed?.strategy_scope_fingerprint !== identity.strategy_scope_fingerprint
      || !/^[a-f0-9]{64}$/.test(parsed?.result_set_hash)
      || !Number.isInteger(parsed?.offset) || parsed.offset < 0) {
      throw new Error('invalid cursor identity');
    }
    return { offset: parsed.offset, resultSetHash: parsed.result_set_hash };
  } catch {
    throw new Error('cursor must be an opaque cursor issued for this snapshot');
  }
}
