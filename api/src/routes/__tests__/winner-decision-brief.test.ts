import { describe, expect, test } from 'bun:test';
import {
  buildDecisionBrief,
  classifyScore,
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
    expect(source.match(/r\.optimization_mode = w\.winner_mode/g)).toHaveLength(2);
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
