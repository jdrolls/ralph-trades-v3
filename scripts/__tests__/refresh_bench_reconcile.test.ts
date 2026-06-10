/**
 * refresh_bench_reconcile.test.ts - Pure unit tests for issue #558 Phase 1.
 *
 * These tests DO NOT require a postgres fixture; they exercise exported pure
 * helpers from refresh_bench.ts with in-memory ledger snapshots.
 */

import { describe, expect, test } from 'bun:test';
import {
  classifyPairOutcomes,
  filterRotateCandidates,
  planReconcile,
  type ReconcileFtbRow,
  type ReconcileLsRow,
} from '../refresh_bench.ts';

function ftb(overrides: Partial<ReconcileFtbRow> & { id: number; winner_id: string; firm: string; sim_account_id: number }): ReconcileFtbRow {
  return {
    id: overrides.id,
    winner_id: overrides.winner_id,
    firm: overrides.firm,
    firms: overrides.firms ?? null,
    sim_account_id: overrides.sim_account_id,
    // Preserve an EXPLICIT null (prod column is nullable) — only default when omitted.
    sim_trade_count: overrides.sim_trade_count === undefined ? 0 : overrides.sim_trade_count,
    verification_pin: overrides.verification_pin ?? false,
    status: overrides.status ?? 'testing',
  };
}

function ls(overrides: Partial<ReconcileLsRow> & { winner_id: string; sim_account_id: number }): ReconcileLsRow {
  return {
    winner_id: overrides.winner_id,
    sim_account_id: overrides.sim_account_id,
    role: overrides.role ?? 'bench',
    is_enabled: overrides.is_enabled ?? true,
    verification_pin: overrides.verification_pin ?? false,
  };
}

function candidate(winnerId: string, score: number) {
  return {
    winner_id: winnerId,
    firm: 'apex',
    phase: 'pa' as const,
    backtest_expectancy_per_trade: 10,
    backtest_pa_score_at_enrollment: 0.8,
    backtest_eval_score_at_enrollment: 0.7,
    backtest_training_end_date: '2026-05-01',
    expected_weekly_trades: 5,
    instrument_id: 'ES.v.0',
    strategy_type_id: 'trend',
    score,
  };
}

function applyPlan(
  ftbRows: ReconcileFtbRow[],
  lsRows: ReconcileLsRow[],
  plan: ReturnType<typeof planReconcile>,
): { ftbRows: ReconcileFtbRow[]; lsRows: ReconcileLsRow[] } {
  const retireIds = new Set(plan.collapseRetires.map((r) => r.bench_row_id));
  const firmsById = new Map(plan.survivorFirmsUpdates.map((u) => [u.bench_row_id, u.firms]));
  const disableKeys = new Set(plan.lsDisablePairs.map((p) => `${p.winner_id}:${p.sim_account_id}`));

  return {
    ftbRows: ftbRows.map((row) => ({
      ...row,
      status: retireIds.has(row.id) ? 'retired' : row.status,
      firms: firmsById.get(row.id) ?? row.firms,
    })),
    lsRows: lsRows.map((row) => ({
      ...row,
      is_enabled: disableKeys.has(`${row.winner_id}:${row.sim_account_id}`) ? false : row.is_enabled,
    })),
  };
}

describe('planReconcile', () => {
  test('collapses duplicates, unions survivor firms, disables orphaned ls pairs, and is idempotent', () => {
    const ftbRows: ReconcileFtbRow[] = [
      ftb({ id: 1, winner_id: 'PIN_WINS', firm: 'apex', firms: ['tradeify'], sim_account_id: 101, sim_trade_count: 50 }),
      ftb({ id: 2, winner_id: 'PIN_WINS', firm: 'goat', firms: null, sim_account_id: 102, sim_trade_count: 100, verification_pin: true }),
      ftb({ id: 3, winner_id: 'PIN_WINS', firm: 'mffu', firms: ['lucid'], sim_account_id: 103, sim_trade_count: 75 }),
      ftb({ id: 4, winner_id: 'TRADE_TIE', firm: 'apex', firms: null, sim_account_id: 104, sim_trade_count: 8 }),
      ftb({ id: 5, winner_id: 'TRADE_TIE', firm: 'goat', firms: ['mffu'], sim_account_id: 105, sim_trade_count: 8 }),
      ftb({ id: 6, winner_id: 'ACTIVE_SINGLE', firm: 'apex', firms: ['apex'], sim_account_id: 106, sim_trade_count: 2 }),
      ftb({ id: 7, winner_id: 'OLD_ROW', firm: 'apex', sim_account_id: 107, status: 'retired' }),
    ];
    const lsRows: ReconcileLsRow[] = [
      ls({ winner_id: 'PIN_WINS', sim_account_id: 102 }),
      ls({ winner_id: 'PIN_WINS', sim_account_id: 101 }),
      ls({ winner_id: 'TRADE_TIE', sim_account_id: 104 }),
      ls({ winner_id: 'TRADE_TIE', sim_account_id: 105 }),
      ls({ winner_id: 'ACTIVE_SINGLE', sim_account_id: 106 }),
      ls({ winner_id: 'ORPHAN_ENABLED', sim_account_id: 199 }),
      ls({ winner_id: 'PINNED_ORPHAN_LS', sim_account_id: 200, verification_pin: true }),
      ls({ winner_id: 'LIVE_ROLE_ROW', sim_account_id: 201, role: 'live' }),
      ls({ winner_id: 'DISABLED_ORPHAN', sim_account_id: 202, is_enabled: false }),
    ];

    const plan = planReconcile(ftbRows, lsRows);

    expect(plan.collapseRetires).toEqual([
      { bench_row_id: 3, winner_id: 'PIN_WINS', sim_account_id: 103, firm: 'mffu', survivor_bench_row_id: 2 },
      { bench_row_id: 1, winner_id: 'PIN_WINS', sim_account_id: 101, firm: 'apex', survivor_bench_row_id: 2 },
      { bench_row_id: 5, winner_id: 'TRADE_TIE', sim_account_id: 105, firm: 'goat', survivor_bench_row_id: 4 },
    ]);
    expect(plan.survivorFirmsUpdates).toEqual([
      { bench_row_id: 4, winner_id: 'TRADE_TIE', firms: ['apex', 'goat', 'mffu'] },
    ]);
    expect(plan.lsDisablePairs).toEqual([
      { winner_id: 'PIN_WINS', sim_account_id: 101 },
      { winner_id: 'TRADE_TIE', sim_account_id: 105 },
      { winner_id: 'ORPHAN_ENABLED', sim_account_id: 199 },
    ]);

    expect(plan.collapseRetires.some((r) => r.bench_row_id === 2)).toBe(false);
    expect(plan.survivorFirmsUpdates.some((u) => u.bench_row_id === 2)).toBe(false);
    expect(plan.lsDisablePairs.some((p) => p.winner_id === 'PINNED_ORPHAN_LS')).toBe(false);

    const afterApply = applyPlan(ftbRows, lsRows, plan);
    expect(planReconcile(afterApply.ftbRows, afterApply.lsRows)).toEqual({
      collapseRetires: [],
      survivorFirmsUpdates: [],
      lsDisablePairs: [],
    });
  });

  test('non-pinned survivor selection uses sim_trade_count desc then id asc', () => {
    const ftbRows = [
      ftb({ id: 11, winner_id: 'COUNT_WINS', firm: 'apex', sim_account_id: 301, sim_trade_count: 10 }),
      ftb({ id: 12, winner_id: 'COUNT_WINS', firm: 'goat', sim_account_id: 302, sim_trade_count: 12 }),
      ftb({ id: 13, winner_id: 'COUNT_WINS', firm: 'mffu', sim_account_id: 303, sim_trade_count: 12 }),
    ];

    const plan = planReconcile(ftbRows, []);

    expect(plan.collapseRetires.map((r) => r.bench_row_id)).toEqual([13, 11]);
    expect(plan.collapseRetires.every((r) => r.survivor_bench_row_id === 12)).toBe(true);
  });

  test('multiple pinned rows in one winner group: no pinned row is ever retired or disabled, even on ls pin-drift', () => {
    // Winner with TWO pinned ftb rows (operator-managed pair) + one unpinned sibling.
    const ftbRows = [
      ftb({ id: 41, winner_id: 'DOUBLE_PIN', firm: 'apex', sim_account_id: 401, sim_trade_count: 10, verification_pin: true }),
      ftb({ id: 42, winner_id: 'DOUBLE_PIN', firm: 'goat', sim_account_id: 402, sim_trade_count: 5, verification_pin: true }),
      ftb({ id: 43, winner_id: 'DOUBLE_PIN', firm: 'mffu', sim_account_id: 403, sim_trade_count: 99 }),
    ];
    // Ledger pin-drift: seat 402's ls row is NOT pinned even though its ftb row is.
    // The active-after-collapse set (not the ls pin filter) must protect it from disable.
    const lsRows = [
      ls({ winner_id: 'DOUBLE_PIN', sim_account_id: 401, verification_pin: true }),
      ls({ winner_id: 'DOUBLE_PIN', sim_account_id: 402, verification_pin: false }),
      ls({ winner_id: 'DOUBLE_PIN', sim_account_id: 403 }),
    ];

    const plan = planReconcile(ftbRows, lsRows);

    // Survivor = id 41 (pin first, then trade count desc). Pinned non-survivor 42 stays active.
    // Only the unpinned sibling 43 retires — despite carrying the highest trade count.
    expect(plan.collapseRetires).toEqual([
      { bench_row_id: 43, winner_id: 'DOUBLE_PIN', sim_account_id: 403, firm: 'mffu', survivor_bench_row_id: 41 },
    ]);
    // Pinned survivor never gets a firms[] rewrite.
    expect(plan.survivorFirmsUpdates).toEqual([]);
    // Retired sibling's ls pair is disabled; BOTH pinned seats survive — including the
    // pin-drifted seat 402 whose protection comes from activeAfterCollapse, not the ls pin.
    expect(plan.lsDisablePairs).toEqual([
      { winner_id: 'DOUBLE_PIN', sim_account_id: 403 },
    ]);
  });

  test('NULL sim_trade_count sorts as 0 and survivor pick stays deterministic', () => {
    // Mixed null/number: the numbered row wins even with a small count.
    const mixed = planReconcile(
      [
        ftb({ id: 51, winner_id: 'NULL_MIX', firm: 'apex', sim_account_id: 501, sim_trade_count: null }),
        ftb({ id: 52, winner_id: 'NULL_MIX', firm: 'goat', sim_account_id: 502, sim_trade_count: 3 }),
        ftb({ id: 53, winner_id: 'NULL_MIX', firm: 'mffu', sim_account_id: 503, sim_trade_count: null }),
      ],
      [],
    );
    expect(mixed.collapseRetires.every((r) => r.survivor_bench_row_id === 52)).toBe(true);
    expect(mixed.collapseRetires.map((r) => r.bench_row_id)).toEqual([51, 53]);

    // All-null group: deterministic lowest-id survivor (a NaN-poisoned sort would not be).
    const allNull = planReconcile(
      [
        ftb({ id: 61, winner_id: 'ALL_NULL', firm: 'apex', sim_account_id: 601, sim_trade_count: null }),
        ftb({ id: 62, winner_id: 'ALL_NULL', firm: 'goat', sim_account_id: 602, sim_trade_count: null }),
      ],
      [],
    );
    expect(allNull.collapseRetires).toEqual([
      { bench_row_id: 62, winner_id: 'ALL_NULL', sim_account_id: 602, firm: 'goat', survivor_bench_row_id: 61 },
    ]);
  });
});

describe('classifyPairOutcomes', () => {
  test('pair-keyed parity: every requested pair is disabled or skipped with a reason — even two pairs on one seat', () => {
    // The #558 divergence shape: seat 700 carries TWO pairs — one safe, one holding
    // an open position. Seat-keyed reporting would drop the open-position skip.
    const requested = [
      { winner_id: 'W_SAFE', sim_account_id: 700 },
      { winner_id: 'W_OPEN_POS', sim_account_id: 700 },
      { winner_id: 'W_PINNED', sim_account_id: 701 },
      { winner_id: 'W_GONE', sim_account_id: 702 },
      { winner_id: 'W_SAFE', sim_account_id: 700 }, // duplicate request — counted once
    ];
    const eligible = new Set(['W_SAFE:700']);
    const openPos = new Set(['W_OPEN_POS:700']);

    const { disabledPairs, skipped } = classifyPairOutcomes(requested, eligible, openPos);

    expect(disabledPairs).toEqual([{ winner_id: 'W_SAFE', sim_account_id: 700 }]);
    expect(skipped).toEqual([
      { winner_id: 'W_OPEN_POS', sim_account_id: 700, reason: 'open_position' },
      { winner_id: 'W_PINNED', sim_account_id: 701, reason: 'not_eligible' },
      { winner_id: 'W_GONE', sim_account_id: 702, reason: 'not_eligible' },
    ]);
    // Parity invariant: unique requested == disabled + skipped.
    expect(disabledPairs.length + skipped.length).toBe(4);
  });
});

describe('filterRotateCandidates', () => {
  test('removes the current winner and winners active on other firms before rotation picks top', () => {
    const result = filterRotateCandidates(
      [
        candidate('SELF', 100),
        candidate('ALREADY_CROSS_FIRM', 99),
        candidate('FRESH_TOP', 90),
        candidate('FRESH_NEXT', 80),
      ],
      new Set(['ALREADY_CROSS_FIRM']),
      'SELF',
    );

    expect(result.map((c) => c.winner_id)).toEqual(['FRESH_TOP', 'FRESH_NEXT']);
  });
});
