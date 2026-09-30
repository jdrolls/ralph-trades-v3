import { describe, expect, test } from 'bun:test';
import {
  buildDecisionBrief,
  buildDiscoveryDecisionEvidence,
  classifyScore,
  evidenceAgeDays,
  regimeState,
  REGIME_TRADE_FLOOR,
  selectFirmCandidate,
  type DecisionSeatRow,
  type DecisionHistory,
  type FirmDecision,
  type WinnerDecisionRow,
} from '../winner-decision-brief';
import { toUtcIso } from '../live-backtest-history';

const now = new Date('2026-07-15T18:00:00Z');
const winner: WinnerDecisionRow = {
  id: 'bdb3d773-5a5f-47b3-a5c9-5a48b588b4ea',
  name: 'Ghost Warrior', strategy_type_id: 'orb', instrument_id: 'NQ.v.0',
  base_timeframe: '1m', winner_mode: 'pa', edge_status: 'edge_validated',
  edge_validated_at: '2026-07-01T12:00:00Z', oos_trade_count: 80,
  oos_expectancy: 12.5, oos_ci_low: 2.1, discovery_data_end: '2026-05-01T00:00:00Z',
  recent_score: 80, recent_score_at: '2026-07-15T11:00:47Z',
  fresh_score: 88.2, fresh_score_at: '2026-07-15T11:00:47Z',
  fresh_data_end: '2026-07-15T00:00:00Z', apex_potential_score: 97.9,
  created_at: '2026-04-01T00:00:00Z',
  sl_floor_status: 'pass',
};
const benchVerified: DecisionSeatRow = {
  id: 321, sim_account_id: 51, account_name: 'Bench-1', role: 'bench',
  is_enabled: true, account_active: true, execution_status: 'execution_verified',
  execution_verified_at: '2026-07-10T00:00:00Z', matched_trades: 12,
  t0_count: 10, t1_count: 2, t2_count: 0, regime_buckets_covered: 2,
  firm: 'apex', account_size: 50000,
  promotion_cap_block_reason: null,
};
const firm: FirmDecision = {
  firm: 'apex', account_size: 50000, compatible: true, available_account_count: 1,
  recommended_account: { sim_account_id: 51, account_name: 'Apex-PA-1', status: 'pa_active' },
  estimated_cost_to_funded: 175,
  diversification_impact: {
    enabled_strategy_count: 1, impact: 'loaded',
    message: '1 active live strategy currently uses apex.',
  },
};
const history = {
  synchronization: 'current' as const, recent_trade_count: 20,
  recent_net_pnl: 500, recent_profit_factor: 1.5, recent_wins: 12, recent_losses: 8,
};

function brief(overrides: {
  winner?: Partial<WinnerDecisionRow>;
  seats?: DecisionSeatRow[];
  history?: Partial<DecisionHistory>;
  firm?: FirmDecision;
  invariantEnforced?: boolean;
} = {}) {
  return buildDecisionBrief({
    winner: { ...winner, ...overrides.winner },
    seats: overrides.seats ?? [benchVerified],
    history: { ...history, ...overrides.history },
    firm: overrides.firm === undefined ? firm : overrides.firm,
    invariantEnforced: overrides.invariantEnforced ?? true,
    now,
  });
}

describe('decision score classification', () => {
  test('normalizes PostgreSQL naive microsecond timestamps as UTC, never host-local', () => {
    expect(toUtcIso('2026-07-15 11:00:47.825833')).toBe('2026-07-15T11:00:47.825Z');
    const result = brief({
      winner: {
        recent_score_at: '2026-07-15 11:00:47.825833',
        fresh_score_at: '2026-07-15 11:00:47.825833',
        created_at: '2026-04-01 13:16:00.123456',
        edge_validated_at: '2026-07-01 12:00:00.000000',
        discovery_data_end: '2026-05-01 00:00:00.000000',
      },
    });
    expect(result.evidence.recent.scored_at).toBe('2026-07-15T11:00:47.825Z');
    expect(result.evidence.fresh.scored_at).toBe('2026-07-15T11:00:47.825Z');
    expect(result.evidence.original.scored_at).toBe('2026-04-01T13:16:00.123Z');
    expect(result.edge.validated_at).toBe('2026-07-01T12:00:00.000Z');
    expect(result.edge.discovery_data_end).toBe('2026-05-01T00:00:00.000Z');
  });

  test('pins all score thresholds and range checks', () => {
    expect(classifyScore(70)).toBe('strong');
    expect(classifyScore(69.9)).toBe('passing');
    expect(classifyScore(50)).toBe('passing');
    expect(classifyScore(49.9)).toBe('degraded');
    expect(classifyScore(30)).toBe('degraded');
    expect(classifyScore(29.9)).toBe('critical');
    expect(classifyScore(0, { tradeCount: 9 })).toBe('insufficient');
    expect(classifyScore(88, { stale: true })).toBe('stale');
    for (const invalid of [-0.01, 100.01, 44815, null, undefined, NaN]) {
      expect(classifyScore(invalid)).toBe('unavailable');
    }
  });
});

describe('pinned discovery evidence projection', () => {
  test('keeps publisher metrics distinct, labeled, and conditional', () => {
    const evidence = buildDiscoveryDecisionEvidence({ publication_id: 'pub-1', payload: {
      contract_version: 'discovery-evidence/v1', publication_id: 'pub-1', as_of: '2026-09-15T00:00:00Z', source: { snapshot_id: 'snap-1', snapshot_hash: 'a'.repeat(64), revision: 'r1' },
      policy: { version: 'fast-pass-recent-strength-risk/v1', validation_status: 'validated', validation_report_hash: 'b'.repeat(64), thresholds: { min_recent_trades: 10, max_source_age_days: 7, max_failure_probability: 0.5, max_drawdown: 1000, min_blocks: 1 } },
      items: [{ winner_id: winner.id, product: {}, execution: {}, economic: {}, research: { recommendation_eligible: true, status: 'qualified', source_age_days: 1, recent: { status: 'observed_positive', window_start: '2026-08-01', window_end: '2026-09-01', strength: 13.355556, net_profit: -5.083333, max_drawdown: 10, trades: 20 }, forward: { pass_probability_5_sessions: 0.42, failure_probability: 0.3, blocks: 1 } } }],
    } }, winner.id);
    expect(evidence?.metrics.recent_strength).toMatchObject({ value: 13.355556, source_path: 'research.recent.strength', window: '2026-08-01 to 2026-09-01' });
    expect(evidence?.metrics.recent_net_profit).toMatchObject({ value: -5.083333, unit: 'USD' });
    expect(evidence?.metrics.eval_pass_probability_5_sessions).toMatchObject({ value: 0.42, window: '5 evaluation sessions' });
    expect(evidence?.conditionality.recommendation_eligible).toBe(false);
    expect(evidence?.policy.validation_status).toBe('validated');
  });
  test('fails closed when publication policy is invalid', () => {
    const evidence = buildDiscoveryDecisionEvidence({ publication_id: 'pub-1', contract_version: 'discovery-evidence/v1', policy: { version: 'wrong', validation_status: 'validated', validation_report_hash: 'b'.repeat(64), thresholds: {} }, items: [{ winner_id: winner.id, research: {}, product: {}, execution: {}, economic: {} }] }, winner.id);
    expect(evidence?.conditionality.recommendation_eligible).toBe(false);
  });
});

describe('server-authoritative firm and promotion selection', () => {
  test('compatible 100K outranks an incompatible preferred 50K row', () => {
    expect(selectFirmCandidate([
      { firm: 'tradeify', account_size: 50000, contract_compatible: false, decision_score: 99 },
      { firm: 'tradeify', account_size: 100000, contract_compatible: true, decision_score: 80 },
    ])).toMatchObject({ account_size: 100000, contract_compatible: true });
  });

  test('no firm score returns null instead of synthesizing a compatible Apex claim', () => {
    expect(selectFirmCandidate([])).toBeNull();
  });

  test('the read snapshot filters accounts by chosen size and calls the canonical cap function', async () => {
    const source = await Bun.file(new URL('../winners.ts', import.meta.url)).text();
    expect(source).toContain('pfa.account_size = ${chosenSize}');
    expect(source).toContain("pfa.status NOT IN ('blown', 'closed', 'inactive')");
    expect(source).toContain("candidate_seat.execution_status = 'execution_verified'");
    expect(source.match(/r\.optimization_mode = w\.winner_mode/g)?.length ?? 0).toBeGreaterThanOrEqual(2);
    expect(source).toContain('promotion_cap_block_reason(ls.id)');
    expect(source).toContain("read only isolation level repeatable read");
    expect(source).toContain('w.fresh_score_at::text AS fresh_score_at');
    expect(source).toContain('wft.computed_at::text AS fresh_computed_at');
    expect(source).toContain('wft.data_start::text AS fresh_data_start');
    expect(source).toContain('wft.data_end::text AS fresh_backtest_end');
  });
});

describe('canonical L0-L3 decision matrix', () => {
  test('L0 discovered winner has winner-level pending L1 and locked deployment', () => {
    const result = brief({ winner: { edge_status: 'discovered' }, seats: [] });
    expect(result.verification.current_level).toBe('L0');
    expect(result.verification.stages[1].status).toBe('pending');
    expect(result.deployment.eligible).toBe(false);
    expect(result.blockers.some((b) => b.code === 'edge_not_validated')).toBe(true);
  });

  test('L1 rejected visibly locks L2 and L3', () => {
    const result = brief({ winner: { edge_status: 'edge_rejected' }, seats: [] });
    expect(result.verification.current_level).toBe('L0');
    expect(result.verification.stages.map((s) => s.status)).toEqual(['passed', 'failed', 'locked', 'locked']);
    expect(result.next_action.kind).toBe('none');
  });

  test('#1473 terminal edge_rejected_final locks L2/L3 exactly like edge_rejected', () => {
    // The regression this pins: comparing against the single 'edge_rejected' literal
    // showed the MOST definitively rejected winners as L1 'pending' with L2/L3 UNLOCKED
    // and a deployment action still offered — on an operator-facing money-path brief.
    const result = brief({ winner: { edge_status: 'edge_rejected_final' }, seats: [] });
    expect(result.verification.current_level).toBe('L0');
    expect(result.verification.stages.map((s) => s.status)).toEqual(['passed', 'failed', 'locked', 'locked']);
    expect(result.next_action.kind).toBe('none');
    expect(result.deployment.eligible).toBe(false);
    const blocker = result.blockers.find((b) => b.code === 'edge_rejected');
    expect(blocker?.severity).toBe('critical');
    expect(blocker?.message).toContain('terminal');
    expect(result.blockers.some((b) => b.code === 'edge_not_validated')).toBe(false);
  });

  test('#1473 appealable edge_rejected says one appeal remains', () => {
    const result = brief({ winner: { edge_status: 'edge_rejected' }, seats: [] });
    const blocker = result.blockers.find((b) => b.code === 'edge_rejected');
    expect(blocker?.message).toContain('One appeal remains');
  });

  test('L1 validated with no seat asks for bench eligibility', () => {
    const result = brief({ seats: [] });
    expect(result.verification.current_level).toBe('L1');
    expect(result.verification.stages[2].detail).toContain('Awaiting bench');
    expect(result.next_action.kind).toBe('view_bench_eligibility');
  });

  test('L2 verification in progress remains per-seat and inspectable', () => {
    const verifying = { ...benchVerified, execution_status: 'verifying', matched_trades: 7 };
    const result = brief({ seats: [verifying] });
    expect(result.verification.current_level).toBe('L1');
    expect(result.verification.stages[2].status).toBe('in_progress');
    expect(result.verification.seats[0]).toMatchObject({ execution_status: 'verifying', matched_trades: 7 });
  });

  test('L2 verified but not live can be server-authoritatively eligible', () => {
    const result = brief();
    expect(result.verification.current_level).toBe('L2');
    expect(result.deployment).toMatchObject({ eligible: true, already_live: false, invariant_enforced: true });
    expect(result.next_action.kind).toBe('review_deployment');
  });

  test('a recommended account unrelated to the verified bench seat fails closed', () => {
    const unrelated = { ...firm!, recommended_account: { ...firm!.recommended_account!, sim_account_id: 999 } };
    const result = brief({ firm: unrelated });
    expect(result.deployment).toMatchObject({ eligible: false, promotion_seat_id: null });
  });

  test('L3 retains separate live and bench seats', () => {
    const live = { ...benchVerified, id: 278, role: 'live', account_name: 'Live-1' };
    const result = brief({ seats: [live, benchVerified] });
    expect(result.verification.current_level).toBe('L3');
    expect(result.verification.seats).toHaveLength(2);
    expect(result.verification.seats.map((s) => s.role).sort()).toEqual(['bench', 'live']);
    expect(result.deployment).toMatchObject({ eligible: false, already_live: true });
    expect(result.next_action.kind).toBe('view_live');
  });

  test('mixed seat statuses are never collapsed into one boolean', () => {
    const failed = { ...benchVerified, id: 322, execution_status: 'exec_failed', fail_reason: 'P&L gap' };
    const result = brief({ seats: [benchVerified, failed] });
    expect(result.verification.stages[2].status).toBe('passed');
    expect(result.verification.seats.map((s) => s.execution_status)).toEqual(['execution_verified', 'exec_failed']);
    expect(result.verification.seats[1].fail_reason).toBe('P&L gap');
  });
});

describe('#1460 stop-loss floor broker-rejection risk', () => {
  test('a failed model floor remains visible as a warning without denying an otherwise eligible deployment review', () => {
    const result = brief({
      winner: { instrument_id: 'GC.v.0', sl_floor_status: 'fail', sl_ticks: 2, min_sl_ticks: 14 },
    });

    const floorWarning = result.blockers.find((blocker) => blocker.code === 'sub_floor');
    expect(floorWarning).toMatchObject({ severity: 'warning' });
    expect(floorWarning?.message).toContain('status=fail: sl_ticks=2 is below the 14-tick floor for GC.v.0');
    expect(floorWarning?.message).toContain('broker stop-through-rejection risk');
    expect(result.deployment.eligible).toBe(true);
    expect(result.next_action.kind).toBe('review_deployment');
  });

  test('an unknown model floor remains visible as a warning without a floor-only denial', () => {
    const result = brief({ winner: { sl_floor_status: 'unknown', sl_ticks: null, min_sl_ticks: null } });

    const floorWarning = result.blockers.find((blocker) => blocker.code === 'sub_floor');
    expect(floorWarning).toMatchObject({ severity: 'warning' });
    expect(floorWarning?.message).toContain('status=unknown');
    expect(floorWarning?.message).toContain('sl_ticks=unknown, floor=unknown');
    expect(result.deployment.eligible).toBe(true);
    expect(result.next_action.kind).toBe('review_deployment');
  });

  test('a non-floor critical blocker still denies deployment when the floor warning is present', () => {
    const result = brief({
      winner: { sl_floor_status: 'fail', sl_ticks: 2, min_sl_ticks: 14 },
      invariantEnforced: false,
    });

    expect(result.blockers.find((blocker) => blocker.code === 'sub_floor')).toMatchObject({ severity: 'warning' });
    expect(result.blockers.find((blocker) => blocker.code === 'promotion_guard_unavailable')).toMatchObject({ severity: 'critical' });
    expect(result.deployment.eligible).toBe(false);
  });

  test('a sub-floor live winner retains its live-strategy navigation', () => {
    const live = { ...benchVerified, id: 278, role: 'live' as const, account_name: 'Live-1' };
    const result = brief({
      winner: { sl_floor_status: 'fail', sl_ticks: 2, min_sl_ticks: 14 },
      seats: [live, benchVerified],
    });

    expect(result.blockers.find((blocker) => blocker.code === 'sub_floor')).toMatchObject({ severity: 'warning' });
    expect(result.deployment).toMatchObject({ eligible: false, already_live: true });
    expect(result.next_action.kind).toBe('view_live');
  });

  test('passed floor does not add a warning or alter otherwise eligible deployment', () => {
    const result = brief({ winner: { sl_floor_status: 'pass' } });

    expect(result.blockers.some((blocker) => blocker.code === 'sub_floor')).toBe(false);
    expect(result.deployment.eligible).toBe(true);
    expect(result.next_action.kind).toBe('review_deployment');
  });

  test.each([undefined, null])('missing floor status %p is treated as an observable unknown-risk warning', (sl_floor_status) => {
    const result = brief({ winner: { sl_floor_status } });

    expect(result.blockers.find((blocker) => blocker.code === 'sub_floor')).toMatchObject({ severity: 'warning' });
    expect(result.deployment.eligible).toBe(true);
    expect(result.next_action.kind).toBe('review_deployment');
  });
});

describe('evidence and fail-closed deployment blockers', () => {
  test('critical recent evidence overrides green pipeline appearance without changing L3', () => {
    const live = { ...benchVerified, role: 'live' };
    const result = brief({
      winner: { recent_score: 0 }, seats: [live, benchVerified],
      history: { recent_trade_count: 260, recent_net_pnl: -7169.79, recent_profit_factor: 0.563, recent_wins: 16, recent_losses: 244 },
    });
    expect(result.verification.current_level).toBe('L3');
    expect(result.evidence.health).toBe('critical');
    expect(result.evidence.warning).toContain('16W / 244L over 260 trades');
    expect(result.next_action.kind).toBe('view_live');
  });

  test('fewer than 10 recent trades is insufficient, never critical', () => {
    const result = brief({ winner: { recent_score: 0 }, history: { recent_trade_count: 9 } });
    expect(result.evidence.recent.classification).toBe('insufficient');
    expect(result.evidence.health).toBe('insufficient');
    expect(result.deployment.eligible).toBe(false);
  });

  test('missing, mismatched, and empty fresh payload states all fail closed', () => {
    for (const synchronization of ['missing', 'mismatched', 'empty'] as const) {
      const result = brief({ history: { synchronization, recent_trade_count: synchronization === 'empty' ? 0 : 20 } });
      expect(result.deployment.eligible).toBe(false);
      expect(result.evidence.synchronization).toBe(synchronization);
    }
  });

  test('stale data reports stale evidence and disables review', () => {
    const result = brief({ winner: { fresh_data_end: '2026-07-01T00:00:00Z' } });
    expect(result.evidence.health).toBe('stale');
    expect(result.evidence.freshness.stale).toBe(true);
    expect(result.blockers.some((b) => b.code === 'stale_current_data')).toBe(true);
    expect(result.deployment.eligible).toBe(false);
  });

  test('incompatible firm, missing account, absent invariant, or absent firm each fail closed', () => {
    const cases = [
      { firm: { ...firm!, compatible: false }, invariantEnforced: true, code: 'firm_incompatible' },
      { firm: { ...firm!, available_account_count: 0, recommended_account: null }, invariantEnforced: true, code: 'no_available_account' },
      { firm, invariantEnforced: false, code: 'promotion_guard_unavailable' },
      { firm: null, invariantEnforced: true, code: 'firm_fit_unavailable' },
    ];
    for (const c of cases) {
      const result = brief({ firm: c.firm as FirmDecision, invariantEnforced: c.invariantEnforced });
      expect(result.deployment.eligible).toBe(false);
      expect(result.blockers.some((b) => b.code === c.code)).toBe(true);
    }
  });

  test('a quarantined-only seat has no contextual action', () => {
    const quarantined = { ...benchVerified, execution_status: 'quarantined' };
    expect(brief({ seats: [quarantined] }).next_action.kind).toBe('none');
  });

  test('canonical promotion cap blocks a verified seat and is exposed verbatim', () => {
    const blocked = { ...benchVerified, promotion_cap_block_reason: 'firm diversity cap reached' };
    const result = brief({ seats: [blocked] });
    expect(result.deployment).toMatchObject({
      eligible: false,
      promotion_seat_id: null,
      promotion_cap_blocker: 'firm diversity cap reached',
    });
    expect(result.verification.seats[0].promotion_cap_block_reason).toBe('firm diversity cap reached');
    expect(result.blockers.some((b) => b.code === 'promotion_cap_blocked')).toBe(true);
  });

  test('one cap-clear verified bench seat is enough when another is blocked', () => {
    const blocked = { ...benchVerified, id: 322, promotion_cap_block_reason: 'firm diversity cap reached' };
    const result = brief({ seats: [blocked, benchVerified] });
    expect(result.deployment).toMatchObject({ eligible: true, promotion_seat_id: 321, promotion_cap_blocker: null });
  });

  test('unbounded optimization-like values are suppressed instead of rendered as scores', () => {
    const result = brief({ winner: { apex_potential_score: 44815 } });
    expect(result.evidence.original).toMatchObject({ value: null, valid: false, classification: 'unavailable' });
    expect(result.blockers[0].code).toBe('invalid_score');
    expect(result.deployment.eligible).toBe(false);
  });

  test('score kinds are explicit and models are declared non-comparable', () => {
    const result = brief();
    expect([result.evidence.recent.kind, result.evidence.fresh.kind, result.evidence.original.kind]).toEqual([
      'recent_proxy_30d', 'fresh_proxy_all_history', 'discovery_apex_simulation',
    ]);
    expect(result.evidence.models_comparable).toBe(false);
    expect(result.evidence).not.toHaveProperty('delta');
  });
});

// ---------------------------------------------------------------------------
// #1343 AC7/AC8 -- dollar-arbitrated regime state and evidence age.
// ---------------------------------------------------------------------------
describe('#1343 regime state (AC7: net dollars over a trade floor, not score bands)', () => {
  test('classifies on dollars, not the score band', () => {
    expect(regimeState(2775, 349)).toBe('working');
    expect(regimeState(-3321, 116)).toBe('not_working');
  });

  test('a thin sample is insufficient, never not_working', () => {
    // A 0.0 score over 4 trades is an absence of evidence. Calling it
    // not_working would kill winners for having had a quiet month.
    expect(regimeState(-50, 4)).toBe('insufficient');
    expect(regimeState(500, 9)).toBe('insufficient');
  });

  test('the 10-trade floor is inclusive, matching the SQL view', () => {
    expect(REGIME_TRADE_FLOOR).toBe(10);
    expect(regimeState(100, 10)).toBe('working');
    expect(regimeState(100, 9)).toBe('insufficient');
  });

  test('breakeven is not working -- net must be strictly positive', () => {
    expect(regimeState(0, 50)).toBe('not_working');
  });

  test('missing dollars are unmeasured, not zero', () => {
    expect(regimeState(null, 50)).toBe('unmeasured');
    expect(regimeState(500, null)).toBe('unmeasured');
    expect(regimeState(undefined, undefined)).toBe('unmeasured');
  });

  test('Cosmic Defender: critical BAND + positive dollars does not hard-block the deploy', () => {
    // recent_score 21.5 lands in the critical band, but the same 30-day window
    // is +$2,775 over 349 trades. Prod kept this winner and was right to.
    const result = brief({
      winner: { recent_score: 21.5 },
      history: { recent_net_pnl: 2775, recent_trade_count: 349 },
    });
    expect(result.evidence.regime.state).toBe('working');
    const codes = result.blockers.map((b) => b.code);
    expect(codes).not.toContain('critical_recent_evidence');
    expect(codes).toContain('recent_band_conflicts_with_dollars');
    expect(result.blockers.find((b) => b.code === 'recent_band_conflicts_with_dollars')?.severity)
      .toBe('warning');
  });

  test('Phantom Hawk: critical band + negative dollars still hard-blocks', () => {
    const result = brief({
      winner: { recent_score: 0 },
      history: { recent_net_pnl: -3321, recent_trade_count: 116 },
    });
    expect(result.evidence.regime.state).toBe('not_working');
    const codes = result.blockers.map((b) => b.code);
    expect(codes).toContain('critical_recent_evidence');
    expect(codes).not.toContain('recent_band_conflicts_with_dollars');
  });

  test('a desynchronized payload cannot claim a regime', () => {
    expect(brief({ history: { synchronization: 'missing' } }).evidence.regime.state)
      .toBe('unmeasured');
    expect(brief({ history: { synchronization: 'mismatched' } }).evidence.regime.state)
      .toBe('unmeasured');
  });
});

describe('#1343 evidence age (AC8: a stale score must not present as a current one)', () => {
  test('reports whole days since the score was stamped', () => {
    expect(evidenceAgeDays('2026-07-15T11:00:47Z', now)).toBe(0);
    expect(evidenceAgeDays('2026-07-14T11:00:47Z', now)).toBe(1);
  });

  test('Omega Widow regression: a 2026-06-06 score reports its 39-day age', () => {
    // The regression this AC exists for -- FindStrategy recommended a winner on
    // a recent_score stamped 2026-06-06 that rendered identically to a same-day
    // score. The age must be present and large.
    const result = brief({ winner: { recent_score_at: '2026-06-06T01:44:02Z' } });
    expect(result.evidence.recent.age_days).toBe(39);
  });

  test('a current score reports a near-zero age, so the two cannot look alike', () => {
    expect(brief().evidence.recent.age_days).toBe(0);
  });

  test('an unusable or absent timestamp yields null, never a fabricated 0', () => {
    expect(evidenceAgeDays(null, now)).toBeNull();
    expect(evidenceAgeDays('not-a-date', now)).toBeNull();
    expect(brief({ winner: { recent_score_at: null } }).evidence.recent.age_days).toBeNull();
  });
});
