import { describe, expect, test } from 'bun:test';
import {
  OPPORTUNITY_CONTRACT_VERSION,
  buildOpportunityResponse,
  computeStrategyScopeFingerprint,
  decodeOpportunityCursor,
  type OpportunityEvidenceRow,
  type OpportunityRequest,
} from './opportunity-contract';

const fixture = await Bun.file(new URL('../../../fixtures/opportunity-contract-v1.json', import.meta.url)).json();
const request = fixture.request as OpportunityRequest;
const rows = fixture.rows as OpportunityEvidenceRow[];

function requestFor(input: OpportunityEvidenceRow[]): OpportunityRequest {
  return { ...request, strategy_scope_fingerprint: computeStrategyScopeFingerprint(input) };
}

describe('canonical net-received-cash opportunity evaluator', () => {
  test('matches the cross-consumer golden ordering and identity', () => {
    const result = buildOpportunityResponse(request, rows, new Date(request.as_of));
    expect(result.contract_version).toBe(OPPORTUNITY_CONTRACT_VERSION);
    expect(result.ranking_policy_version).toBe(request.ranking_policy_version);
    expect(result.snapshot).toMatchObject({
      id: request.snapshot_id,
      source_snapshot_hash: request.snapshot_hash,
      as_of: request.as_of,
      persisted: false,
    });
    expect(result.items.map((item) => item.winner_id)).toEqual(fixture.expected.ordered_winner_ids);
    expect(result.items.map((item) => item.rank)).toEqual(fixture.expected.ranks);
    expect(result.recommendation?.winner_id).toBe(fixture.expected.recommendation_winner_id);
  });

  test('does not multiply unconditional cash by survival or concentration', () => {
    const result = buildOpportunityResponse(request, rows, new Date(request.as_of));
    expect(result.items[0].economics.survival_probability).toBe(0.4);
    expect(result.items[1].economics.survival_probability).toBe(1);
    expect(result.items[0].economics.net_received).toBe(1500);
    expect(result.items[0].rank).toBe(1);
  });

  test('keeps negative and uncertain evidence visible without making it actionable', () => {
    const result = buildOpportunityResponse(request, rows, new Date(request.as_of));
    const negative = result.items[2];
    expect(negative.economics.net_received).toBe(-100);
    expect(negative.recommendation_eligible).toBe(false);
    expect(negative.reasons).toEqual(expect.arrayContaining(fixture.expected.negative_reason_codes));
    expect(negative.recent_30d_evidence).toMatchObject({
      outcome_count: null,
      net_result: null,
      reason: 'recent_30d_evidence_unavailable',
    });
  });

  test('reports an exact recent window and degradation against the horizon baseline', () => {
    const result = buildOpportunityResponse(request, rows, new Date(request.as_of));
    const recent = result.items[0].recent_30d_evidence;
    expect(recent).toMatchObject({
      window_end: new Date(rows[0].data_end_at as string).toISOString(),
      normalized_baseline_net_result: 500,
    });
    expect(recent.window_start).toBeTruthy();
    expect(recent.degradation_vs_baseline).toBe(recent.net_result === null ? null : recent.net_result - 500);
  });

  test('keeps fees and withdrawal debits decomposed without subtracting them again', () => {
    const result = buildOpportunityResponse(request, rows, new Date(request.as_of));
    expect(result.items[0].economics).toMatchObject({
      trader_received: 1675,
      account_withdrawal_debits: 1700,
      fees: { payout: 175, total: 175 },
      net_received: 1500,
    });
    expect((rows[0].lifecycle_result as Record<string, unknown>).failed_after_receipt).toBe(true);
    expect(result.items[0].efficiency).toMatchObject({
      net_cash_per_purchase_dollar: null,
      purchase_dollar_denominator: 0,
      capital_efficiency_reason: 'positive_purchase_outlay_unavailable',
      net_cash_per_horizon_day: 1500 / 90,
      horizon_day_denominator: 90,
    });
  });

  test('rejects mixed stage/version identity from actionable ranks', () => {
    const mixed = structuredClone(rows[0]);
    mixed.stage = 'new_eval_attempt';
    const result = buildOpportunityResponse(request, [mixed], new Date(request.as_of));
    expect(result.recommendation).toBeNull();
    expect(result.items[0].integrity.hard_valid).toBe(false);
    expect(result.items[0].reasons).toContain('incompatible_request_identity');
  });

  test('same snapshot cursor is stable and cannot cross snapshots', () => {
    const paged = buildOpportunityResponse({ ...request, limit: 1 }, rows, new Date(request.as_of));
    expect(paged.pagination.has_more).toBe(true);
    expect(decodeOpportunityCursor(paged.pagination.next_cursor!, request)).toMatchObject({ offset: 1 });
    expect(() => decodeOpportunityCursor(paged.pagination.next_cursor!, {
      ...request, snapshot_id: 'different',
    })).toThrow();
  });

  test('rejects a changed result set while continuing pagination', () => {
    const first = buildOpportunityResponse({ ...request, limit: 1 }, rows, new Date(request.as_of));
    const cursor = decodeOpportunityCursor(first.pagination.next_cursor!, request);
    const changed = structuredClone(rows);
    changed[0].net_received_cash = 1600;
    const continued = buildOpportunityResponse({
      ...request,
      limit: 1,
      offset: cursor.offset,
      cursor_result_set_hash: cursor.resultSetHash,
    }, changed, new Date(request.as_of));
    expect(continued.availability).toMatchObject({
      healthy: false,
      status: 'snapshot_changed_during_pagination',
    });
    expect(continued.items).toEqual([]);
    expect(continued.recommendation).toBeNull();
  });

  test('future market data and mismatched strategy scope fail closed', () => {
    const future = structuredClone(rows);
    future[0].data_end_at = '2026-09-15T00:00:00Z';
    const futureResult = buildOpportunityResponse(request, future, new Date(request.as_of));
    expect(futureResult.items[0].reasons).toContain('future_data_cutoff');
    expect(futureResult.items[0].integrity.hard_valid).toBe(false);

    const mismatch = buildOpportunityResponse({
      ...request,
      strategy_scope_fingerprint: '0'.repeat(64),
    }, rows, new Date(request.as_of));
    expect(mismatch.availability.status).toBe('strategy_scope_fingerprint_mismatch');
    expect(mismatch.recommendation).toBeNull();
    expect(mismatch.items.every((item) => !item.integrity.hard_valid)).toBe(true);
  });

  test('legacy or wrong-scope execution evidence remains diagnostic', () => {
    const legacy = structuredClone(rows[0]);
    legacy.fingerprint_schema_version = 'execution-fingerprint/legacy-v0';
    const wrongTarget = structuredClone(rows[1]);
    wrongTarget.target_bracket_band = 'wide';
    const scopedRequest = {
      ...request,
      strategy_scope_fingerprint: computeStrategyScopeFingerprint([legacy, wrongTarget]),
    };
    const result = buildOpportunityResponse(scopedRequest, [legacy, wrongTarget], new Date(request.as_of));
    expect(result.recommendation?.winner_id).toBe(legacy.winner_id);
    expect(result.items.every((item) => !item.execution_proof.valid)).toBe(true);
  });

  test('duplicate history, missing core cash, and exact zero remain distinct', () => {
    const duplicate = structuredClone(rows[0]);
    duplicate.duplicate_evidence_count = 2;
    let result = buildOpportunityResponse(requestFor([duplicate]), [duplicate], new Date(request.as_of));
    expect(result.items[0].reasons).toContain('duplicate_evidence_resolved_latest');
    expect(result.items[0].integrity.hard_valid).toBe(true);

    const missing = structuredClone(rows[0]);
    missing.net_received_cash = null;
    result = buildOpportunityResponse(requestFor([missing]), [missing], new Date(request.as_of));
    expect(result.items[0].reasons).toContain('missing_core_economic_evidence');
    expect(result.items[0].integrity.hard_valid).toBe(false);

    const zero = structuredClone(rows[0]);
    zero.net_received_cash = 0;
    result = buildOpportunityResponse(requestFor([zero]), [zero], new Date(request.as_of));
    expect(result.items[0].economics.net_received).toBe(0);
    expect(result.items[0].integrity.hard_valid).toBe(true);
    expect(result.recommendation).toBeNull();
  });

  test('later-known winners, economics, recent evidence, and certificates cannot leak backward', () => {
    const late = structuredClone(rows[0]);
    late.winner_created_at = '2026-09-15T00:00:00Z';
    late.available_at = '2026-09-15T00:00:00Z';
    late.recent_computed_at = '2026-09-15T00:00:00Z';
    late.certificate_created_at = '2026-09-15T00:00:00Z';
    const result = buildOpportunityResponse(requestFor([late]), [late], new Date(request.as_of));
    expect(result.items[0].reasons).toEqual(expect.arrayContaining([
      'evidence_not_known_as_of',
      'recent_evidence_not_known_as_of',
      'execution_proof_not_known_as_of',
    ]));
    expect(result.items[0].recent_30d_evidence.outcome_count).toBeNull();
    expect(result.items[0].execution_proof.valid).toBe(false);
    expect(result.items[0].integrity.hard_valid).toBe(false);
    expect(result.recommendation).toBeNull();
  });
});


test('evaluation pass evidence and sunk fees remain distinct from received cash', () => {
  const row = { ...rows[0], stage: 'new_eval_attempt',
    lifecycle_result: { pass_rate: 0.5, pass_count: 2, avg_days_to_pass: 8,
      fail_count: 1, expired_count: 1, mean_sunk_prop_costs: 20 },
    provenance: { economic_context: 'purchased_untouched',
      fee_context: { fee_plan: 'standard', evaluation_fee: 20, activation_fee: 99 } },
  } as OpportunityEvidenceRow;
  const result = buildOpportunityResponse({ ...requestFor([row]), stage: 'new_eval_attempt' }, [row]);
  expect(result.items[0].economics.evaluation).toMatchObject({
    pass_probability: 0.5, mean_days_to_pass_conditional: 8,
    mean_sunk_costs: 20, economic_context: 'purchased_untouched',
    cash_is_post_activation_receipts: true,
  });
  expect(result.items[0].economics.net_received).toBe(Number(rows[0].net_received_cash));
  row.lifecycle_result = { pass_rate: 0, pass_count: 0, avg_days_to_pass: 0 };
  expect(buildOpportunityResponse({ ...requestFor([row]), stage: 'new_eval_attempt' }, [row])
    .items[0].economics.evaluation?.mean_days_to_pass_conditional).toBeNull();
});

test('ranks eval accounts by positive pass probability with deterministic economic tie breakers', () => {
  const first = structuredClone(rows[0]);
  const second = structuredClone(rows[1]);
  first.stage = 'new_eval_attempt';
  second.stage = 'new_eval_attempt';
  first.product = 'evaluation'; first.plan = '50k-trailing-eod';
  second.product = 'evaluation'; second.plan = '50k-trailing-eod';
  first.lifecycle_result = { pass_rate: 0.4, max_drawdown: 900 };
  second.lifecycle_result = { pass_rate: 0.8, max_drawdown: 1_500 };
  first.net_received_cash = 9_000;
  second.net_received_cash = 1;
  const evalRequest: OpportunityRequest = { ...requestFor([first, second]), stage: 'new_eval_attempt', product: 'evaluation', plan: '50k-trailing-eod', objective: 'eval_pass_probability' };
  const result = buildOpportunityResponse(evalRequest, [first, second], new Date(request.as_of));
  expect(result.items.map((item) => item.winner_id)).toEqual([second.winner_id, first.winner_id]);
  expect(result.items.every((item) => item.recommendation_eligible)).toBe(true);
});
