/**
 * #987 — rotation immunity for accruing bench seats. Integration coverage against the documented
 * Docker fixture (postgres://ralph:ralph@127.0.0.1:55432/ralph seeded with the schema-only dora dump).
 *
 * NOTE ON ISOLATION: rotateFirm() opens its OWN `sql.begin(...)` for the atomic retire, and this
 * postgres.js version's transaction handle does not expose a nested `.begin`. So — unlike the pure-SELECT
 * sibling suites — these tests CANNOT wrap runRotate in an outer BEGIN/ROLLBACK. We instead seed against
 * the real connection and delete every 'issue987%'-marked row in afterEach (same pattern as
 * integration_promote_autobump.test.ts). The fixture DB is disposable, so this is safe.
 *
 * Run:
 *   docker run --rm -d --name ralph-test-pg -p 55432:5432 -e POSTGRES_PASSWORD=ralph \
 *     -e POSTGRES_USER=ralph -e POSTGRES_DB=ralph postgres:16
 *   ssh ralph-live 'PGPASSWORD=ralph pg_dump -h 127.0.0.1 -U ralph -d ralph --schema-only --no-owner --no-acl' \
 *     | PGPASSWORD=ralph psql -h localhost -p 55432 -U ralph -d ralph -v ON_ERROR_STOP=0
 *   DATABASE_URL=postgres://ralph:ralph@127.0.0.1:55432/ralph bun test scripts/__tests__/refresh_bench_rotation_immunity.test.ts
 */

import { afterAll, afterEach, beforeAll, describe, expect, test } from 'bun:test';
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

const MARKER = 'issue987';
const STRATEGY_TYPE = 'issue987_strategy';

let sql: Sql;

beforeAll(async () => {
  sql = postgres(TEST_DB_URL, { max: 5, idle_timeout: 5, connect_timeout: 5 });
  const tables = await sql`
    SELECT COUNT(*)::int AS n FROM information_schema.tables WHERE table_schema = 'public'
  `;
  if (tables[0].n < 30) {
    throw new Error(`Fixture postgres missing tables (only ${tables[0].n}); load dora schema dump first`);
  }
  // A schema-only dump omits the ft_pipeline_config seed row; the live_strategies verification
  // guard trigger fails CLOSED without it. invariant_enforced=FALSE keeps the trigger a
  // pass-through so these tests exercise the rotation predicates, not the DB trigger.
  await sql`
    INSERT INTO ft_pipeline_config (id, invariant_enforced, notes)
    VALUES (TRUE, FALSE, 'seeded by refresh_bench_rotation_immunity.test.ts')
    ON CONFLICT (id) DO NOTHING
  `;
});

// #987 — delete every marked row in FK-safe order. The global candidate pool (fetchTopCandidates
// ignores firm) means leftover winners would pollute later tests, so clean after EACH test.
async function cleanup(): Promise<void> {
  await sql`DELETE FROM archetype_catalog_snapshots WHERE snapshot_hash LIKE ${MARKER + '%'}`;
  await sql`DELETE FROM archetype_verdicts WHERE archetype_key LIKE ${MARKER + '|%'}`;
  await sql`DELETE FROM live_positions WHERE live_strategy_id IN (
      SELECT id FROM live_strategies WHERE winner_id IN (SELECT id FROM winners WHERE strategy_type_id = ${STRATEGY_TYPE}))`;
  await sql`DELETE FROM forward_test_bench WHERE firm LIKE ${MARKER + '%'}`;
  await sql`DELETE FROM live_strategies WHERE winner_id IN (SELECT id FROM winners WHERE strategy_type_id = ${STRATEGY_TYPE})`;
  await sql`DELETE FROM winners WHERE strategy_type_id = ${STRATEGY_TYPE}`;
  await sql`DELETE FROM runs WHERE optimization_mode='pa' AND parameter_hash LIKE ${MARKER + '%'}`;
  await sql`DELETE FROM forward_test_config WHERE firm LIKE ${MARKER + '%'}`;
  await sql`DELETE FROM sim_accounts WHERE name LIKE ${MARKER + '%'}`;
}

afterEach(cleanup);

afterAll(async () => {
  try { await cleanup(); } catch { /* best-effort */ }
  try { await sql.end({ timeout: 5 }); } catch { /* fixture teardown */ }
});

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

function uniqueFirm(tag: string): string {
  return `${MARKER}_${tag}_${crypto.randomUUID().replaceAll('-', '').slice(0, 16)}`;
}

async function seedWinner(score: number): Promise<string> {
  const run = await sql<{ id: string }[]>`
    INSERT INTO runs (id, optimization_mode, parameters, parameter_hash, backtest_start, backtest_end)
    VALUES (gen_random_uuid(), 'pa', '{}'::jsonb, ${MARKER + '_'} || gen_random_uuid()::text,
            NOW() - INTERVAL '120 days', NOW() - INTERVAL '60 days')
    RETURNING id
  `;
  const winner = await sql<{ id: string }[]>`
    INSERT INTO winners (id, run_id, winner_mode, strategy_type_id, instrument_id, parameters, net_profit,
                         trials_at_discovery, status, apex_potential_score)
    VALUES (gen_random_uuid(), ${run[0].id}, 'pa', ${STRATEGY_TYPE}, 'NQ.v.0',
            '{"sl_ticks":20}'::jsonb, 1000, 100, 'validated', ${score})
    RETURNING id
  `;
  return winner[0].id;
}

async function seedFirm(firm: string): Promise<void> {
  await sql`
    INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots, enabled)
    VALUES (${firm}, 5, 3, 2, true)
  `;
  await sql`
    INSERT INTO instruments (id, symbol, tick_size, tick_value, point_value, fee,
                             slippage_ticks, slippage_pessimistic_ticks, active, next_roll_date)
    VALUES ('NQ.v.0', 'NQ', 0.25, 5, 20, 4, 1, 2, true, CURRENT_DATE + INTERVAL '180 days')
    ON CONFLICT (id) DO UPDATE SET active = true, next_roll_date = EXCLUDED.next_roll_date
  `;
}

async function seedSeat(firm: string, spec: SeatSpec): Promise<{ benchId: number; winnerId: string }> {
  const winnerId = await seedWinner(Math.max(1, spec.score));
  const account = await sql<{ id: number }[]>`
    INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
    VALUES (${MARKER + '_'} || gen_random_uuid()::text, 'I987-' || substr(gen_random_uuid()::text, 1, 8),
            'demo', true, 50000, 'bench')
    RETURNING id
  `;
  // Constraints: execution_verified_at set iff status is execution_verified; fail_reason set iff exec_failed.
  const verifiedAt = spec.executionStatus === 'execution_verified' ? new Date() : null;
  const failReason = spec.executionStatus === 'exec_failed' ? 'issue987_test_failure' : null;
  await sql`
    INSERT INTO live_strategies (winner_id, sim_account_id, is_enabled, role, execution_status,
                                 execution_verified_at, fail_reason, matched_trades, t0_count)
    VALUES (${winnerId}, ${account[0].id}, true, 'bench', ${spec.executionStatus},
            ${verifiedAt}, ${failReason}, ${spec.matchedTrades}, ${spec.t0Count})
  `;
  const bench = await sql<{ id: number }[]>`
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

// #987 — a free bench seat + a strong un-benched winner so rotateFirm's real replacement enroll can proceed.
async function seedReplacement(score = 1000): Promise<string> {
  await sql`
    INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
    VALUES (${MARKER + '_free_'} || gen_random_uuid()::text, 'I987-F-' || substr(gen_random_uuid()::text, 1, 8),
            'demo', true, 50000, 'bench')
  `;
  return seedWinner(score);
}

async function rotate(firm: string): Promise<{ retirements: Array<{ bench_row_id: number }>; rowErrors: string[] }> {
  const mod = await import('../refresh_bench.ts');
  const summary = mod.freshSummary(rotateOpts(firm));
  await mod.runRotate(sql as never, rotateOpts(firm), summary as never);
  return summary as unknown as { retirements: Array<{ bench_row_id: number }>; rowErrors: string[] };
}

describe('#987 rotation immunity', () => {
  test('manual cohort picker excludes promoted occupants and inactive accounts, retaining genuine free seats', async () => {
    const { loadEligibleVerificationSeats } = await import('../refresh_bench.ts');
    const firm = uniqueFirm('picker');
    await seedFirm(firm);
    const promoted = await seedSeat(firm, { executionStatus: 'execution_verified', matchedTrades: 12, t0Count: 0, ageDays: 10, score: 1 });
    await sql`UPDATE forward_test_bench SET status='retired', retired_at=now(), retire_reason='rotated_out'
      WHERE id=${promoted.benchId}`;
    await sql`UPDATE live_strategies SET role='live' WHERE winner_id=${promoted.winnerId}`;
    await seedSeat(firm, { executionStatus: 'pending', matchedTrades: 0, t0Count: 0, ageDays: 1, score: 1 });
    const free = await sql`INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
      VALUES (${MARKER + '_free'}, 'I987-free', 'demo', true, 50000, 'bench') RETURNING id`;
    await sql`INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
      VALUES (${MARKER + '_inactive'}, 'I987-inactive', 'demo', false, 50000, 'bench'),
             (${MARKER + '_master'}, 'I987-master', 'demo', true, 50000, 'copy_master')`;
    expect((await loadEligibleVerificationSeats(sql as never, MARKER)).map(row => row.id))
      .toEqual([free[0].id]);
    expect(await loadEligibleVerificationSeats(sql as never, 'not-a-fixture-account')).toEqual([]);
  });

  test('protects a viable final contributor, never failed/rejected/degraded or incomplete pools', async () => {
    const { benchSeatAccruing } = await import('../refresh_bench.ts');
    const firm = uniqueFirm('near');
    await seedFirm(firm);
    // Six matches in 35 days fails the original 21-day forecast but can reach
    // ten within 90 days; the pool already has two independent verified seats.
    const candidate = await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 6, t0Count: 0, ageDays: 35, score: 0.01 });
    const key = `${MARKER}|standard|limit_scalp|wide`;
    await sql`UPDATE winners SET edge_status='edge_validated', assignment_eligible=true WHERE id=${candidate.winnerId}`;
    await sql`UPDATE live_strategies SET archetype_key=${key} WHERE winner_id=${candidate.winnerId}`;
    await sql`INSERT INTO archetype_verdicts (archetype_key, status, pooled_matched, pooled_t0,
      pooled_regimes, distinct_seats, verified_seats, every_contributor_t0_zero, source_run_at, execution_fingerprint)
      VALUES (${key}, 'archetype_unverified', 37, 0, 2, 3, 2, true, now(), 'issue987-test')`;
    const snapshot = await sql`INSERT INTO archetype_catalog_snapshots
      (snapshot_hash, catalog_schema_version, key_schema_version, fingerprint_schema_version,
       baseline_version, baseline_denominator, current_denominator, denominator_delta,
       reconciliation, source_versions, is_current)
      VALUES (${firm}, 'catalog/v1', 'archetype-key/v1', 'execution-fingerprint/v1',
        'test', 1, 1, 0, '{}', '{}', true) RETURNING id`;
    await sql`INSERT INTO archetype_catalog_targets
      (snapshot_id, target_id, archetype_key, key_schema_version, execution_fingerprint,
       fingerprint_schema_version, lifecycle_status, lane, target_identity,
       strategy_type_id, instrument_id, contract_scale, bracket_band)
      VALUES (${snapshot[0].id}, ${firm}, ${key}, 'archetype-key/v1', 'issue987-test',
        'execution-fingerprint/v1', 'certifying', 1,
        ${sql.json({ strategy_type_id: STRATEGY_TYPE, instrument_id: 'NQ.v.0', contract_scale: 'standard', bracket_band: 'wide' })},
        ${STRATEGY_TYPE}, 'NQ.v.0', 'standard', 'wide')`;
    const protectedNow = async () => {
      const result = await sql`SELECT ${benchSeatAccruing(sql as never)} AS protected
        FROM forward_test_bench WHERE id=${candidate.benchId}`;
      return result[0].protected;
    };
    expect(await protectedNow()).toBe(true);
    for (const column of ['execution_fingerprint', 'key_schema_version', 'fingerprint_schema_version']) {
      const original = await sql`SELECT ${sql(column)} AS value FROM archetype_verdicts WHERE archetype_key=${key}`;
      await sql`UPDATE archetype_verdicts SET ${sql({ [column]: 'superseded' })} WHERE archetype_key=${key}`;
      expect(await protectedNow()).toBe(false);
      await sql`UPDATE archetype_verdicts SET ${sql({ [column]: original[0].value })} WHERE archetype_key=${key}`;
    }
    await sql`UPDATE archetype_catalog_snapshots SET is_current=false WHERE id=${snapshot[0].id}`;
    expect(await protectedNow()).toBe(false);
    await sql`UPDATE archetype_catalog_snapshots SET is_current=true WHERE id=${snapshot[0].id}`;
    await sql`UPDATE winners SET assignment_eligible=false WHERE id=${candidate.winnerId}`;
    expect(await protectedNow()).toBe(false);
    await sql`UPDATE winners SET assignment_eligible=true, edge_status='edge_rejected' WHERE id=${candidate.winnerId}`;
    expect(await protectedNow()).toBe(false);
    await sql`UPDATE winners SET edge_status='edge_validated' WHERE id=${candidate.winnerId}`;
    for (const state of [
      { verified_seats: 1, pooled_regimes: 2, pooled_matched: 37, every_contributor_t0_zero: true },
      { verified_seats: 2, pooled_regimes: 1, pooled_matched: 37, every_contributor_t0_zero: true },
      { verified_seats: 2, pooled_regimes: 2, pooled_matched: 19, every_contributor_t0_zero: true },
      { verified_seats: 2, pooled_regimes: 2, pooled_matched: 37, every_contributor_t0_zero: false },
    ]) {
      await sql`UPDATE archetype_verdicts SET ${sql(state)} WHERE archetype_key=${key}`;
      expect(await protectedNow()).toBe(false);
    }
    await sql`UPDATE archetype_verdicts SET verified_seats=2, pooled_regimes=2,
      pooled_matched=37, every_contributor_t0_zero=true WHERE archetype_key=${key}`;
    await sql`UPDATE live_strategies SET execution_status='exec_failed', fail_reason='test'
      WHERE winner_id=${candidate.winnerId}`;
    expect(await protectedNow()).toBe(false);
    await sql`UPDATE live_strategies SET execution_status='verifying', fail_reason=NULL, t0_count=1
      WHERE winner_id=${candidate.winnerId}`;
    expect(await protectedNow()).toBe(false);
    await sql`UPDATE live_strategies SET t0_count=0 WHERE winner_id=${candidate.winnerId}`;
    await sql`UPDATE forward_test_bench SET enrolled_at=now()-interval '60 days' WHERE id=${candidate.benchId}`;
    expect(await protectedNow()).toBe(false);
  });

  test('protects an on-pace accruing worst seat and rotates a non-immune seat instead', async () => {
    const firm = uniqueFirm('a');
    await seedFirm(firm);
    // Accruing seat has the LOWEST forward_score (would sort as worst) but is on-pace + clean → immune.
    const accruing = await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 8, t0Count: 0, ageDays: 10, score: 0.01 });
    const ordinary = await seedSeat(firm, { executionStatus: 'pending', matchedTrades: 3, t0Count: 0, ageDays: 10, score: 0.02 });
    for (let i = 0; i < 3; i += 1) await seedSeat(firm, { executionStatus: 'pending', matchedTrades: 3, t0Count: 0, ageDays: 10, score: 0.5 + i });
    await seedReplacement();

    const summary = await rotate(firm);

    const rows = await sql<{ id: number; status: string; retire_reason: string | null }[]>`
      SELECT id, status, retire_reason FROM forward_test_bench WHERE id IN (${accruing.benchId}, ${ordinary.benchId}) ORDER BY id
    `;
    expect(summary.retirements.map((row) => row.bench_row_id)).toContain(ordinary.benchId);
    expect(summary.retirements.map((row) => row.bench_row_id)).not.toContain(accruing.benchId);
    expect(rows.find((row) => row.id === accruing.benchId)).toMatchObject({ status: 'testing', retire_reason: null });
    expect(rows.find((row) => row.id === ordinary.benchId)).toMatchObject({ status: 'retired', retire_reason: 'rotated_out' });
  });

  test('evicts a worst seat below the accrual floor (rotation still fills from non-immune pool)', async () => {
    const firm = uniqueFirm('b');
    await seedFirm(firm);
    const worst = await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 3, t0Count: 0, ageDays: 10, score: 0.01 });
    for (let i = 0; i < 4; i += 1) await seedSeat(firm, { executionStatus: 'pending', matchedTrades: 3, t0Count: 0, ageDays: 10, score: 0.5 + i });
    await seedReplacement();

    await rotate(firm);

    const row = await sql<{ status: string; retire_reason: string | null }[]>`
      SELECT status, retire_reason FROM forward_test_bench WHERE id = ${worst.benchId}
    `;
    expect(row[0]).toEqual({ status: 'retired', retire_reason: 'rotated_out' });
  });

  test('evicts a stalled seat whose on-pace projection misses the target', async () => {
    const firm = uniqueFirm('c');
    await seedFirm(firm);
    // matched=5 at 60d → 5*(1+21/60)=6.75 < 10 → NOT on-pace → evictable despite matched>=floor.
    const stalled = await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 5, t0Count: 0, ageDays: 60, score: 0.01 });
    for (let i = 0; i < 4; i += 1) await seedSeat(firm, { executionStatus: 'pending', matchedTrades: 3, t0Count: 0, ageDays: 10, score: 0.5 + i });
    await seedReplacement();

    await rotate(firm);

    const row = await sql<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${stalled.benchId}`;
    expect(row[0].status).toBe('retired');
  });

  test('benchSeatAccruing selects only on-pace clean accruers — excludes t0/failed/stalled/below-floor/verified', async () => {
    const mod = await import('../refresh_bench.ts');
    const firm = uniqueFirm('d');
    await seedFirm(firm);
    const onPace = await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 8, t0Count: 0, ageDays: 10, score: 0.03 });
    const t0 = await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 8, t0Count: 2, ageDays: 10, score: 0.01 });
    const failed = await seedSeat(firm, { executionStatus: 'exec_failed', matchedTrades: 8, t0Count: 0, ageDays: 10, score: 0.02 });
    const belowFloor = await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 3, t0Count: 0, ageDays: 5, score: 0.04 });
    const stalled = await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 5, t0Count: 0, ageDays: 60, score: 0.05 });
    const verified = await seedSeat(firm, { executionStatus: 'execution_verified', matchedTrades: 12, t0Count: 0, ageDays: 10, score: 0.06 });

    const accruing = await sql<{ id: number }[]>`
      SELECT id FROM forward_test_bench
       WHERE firm = ${firm} AND ${mod.benchSeatAccruing(sql as never)} ORDER BY id
    `;
    const ids = accruing.map((row) => row.id);
    expect(ids).toEqual([onPace.benchId]);
    for (const excluded of [t0, failed, belowFloor, stalled, verified]) {
      expect(ids).not.toContain(excluded.benchId);
    }
  });

  test('releases the oldest overflow seat through the 60% pressure valve', async () => {
    const firm = uniqueFirm('e');
    await seedFirm(firm);
    // 4 on-pace accruers (>60% of 5) — cap = floor(0.6*5)=3, so the single OLDEST loses immunity.
    const oldest = await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 15, t0Count: 0, ageDays: 20, score: 0.01 });
    for (let i = 0; i < 3; i += 1) await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 15, t0Count: 0, ageDays: 10 + i, score: 0.02 + i });
    await seedSeat(firm, { executionStatus: 'pending', matchedTrades: 3, t0Count: 0, ageDays: 5, score: 0.9 });
    await seedReplacement();

    const summary = await rotate(firm);

    const row = await sql<{ status: string; retire_reason: string | null }[]>`
      SELECT status, retire_reason FROM forward_test_bench WHERE id = ${oldest.benchId}
    `;
    expect(row[0]).toEqual({ status: 'retired', retire_reason: 'rotated_out' });
    expect(summary.rowErrors.some((message) => message.includes('pressure valve'))).toBe(true);
  });

  test('cap denominator is testing-only: graduated seats do not inflate the immune cap', async () => {
    // 3 testing seats, all on-pace accruing-immune, + 2 graduated seats. With a testing-only
    // denominator: cap = floor(0.6*3) = 1, so 3 > 1 → 2 oldest released as valve (bench cannot
    // freeze). If the cap wrongly used testing+graduated (=5 → cap 3), 3 !> 3 → valve empty → all
    // 3 testing seats immune → frozen. This asserts the corrected testing-only denominator.
    const firm = uniqueFirm('g');
    await seedFirm(firm);
    const oldest = await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 15, t0Count: 0, ageDays: 30, score: 0.01 });
    await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 15, t0Count: 0, ageDays: 20, score: 0.02 });
    await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 15, t0Count: 0, ageDays: 10, score: 0.03 });
    // Two graduated seats (not rotation candidates; must not count toward the cap).
    for (let i = 0; i < 2; i += 1) {
      const g = await seedSeat(firm, { executionStatus: 'verifying', matchedTrades: 5, t0Count: 0, ageDays: 40, score: 1 + i });
      await sql`UPDATE forward_test_bench SET status='graduated', graduated_eval_at=now() WHERE id=${g.benchId}`;
    }
    await seedReplacement();

    const summary = await rotate(firm);

    expect(summary.rowErrors.some((m) => m.includes('pressure valve'))).toBe(true);
    // The oldest immune seat is released and becomes the rotation victim (it has the lowest score).
    const row = await sql<{ status: string; retire_reason: string | null }[]>`
      SELECT status, retire_reason FROM forward_test_bench WHERE id = ${oldest.benchId}
    `;
    expect(row[0]).toEqual({ status: 'retired', retire_reason: 'rotated_out' });
  });

  test('leaves #798/#799 verification graduation behavior intact', async () => {
    const mod = await import('../refresh_bench.ts');
    const firm = uniqueFirm('f');
    await seedFirm(firm);
    const verified = await seedSeat(firm, { executionStatus: 'execution_verified', matchedTrades: 20, t0Count: 0, ageDays: 10, score: 0.01 });

    const graduated = await mod.predicateGraduateEval(sql as never, { firm } as never);

    const row = await sql<{ status: string; graduated_eval_at: Date | null }[]>`
      SELECT status, graduated_eval_at FROM forward_test_bench WHERE id = ${verified.benchId}
    `;
    expect(graduated.map((result) => result.bench_row_id)).toContain(verified.benchId);
    expect(row[0].status).toBe('graduated');
    expect(row[0].graduated_eval_at).not.toBeNull();
  });
});
