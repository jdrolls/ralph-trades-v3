/**
 * refresh_bench_reconcile.test.ts - Pure unit tests for issue #558 Phase 1.
 *
 * These tests DO NOT require a postgres fixture; they exercise exported pure
 * helpers from refresh_bench.ts with in-memory ledger snapshots.
 */

import { describe, expect, test } from 'bun:test';
import {
  BenchAccountEligibilityError,
  classifyPairOutcomes,
  disableBenchLiveStrategyPairs,
  filterRotateCandidates,
  planReconcile,
  reportNonBenchAccountAnomalies,
  resolveExitCode,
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
    // #1555/#1556: seats are active, bench-owned, and paper-only unless a case says otherwise.
    sim_account_role: overrides.sim_account_role === undefined ? 'bench' : overrides.sim_account_role,
    sim_account_active: overrides.sim_account_active === undefined ? true : overrides.sim_account_active,
    has_real_prop_link: overrides.has_real_prop_link ?? false,
  };
}

function anomaly(
  winner_id: string,
  sim_account_id: number,
  sim_account_role: string | null,
  sim_account_active: boolean | null = true,
  has_real_prop_link = false,
) {
  return { winner_id, sim_account_id, sim_account_role, sim_account_active, has_real_prop_link };
}

function fakeSql(respond: (query: string) => unknown[]) {
  const queries: string[] = [];
  const sql = ((first: unknown, ...values: unknown[]) => {
    if (Array.isArray(first) && Object.prototype.hasOwnProperty.call(first, 'raw')) {
      const strings = first as unknown as TemplateStringsArray;
      const query = strings.reduce((text, part, index) => text + part + (index < values.length ? ' ? ' : ''), '');
      queries.push(query);
      return Promise.resolve(respond(query));
    }
    return { values: first };
  }) as any;
  return { sql, queries };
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
      nonBenchAccountAnomalies: [],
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

describe('#1556 guarded pair disable writer', () => {
  const pair = { winner_id: '11111111-1111-4111-8111-111111111111', sim_account_id: 24 };
  const opts = { dryRun: false, wipeBench: false, json: false } as any;

  test('rechecks role/activity/real-money ownership in the UPDATE and reports UPDATE RETURNING truth', async () => {
    const { sql, queries } = fakeSql((query) => {
      if (query.includes('SELECT ls.id, ls.winner_id')) return [{ id: 407, ...pair }];
      if (query.includes('AS has_real_prop_link')) return [];
      if (query.includes('UPDATE live_strategies ls')) return []; // eligibility changed after the planning read
      return [];
    });

    const result = await disableBenchLiveStrategyPairs(sql, [pair], opts);

    expect(result).toEqual({ disabled: 0, disabledPairs: [], skipped: [{ ...pair, reason: 'not_eligible' }] });
    const lockSql = queries.find((query) => query.includes('FROM sim_accounts sa') && query.includes('FOR UPDATE')) ?? '';
    const propLockSql = queries.find((query) => query.includes('FROM prop_farm_accounts pfa') && query.includes('FOR UPDATE')) ?? '';
    const updateSql = queries.find((query) => query.includes('UPDATE live_strategies ls')) ?? '';
    expect(lockSql).toContain('FROM sim_accounts sa');
    expect(propLockSql).toContain('ORDER BY pfa.id');
    expect(updateSql).toContain("sa.role = 'bench'");
    expect(updateSql).toContain('sa.is_active = true');
    expect(updateSql).toContain('FROM prop_farm_accounts pfa');
    expect(updateSql).toContain("pfa.status IN ('pa_active','funded')");
    expect(updateSql).toContain('FROM live_positions lp');
    expect(updateSql).toContain('RETURNING ls.winner_id, ls.sim_account_id');
  });

  test('aborts before UPDATE when a planned seat becomes copy-master, inactive, or money-linked', async () => {
    for (const changed of [
      anomaly(pair.winner_id, pair.sim_account_id, 'copy_master'),
      anomaly(pair.winner_id, pair.sim_account_id, 'bench', false),
      anomaly(pair.winner_id, pair.sim_account_id, 'bench', true, true),
    ]) {
      const { sql, queries } = fakeSql((query) => {
        if (query.includes('SELECT ls.id, ls.winner_id')) return [{ id: 407, ...pair }];
        if (query.includes('AS has_real_prop_link')) return [changed];
        return [];
      });
      await expect(disableBenchLiveStrategyPairs(sql, [pair], opts)).rejects.toBeInstanceOf(BenchAccountEligibilityError);
      expect(queries.some((query) => query.includes('UPDATE live_strategies ls'))).toBe(false);
    }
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

describe('#1555 reconcile never disables a seat on a non-bench sim account', () => {
  test('withholds a copy_master seat from the disable plan and reports it instead', () => {
    // The production shape: live_strategies 407 is role='bench' on SimCT-Tradeify-1,
    // a copy_master that is the ONLY enabled signal source for a live Tradeify eval.
    // Pre-#1555 planReconcile put it straight into lsDisablePairs.
    const plan = planReconcile([], [
      ls(anomaly('COPY_MASTER_ORPHAN', 24, 'copy_master')),
      ls({ winner_id: 'REAL_BENCH_ORPHAN', sim_account_id: 138, sim_account_role: 'bench' }),
    ]);
    expect(plan.lsDisablePairs).toEqual([{ winner_id: 'REAL_BENCH_ORPHAN', sim_account_id: 138 }]);
    expect(plan.nonBenchAccountAnomalies).toEqual([
      anomaly('COPY_MASTER_ORPHAN', 24, 'copy_master'),
    ]);
  });

  test('withholds inactive and pa_active/funded-linked bench seats as ownership anomalies', () => {
    const plan = planReconcile([], [
      ls({ winner_id: 'INACTIVE', sim_account_id: 25, sim_account_active: false }),
      ls({ winner_id: 'MONEY_LINKED', sim_account_id: 26, has_real_prop_link: true }),
    ]);
    expect(plan.lsDisablePairs).toEqual([]);
    expect(plan.nonBenchAccountAnomalies).toEqual([
      anomaly('INACTIVE', 25, 'bench', false),
      anomaly('MONEY_LINKED', 26, 'bench', true, true),
    ]);
  });

  test('account-ownership anomalies are systemic and force a non-zero reconcile exit', () => {
    const plan = planReconcile([], [
      ls({ winner_id: 'COPY_MASTER', sim_account_id: 24, sim_account_role: 'copy_master' }),
      ls({ winner_id: 'MONEY_LINKED', sim_account_id: 26, has_real_prop_link: true }),
    ]);
    const summary = { errors: [], rowErrors: [] } as any;
    reportNonBenchAccountAnomalies(plan, summary);
    expect(summary.rowErrors).toEqual([]);
    expect(summary.errors).toHaveLength(2);
    expect(resolveExitCode({ errors: summary.errors, guardRefusals: [], coverageGaps: [] })).toBe(5);
  });

  test('fails closed on an unknown or missing sim-account role', () => {
    for (const role of [null, '', 'live', 'verification', 'copy_master']) {
      const plan = planReconcile([], [ls({ winner_id: 'W', sim_account_id: 1, sim_account_role: role })]);
      expect(plan.lsDisablePairs).toEqual([]);
      expect(plan.nonBenchAccountAnomalies).toHaveLength(1);
    }
    // A row whose sim_account_role key is absent entirely (an older caller, or a query
    // that forgot the join) must also fail closed rather than be disabled.
    const bare = { winner_id: 'W', sim_account_id: 1, role: 'bench', is_enabled: true, verification_pin: false };
    const plan = planReconcile([], [bare as unknown as ReconcileLsRow]);
    expect(plan.lsDisablePairs).toEqual([]);
    expect(plan.nonBenchAccountAnomalies).toEqual([anomaly('W', 1, null, null)]);
  });

  test('a withheld row is never silently dropped — it appears in exactly one of the two lists', () => {
    const rows = [
      ls({ winner_id: 'A', sim_account_id: 1, sim_account_role: 'bench' }),
      ls({ winner_id: 'B', sim_account_id: 2, sim_account_role: 'copy_master' }),
      ls({ winner_id: 'C', sim_account_id: 3, sim_account_role: null }),
      ls({ winner_id: 'D', sim_account_id: 4, sim_account_role: 'bench' }),
    ];
    const plan = planReconcile([], rows);
    const accounted = [...plan.lsDisablePairs, ...plan.nonBenchAccountAnomalies].map((p) => p.winner_id).sort();
    expect(accounted).toEqual(['A', 'B', 'C', 'D']);
    expect(plan.lsDisablePairs.map((p) => p.winner_id).sort()).toEqual(['A', 'D']);
  });

  test('an ENROLLED seat on a non-bench account is still reported, never disabled', () => {
    // It was never a disable candidate (it has an active enrollment), but "not a
    // disable candidate" must not mean "unmentioned" — the non-bench check runs before
    // the active-enrollment check so this row cannot fall through both lists.
    const plan = planReconcile(
      [ftb({ id: 1, winner_id: 'ENROLLED', firm: 'tradeify', sim_account_id: 24, status: 'testing' })],
      [ls(anomaly('ENROLLED', 24, 'copy_master'))],
    );
    expect(plan.lsDisablePairs).toEqual([]);
    expect(plan.nonBenchAccountAnomalies).toEqual([
      anomaly('ENROLLED', 24, 'copy_master'),
    ]);
  });

  test('a verification-PINNED seat on a non-bench account is reported, and still never disabled', () => {
    // The pin is a reason not to DISABLE, not a reason not to MENTION. Before the fix
    // the pin skip ran ahead of the non-bench check and this row vanished from both lists.
    const plan = planReconcile([], [
      ls({ winner_id: 'PINNED_NON_BENCH', sim_account_id: 24, sim_account_role: 'copy_master', verification_pin: true }),
      ls({ winner_id: 'PINNED_NULL_ROLE', sim_account_id: 25, sim_account_role: null, verification_pin: true }),
    ]);
    expect(plan.lsDisablePairs).toEqual([]);
    expect(plan.nonBenchAccountAnomalies).toEqual([
      anomaly('PINNED_NON_BENCH', 24, 'copy_master'),
      anomaly('PINNED_NULL_ROLE', 25, null),
    ]);
  });

  test('a verification-PINNED seat on a bench account stays silent, as before #1555', () => {
    // The complement: pinned BENCH seats are intentional operator state, not anomalies.
    const plan = planReconcile([], [ls({ winner_id: 'PINNED_BENCH', sim_account_id: 9, verification_pin: true })]);
    expect(plan.lsDisablePairs).toEqual([]);
    expect(plan.nonBenchAccountAnomalies).toEqual([]);
  });

  test('every withheld non-bench row lands in exactly one list, whatever else is true of it', () => {
    // Sweep the reasons a row might be withheld from disable — pinned, enrolled, both,
    // neither — and assert a non-bench row is reported in all four.
    for (const pin of [false, true]) {
      for (const enrolled of [false, true]) {
        const ftbRows = enrolled
          ? [ftb({ id: 1, winner_id: 'W', firm: 'tradeify', sim_account_id: 24, status: 'testing' })] : [];
        const plan = planReconcile(ftbRows, [
          ls({ winner_id: 'W', sim_account_id: 24, sim_account_role: 'copy_master', verification_pin: pin }),
        ]);
        expect(plan.lsDisablePairs).toEqual([]);
        expect(plan.nonBenchAccountAnomalies).toHaveLength(1);
      }
    }
  });

  test('an enrolled seat on a BENCH account stays absent from both lists', () => {
    // The healthy steady state: enrolled, on a bench account, nothing to say about it.
    const plan = planReconcile(
      [ftb({ id: 1, winner_id: 'ENROLLED', firm: 'apex', sim_account_id: 7, status: 'testing' })],
      [ls({ winner_id: 'ENROLLED', sim_account_id: 7, sim_account_role: 'bench' })],
    );
    expect(plan.lsDisablePairs).toEqual([]);
    expect(plan.nonBenchAccountAnomalies).toEqual([]);
  });
});
