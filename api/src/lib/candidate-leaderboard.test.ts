/**
 * Pure-mapper tests for the candidate leaderboard (#772, wave 2/5 of #769).
 *
 * Exercises `toCandidateEntry` against fixture `candidate_leaderboard` rows
 * (#771) — the structured `gates` contract, the execution_verified tri-state
 * (null when never deployed), the stale_session passthrough, and numeric
 * coercion of postgres.js stringified NUMERICs. No database required.
 *
 * Run: `bun test api/src/lib/candidate-leaderboard.test.ts`
 */

import { describe, expect, test } from 'bun:test';
import {
  toCandidateEntry,
  CANDIDATE_SORT_COLUMNS,
  DEFAULT_CANDIDATE_SORT,
  type CandidateLeaderboardRow,
} from './candidate-leaderboard';

// A fully-populated, all-gates-passing deployed candidate. NUMERICs deliberately
// supplied as STRINGS to mirror postgres.js's default NUMERIC/int8 serialization.
const deployedRow: CandidateLeaderboardRow = {
  winner_id: 'w-1',
  firm: 'bulenox',
  winner_name: 'Alpha Monk-1ebd',
  strategy_type_id: 'donchian_long',
  instrument_id: 'CL.v.0',
  winner_mode: 'pa',
  sl_floor_status: 'pass',
  edge_status: 'edge_validated',
  profit_factor: '1.85',
  max_drawdown: '-1200.5',
  best_session: 'RTH',
  session_verdict_kind: 'discovered',
  session_grid_version: 3,
  session_oos_pvalue: '0.012',
  oos_trade_count: '142',
  trades_per_tradeable_day: '2.4',
  news_safe: true,
  news_pct_pnl: '0.03',
  contract_compatible: true,
  eval_score: '88.5',
  pa_score: '91.2',
  account_size: 50000,
  // #780 display metrics — strings mirror postgres.js float8/numeric serialization;
  // scored_at supplied as a Date to mirror postgres.js timestamp deserialization.
  eval_pass_rate: '0.92',
  pa_survival_rate: '0.83',
  eval_avg_days: '4.1',
  pa_avg_cycles: '2.6',
  scored_at: new Date('2026-06-23T14:05:00Z'),
  data_end_timestamp: new Date('2026-06-22T00:00:00Z'),
  ft_graduated_eval_at: '2026-05-22T00:00:00Z',
  ft_graduated_pa_at: '2026-06-01T00:00:00Z',
  ft_forward_score_eval: '0.74',
  ft_forward_score_pa: '0.71',
  ft_sim_trade_count: '40',
  ft_status: 'graduated',
  live_seat_count: 2,
  current_grid_version: 3,
  stale_session: false,
  gate_session: 'passed',
  gate_daily: 'passed',
  gate_forward_test: 'passed',
  gate_execution_verified: 'passed',
  gate_news_safe: 'passed',
  gate_contract_compatible: 'passed',
};

// A never-deployed, never-forward-tested, stale-session candidate.
const undeployedStaleRow: CandidateLeaderboardRow = {
  winner_id: 'w-2',
  firm: 'apex',
  winner_name: null,
  strategy_type_id: 'orb',
  instrument_id: 'YM.v.0',
  winner_mode: 'eval',
  sl_floor_status: 'pass',
  edge_status: 'discovered',
  profit_factor: null,
  max_drawdown: null,
  best_session: 'GLOBEX',
  session_verdict_kind: null,
  session_grid_version: 2,
  session_oos_pvalue: null,
  oos_trade_count: null,
  trades_per_tradeable_day: '0.3',
  news_safe: null,
  news_pct_pnl: null,
  contract_compatible: null,
  eval_score: null,
  pa_score: null,
  account_size: '100000',
  // #780 display metrics — null when the winner was never scored for this firm.
  eval_pass_rate: null,
  pa_survival_rate: null,
  eval_avg_days: null,
  pa_avg_cycles: null,
  scored_at: null,
  data_end_timestamp: null,
  ft_graduated_eval_at: null,
  ft_graduated_pa_at: null,
  ft_forward_score_eval: null,
  ft_forward_score_pa: null,
  ft_sim_trade_count: null,
  ft_status: null,
  live_seat_count: 0,
  current_grid_version: 3,
  stale_session: true,
  gate_session: 'not_scored',
  gate_daily: 'failed',
  gate_forward_test: 'not_scored',
  gate_execution_verified: 'not_scored',
  gate_news_safe: 'not_scored',
  gate_contract_compatible: 'not_scored',
};

describe('toCandidateEntry — structured gates object (ISC-2)', () => {
  test('emits session / daily / forward_test / execution_verified / news_safe / contract_compatible', () => {
    const e = toCandidateEntry(deployedRow);
    expect(e.gates.session).toEqual({
      best_session: 'RTH',
      verdict: 'discovered',
      p_value: 0.012,
      oos_count: 142,
      grid_version: 3,
      stale: false,
      status: 'passed',
    });
    expect(e.gates.daily).toEqual({ tpd: 2.4, passes: true, status: 'passed' });
    expect(e.gates.forward_test).toEqual({
      graduated_eval: true,
      graduated_pa: true,
      forward_score_eval: 0.74,
      forward_score_pa: 0.71,
      sim_trade_count: 40,
      status: 'passed',
    });
    expect(e.gates.execution_verified).toBe(true);
    expect(e.gates.news_safe).toBe(true);
    expect(e.gates.contract_compatible).toBe(true);
  });

  test('top-level fields are coerced numbers, not strings', () => {
    const e = toCandidateEntry(deployedRow);
    expect(e.profit_factor).toBe(1.85);
    expect(e.max_drawdown).toBe(-1200.5);
    expect(e.eval_score).toBe(88.5);
    expect(e.pa_score).toBe(91.2);
    expect(e.account_size).toBe(50000);
    expect(e.sl_floor_status).toBe('pass');
    expect(e.edge_status).toBe('edge_validated');
    expect(e.live_seat_count).toBe(2);
    expect(typeof e.pa_score).toBe('number');
  });
});

describe('toCandidateEntry — #1486 edge_status', () => {
  test('passes the L1 verdict through for both surfaced verdicts', () => {
    expect(toCandidateEntry(deployedRow).edge_status).toBe('edge_validated');
    expect(toCandidateEntry(undeployedStaleRow).edge_status).toBe('discovered');
  });

  // Migration and API restart are separately ordered: an API up before the #1486
  // migration lands still gets rows, just without the key. That must surface as an
  // explicit null, not as `undefined` silently dropped from the JSON entry.
  test('absent column (pre-migration API) maps to explicit null, not undefined', () => {
    const { edge_status: _omitted, ...withoutEdgeStatus } = deployedRow;
    const e = toCandidateEntry(withoutEdgeStatus as typeof deployedRow);
    expect(e.edge_status).toBeNull();
    expect('edge_status' in e).toBe(true);
  });
});

describe('toCandidateEntry — #780 display metrics', () => {
  test('pass_rate / avg_days coerced to numbers; scored_at to ISO string', () => {
    const e = toCandidateEntry(deployedRow);
    expect(e.eval_pass_rate).toBe(0.92);
    expect(e.pa_survival_rate).toBe(0.83);
    expect(e.eval_avg_days).toBe(4.1);
    expect(e.pa_avg_cycles).toBe(2.6);
    expect(e.scored_at).toBe('2026-06-23T14:05:00.000Z');
    expect(e.data_end_timestamp).toBe('2026-06-22T00:00:00.000Z');
    expect(typeof e.eval_pass_rate).toBe('number');
  });

  test('null when the winner was never scored for the firm', () => {
    const e = toCandidateEntry(undeployedStaleRow);
    expect(e.eval_pass_rate).toBeNull();
    expect(e.pa_survival_rate).toBeNull();
    expect(e.eval_avg_days).toBeNull();
    expect(e.pa_avg_cycles).toBeNull();
    expect(e.scored_at).toBeNull();
    expect(e.data_end_timestamp).toBeNull();
  });

  test('scored_at and data_end_timestamp accept string timestamps and normalize to ISO', () => {
    const e = toCandidateEntry({
      ...deployedRow,
      scored_at: '2026-06-23 14:05:00',
      data_end_timestamp: '2026-06-22 00:00:00',
    });
    expect(e.scored_at).toBe(new Date('2026-06-23 14:05:00').toISOString());
    expect(e.data_end_timestamp).toBe(new Date('2026-06-22 00:00:00').toISOString());
  });
});

describe('toCandidateEntry — execution_verified tri-state (deployed-subset only)', () => {
  test('null when the candidate was never deployed (gate not_scored)', () => {
    expect(toCandidateEntry(undeployedStaleRow).gates.execution_verified).toBeNull();
  });

  test('false when deployed but pending (live seat, not yet verified)', () => {
    const pending: CandidateLeaderboardRow = {
      ...deployedRow,
      live_seat_count: 1,
      gate_execution_verified: 'pending',
    };
    expect(toCandidateEntry(pending).gates.execution_verified).toBe(false);
  });

  test('false when deployed and failed/quarantined', () => {
    const failed: CandidateLeaderboardRow = {
      ...deployedRow,
      gate_execution_verified: 'failed',
    };
    expect(toCandidateEntry(failed).gates.execution_verified).toBe(false);
  });

  test('true only when an execution_verified seat exists', () => {
    expect(toCandidateEntry(deployedRow).gates.execution_verified).toBe(true);
  });
});

describe('toCandidateEntry — stale_session passthrough (ISC-4)', () => {
  test('gates.session.stale reflects the #771 stale_session flag', () => {
    expect(toCandidateEntry(deployedRow).gates.session.stale).toBe(false);
    expect(toCandidateEntry(undeployedStaleRow).gates.session.stale).toBe(true);
  });
});

describe('toCandidateEntry — null / not_scored handling', () => {
  test('nullable gate inputs map to null scalars, not 0 or NaN', () => {
    const e = toCandidateEntry(undeployedStaleRow);
    expect(e.profit_factor).toBeNull();
    expect(e.eval_score).toBeNull();
    expect(e.pa_score).toBeNull();
    expect(e.gates.session.verdict).toBeNull();
    expect(e.gates.session.p_value).toBeNull();
    expect(e.gates.news_safe).toBeNull();
    expect(e.gates.contract_compatible).toBeNull();
    expect(e.gates.forward_test.graduated_eval).toBe(false);
    expect(e.gates.forward_test.graduated_pa).toBe(false);
    expect(e.gates.daily.passes).toBe(false); // gate_daily='failed'
  });

  test('live_seat_count defaults to 0, never null', () => {
    expect(toCandidateEntry(undeployedStaleRow).live_seat_count).toBe(0);
  });
});

describe('candidate sort whitelist', () => {
  test('default sort is a real candidate_leaderboard column', () => {
    expect(CANDIDATE_SORT_COLUMNS[DEFAULT_CANDIDATE_SORT]).toBe('pa_score');
  });

  test('tpd alias resolves to trades_per_tradeable_day', () => {
    expect(CANDIDATE_SORT_COLUMNS['tpd']).toBe('trades_per_tradeable_day');
  });

  test('every whitelisted value is a bare column identifier (no spaces / injection)', () => {
    for (const col of Object.values(CANDIDATE_SORT_COLUMNS)) {
      expect(col).toMatch(/^[a-z_]+$/);
    }
  });
});
