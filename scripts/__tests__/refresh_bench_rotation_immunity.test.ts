/**
 * #987 — rotation immunity integration coverage against the documented Docker fixture.
 * Every case uses BEGIN/ROLLBACK so this suite never persists fixture changes.
 */

import { afterAll, beforeAll, describe, expect, test } from 'bun:test';
import postgres from 'postgres';

const TEST_DB_URL = 'postgres://ralph:ralph@127.0.0.1:55432/ralph';

// #987 — refuse any non-disposable database target.
if (!TEST_DB_URL.includes('127.0.0.1:55432')) {
  throw new Error('refresh_bench_rotation_immunity.test.ts: refusing non-fixture postgres');
}

type Sql = ReturnType<typeof postgres>;
type ExecutionStatus = 'pending' | 'verifying' | 'exec_failed' | 'execution_verified';
type SeatSpec = {
  ageDays: number;
  executionStatus: ExecutionStatus;
  matchedTrades: number;
  score: number;
  t0Count: number;
};

let sql: Sql;

beforeAll(async () => {
  sql = postgres(TEST_DB_URL, { max: 5, idle_timeout: 5, connect_timeout: 5 });
  const tables = await sql`
    SELECT COUNT(*)::int AS n FROM information_schema.tables WHERE table_schema = 'public'
  `;
  if (tables[0].n < 30) {
    throw new Error(`Fixture postgres missing tables (only ${tables[0].n}); load dora schema dump first`);
  }
});

afterAll(async () => {
  try { await sql.end({ timeout: 5 }); } catch { /* fixture teardown */ }
});

// #987 — complete CLI shape used by runRotate; the fixture enables only the requested firm.
function rotateOpts(firm: string): never {
  return {
    command: 'rotate', firm, dryRun: false, json: false, confirm: false,
    allowRollTest: true, force: false, reEnrollWinnerId: null, maxBenchPerFirm: null,
    emitTelegram: false, firstRun: false, help: false, targetBenchSize: null,
    diversificationStrict: false, coverageDisabled: true, coverageQuorum: 3,
    sessionAware: false, excludeAsia: false, wipeBench: false, autoBumpEvict: false,
    allowSubFloor: true, verificationCohortWinners: [], verificationCohortAccountPattern: null,
    verificationCohortContractSize: null, verificationCohortDll: null, verificationCohortMaxdd: null,
  } as never;
}

// #987 — seed the minimal candidate prerequisites used by rotateFirm's real replacement path.
async function seedWinner(tx: Sql, score: number): Promise<string> {
  const run = await tx<{ id: string }[]>`
    INSERT INTO runs (id, parameters, parameter_hash, backtest_start, backtest_end)
    VALUES (gen_random_uuid(), '{}'::jsonb, 'issue987_' || gen_random_uuid()::text,
            NOW() - INTERVAL '120 days', NOW() - INTERVAL '60 days')
    RETURNING id
  `;
  const winner = await tx<{ id: string }[]>`
    INSERT INTO winners (id, run_id, strategy_type_id, instrument_id, parameters, net_profit,
                         trials_at_discovery, status, apex_potential_score)
    VALUES (gen_random_uuid(), ${run[0].id}, 'issue987_strategy', 'NQ.v.0',
            '{"sl_ticks":20}'::jsonb, 1000, 100, 'validated', ${score})
    RETURNING id
  `;
  return winner[0].id;
}

// #987 — establish a five-seat firm at rotation capacity and a tradeable instrument.
async function seedFirm(tx: Sql, firm: string): Promise<void> {
  await tx`
    INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots, enabled)
    VALUES (${firm}, 5, 3, 2, true)
  `;
  await tx`
    INSERT INTO instruments (id, symbol, tick_size, tick_value, point_value, fee,
                             slippage_ticks, slippage_pessimistic_ticks, active, next_roll_date)
    VALUES ('NQ.v.0', 'NQ', 0.25, 5, 20, 4, 1, 2, true, CURRENT_DATE + INTERVAL '180 days')
    ON CONFLICT (id) DO UPDATE SET active = true, next_roll_date = EXCLUDED.next_roll_date
  `;
}

// #987 — seat rows deliberately scope every live-strategy verdict to its current bench winner.
async function seedSeat(tx: Sql, firm: string, spec: SeatSpec): Promise<{ benchId: number; winnerId: string }> {
  const winnerId = await seedWinner(tx, Math.max(1, spec.score));
  const account = await tx<{ id: number }[]>`
    INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
    VALUES ('issue987_' || gen_random_uuid()::text, 'I987-' || substr(gen_random_uuid()::text, 1, 8),
            'demo', true, 50000, 'bench')
    RETURNING id
  `;
  await tx`
    INSERT INTO live_strategies (winner_id, sim_account_id, is_enabled, role, execution_status,
                                 matched_trades, t0_count)
    VALUES (${winnerId}, ${account[0].id}, true, 'bench', ${spec.executionStatus},
            ${spec.matchedTrades}, ${spec.t0Count})
  `;
  const bench = await tx<{ id: number }[]>`
    INSERT INTO forward_test_bench (
      winner_id, firm, sim_account_id, status, backtest_expectancy_per_trade,
      backtest_pa_score_at_enrollment, backtest_eval_score_at_enrollment,
      backtest_training_end_date, expected_weekly_trades, enrolled_at, forward_score_pa,
      sim_trade_count, sim_eligible_session_count, sim_session_count, quarantine_events
    ) VALUES (
      ${winnerId}, ${firm}, ${account[0].id}, 'testing', 10, 1, 1,
      (CURRENT_DATE - INTERVAL '60 days')::date, 10,
      NOW() - (${spec.ageDays}::text || ' days')::interval, ${spec.score}, 25, 4, 4, 0
    ) RETURNING id
  `;
  return { benchId: bench[0].id, winnerId };
}

// #987 — make a free bench seat available for rotateFirm's actual replacement enrollment.
async function seedReplacement(tx: Sql, score = 100): Promise<string> {
  await tx`
    INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
    VALUES ('issue987_free_' || gen_random_uuid()::text, 'I987-F-' || substr(gen_random_uuid()::text, 1, 8),
            'demo', true, 50000, 'bench')
  `;
  return seedWinner(tx, score);
}

// #987 — exercise the production rotate path and return its observable summary.
async function rotate(tx: Sql, firm: string): Promise<{ retirements: Array<{ bench_row_id: number }>; rowErrors: string[] }> {
  const mod = await import('../refresh_bench.ts');
  const summary = mod.freshSummary(rotateOpts(firm));
  await mod.runRotate(tx as never, rotateOpts(firm), summary as never);
  return summary;
}

// #987 — keep each integration test isolated without swallowing real failures.
async function rollback(work: (tx: Sql) => Promise<void>): Promise<void> {
  await sql.begin(async (tx) => {
    await work(tx as unknown as Sql);
    throw new Error('intentional rollback');
  }).catch((error: Error) => {
    if (error.message !== 'intentional rollback') throw error;
  });
}

describe('#987 rotation immunity', () => {
  test('protects an on-pace accruing worst seat and rotates a non-immune seat instead', async () => {
    await rollback(async (tx) => {
      const firm = `issue987_a_${crypto.randomUUID().replaceAll('-', '').slice(0, 20)}`;
      await seedFirm(tx, firm);
      const accruing = await seedSeat(tx, firm, { executionStatus: 'verifying', matchedTrades: 15, t0Count: 0, ageDays: 10, score: 0.01 });
      const ordinary = await seedSeat(tx, firm, { executionStatus: 'pending', matchedTrades: 3, t0Count: 0, ageDays: 10, score: 0.02 });
      for (let i = 0; i < 3; i += 1) await seedSeat(tx, firm, { executionStatus: 'pending', matchedTrades: 3, t0Count: 0, ageDays: 10, score: 0.5 + i });
      await seedReplacement(tx);
      const summary = await rotate(tx, firm);
      const rows = await tx<{ id: number; status: string; retire_reason: string | null }[]>`
        SELECT id, status, retire_reason FROM forward_test_bench WHERE id IN (${accruing.benchId}, ${ordinary.benchId}) ORDER BY id
      `;
      expect(summary.retirements.map((row) => row.bench_row_id)).toContain(ordinary.benchId);
      expect(rows.find((row) => row.id === accruing.benchId)).toMatchObject({ status: 'testing', retire_reason: null });
      expect(rows.find((row) => row.id === ordinary.benchId)).toMatchObject({ status: 'retired', retire_reason: 'rotated_out' });
    });
  });

  test('evicts a worst seat below the accrual floor', async () => {
    await rollback(async (tx) => {
      const firm = `issue987_b_${crypto.randomUUID().replaceAll('-', '').slice(0, 20)}`;
      await seedFirm(tx, firm);
      const worst = await seedSeat(tx, firm, { executionStatus: 'verifying', matchedTrades: 3, t0Count: 0, ageDays: 10, score: 0.01 });
      for (let i = 0; i < 4; i += 1) await seedSeat(tx, firm, { executionStatus: 'pending', matchedTrades: 3, t0Count: 0, ageDays: 10, score: 0.5 + i });
      await seedReplacement(tx);
      await rotate(tx, firm);
      const row = await tx<{ status: string; retire_reason: string | null }[]>`
        SELECT status, retire_reason FROM forward_test_bench WHERE id = ${worst.benchId}
      `;
      expect(row[0]).toEqual({ status: 'retired', retire_reason: 'rotated_out' });
    });
  });

  test('evicts a stalled seat whose on-pace projection misses the target', async () => {
    await rollback(async (tx) => {
      const firm = `issue987_c_${crypto.randomUUID().replaceAll('-', '').slice(0, 20)}`;
      await seedFirm(tx, firm);
      const stalled = await seedSeat(tx, firm, { executionStatus: 'verifying', matchedTrades: 10, t0Count: 0, ageDays: 60, score: 0.01 });
      for (let i = 0; i < 4; i += 1) await seedSeat(tx, firm, { executionStatus: 'pending', matchedTrades: 3, t0Count: 0, ageDays: 10, score: 0.5 + i });
      await seedReplacement(tx);
      await rotate(tx, firm);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${stalled.benchId}`;
      expect(row[0].status).toBe('retired');
    });
  });

  test('does not protect t0-signalled or failed seats despite high matched-trade counts', async () => {
    await rollback(async (tx) => {
      const mod = await import('../refresh_bench.ts');
      const firm = `issue987_d_${crypto.randomUUID().replaceAll('-', '').slice(0, 20)}`;
      await seedFirm(tx, firm);
      const t0 = await seedSeat(tx, firm, { executionStatus: 'verifying', matchedTrades: 18, t0Count: 2, ageDays: 10, score: 0.01 });
      const failed = await seedSeat(tx, firm, { executionStatus: 'exec_failed', matchedTrades: 18, t0Count: 0, ageDays: 10, score: 0.02 });
      const matching = await seedSeat(tx, firm, { executionStatus: 'verifying', matchedTrades: 18, t0Count: 0, ageDays: 10, score: 0.03 });
      const accruing = await tx<{ id: number }[]>`
        SELECT id FROM forward_test_bench WHERE ${mod.benchSeatAccruing(tx as never)} ORDER BY id
      `;
      expect(accruing.map((row) => row.id)).toEqual([matching.benchId]);
      expect(accruing.map((row) => row.id)).not.toContain(t0.benchId);
      expect(accruing.map((row) => row.id)).not.toContain(failed.benchId);
    });
  });

  test('releases the oldest overflow seat through the 60% pressure valve', async () => {
    await rollback(async (tx) => {
      const firm = `issue987_e_${crypto.randomUUID().replaceAll('-', '').slice(0, 20)}`;
      await seedFirm(tx, firm);
      const oldest = await seedSeat(tx, firm, { executionStatus: 'verifying', matchedTrades: 15, t0Count: 0, ageDays: 20, score: 0.01 });
      for (let i = 0; i < 3; i += 1) await seedSeat(tx, firm, { executionStatus: 'verifying', matchedTrades: 15, t0Count: 0, ageDays: 10 + i, score: 0.02 + i });
      await seedSeat(tx, firm, { executionStatus: 'pending', matchedTrades: 3, t0Count: 0, ageDays: 5, score: 0.9 });
      await seedReplacement(tx);
      const summary = await rotate(tx, firm);
      const row = await tx<{ status: string; retire_reason: string | null }[]>`
        SELECT status, retire_reason FROM forward_test_bench WHERE id = ${oldest.benchId}
      `;
      expect(row[0]).toEqual({ status: 'retired', retire_reason: 'rotated_out' });
      expect(summary.rowErrors.some((message) => message.includes('pressure valve'))).toBe(true);
    });
  });

  test('leaves #799 verification graduation behavior intact', async () => {
    await rollback(async (tx) => {
      const mod = await import('../refresh_bench.ts');
      const firm = `issue987_f_${crypto.randomUUID().replaceAll('-', '').slice(0, 20)}`;
      await seedFirm(tx, firm);
      const verified = await seedSeat(tx, firm, { executionStatus: 'execution_verified', matchedTrades: 20, t0Count: 0, ageDays: 10, score: 0.01 });
      const graduated = await mod.predicateGraduateEval(tx as never, { firm } as never);
      const row = await tx<{ status: string; graduated_eval_at: Date | null }[]>`
        SELECT status, graduated_eval_at FROM forward_test_bench WHERE id = ${verified.benchId}
      `;
      expect(graduated.map((result) => result.bench_row_id)).toContain(verified.benchId);
      expect(row[0].status).toBe('graduated');
      expect(row[0].graduated_eval_at).not.toBeNull();
    });
  });
});
