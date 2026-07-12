/**
 * integration_enroll_verification_cohort.test.ts — verification_pin cohort enroll.
 *
 * Verifies the `enroll-verification-cohort` command (PR feat/verification-pin-cohort):
 *
 *   "enroll-verification-cohort --winners <a,b,c> --account-pattern <prefix> places each
 *    winner on a DISTINCT free bench sim_account, writing BOTH a forward_test_bench row AND
 *    a live_strategies row with verification_pin=true. Idempotent: a second identical run
 *    writes nothing new. Never touches a role='live' row."
 *
 * Runs against Docker postgres at 127.0.0.1:55432 (NOT dora prod). Uses a unique test-only
 * account-name prefix + firm slug so it does not collide with any real firm/account; cleans
 * up in afterAll.
 *
 * Anti-criterion: NEVER mutate the dora prod database.
 */

import { describe, expect, test, beforeAll, afterAll } from 'bun:test';
import { spawnSync } from 'node:child_process';
import postgres from 'postgres';

const TEST_DB_URL = 'postgres://ralph:ralph@127.0.0.1:55432/ralph';
const REFRESH_BENCH = 'scripts/refresh_bench.ts';
const TEST_FIRM = 'test-vpin-cohort';
const ACCOUNT_PREFIX = 'test_vpin_sa_';

if (!TEST_DB_URL.includes('55432')) {
  throw new Error('integration_enroll_verification_cohort.test.ts: refusing to run against non-fixture postgres');
}

let sql: ReturnType<typeof postgres>;
const seededWinnerIds: string[] = [];
const seededSimAccountIds: number[] = [];
const seededRunIds: string[] = [];

function runBun(args: string[], env: Record<string, string> = {}): { stdout: string; stderr: string; code: number } {
  const r = spawnSync('bun', [REFRESH_BENCH, ...args], {
    env: {
      ...process.env,
      TELEGRAM_BOT_TOKEN: '',
      TELEGRAM_CHAT_ID: '',
      DATABASE_URL: TEST_DB_URL,
      ...env,
    },
    encoding: 'utf8',
    timeout: 60_000,
  });
  return { stdout: r.stdout ?? '', stderr: r.stderr ?? '', code: r.status ?? -1 };
}

async function cleanup(): Promise<void> {
  try { await sql`DELETE FROM forward_test_bench WHERE firm = ${TEST_FIRM}`; } catch { /* ignore */ }
  if (seededSimAccountIds.length > 0) {
    try { await sql`DELETE FROM live_strategies WHERE sim_account_id = ANY(${seededSimAccountIds}::int[])`; } catch { /* ignore */ }
    try { await sql`DELETE FROM forward_test_bench WHERE sim_account_id = ANY(${seededSimAccountIds}::int[])`; } catch { /* ignore */ }
    try { await sql`DELETE FROM sim_accounts WHERE id = ANY(${seededSimAccountIds}::int[])`; } catch { /* ignore */ }
  }
  if (seededWinnerIds.length > 0) {
    try { await sql`DELETE FROM live_strategies WHERE winner_id = ANY(${seededWinnerIds}::uuid[])`; } catch { /* ignore */ }
    try { await sql`DELETE FROM forward_test_bench WHERE winner_id = ANY(${seededWinnerIds}::uuid[])`; } catch { /* ignore */ }
    try { await sql`DELETE FROM winners WHERE id = ANY(${seededWinnerIds}::uuid[])`; } catch { /* ignore */ }
  }
  if (seededRunIds.length > 0) {
    try { await sql`DELETE FROM runs WHERE id = ANY(${seededRunIds}::uuid[])`; } catch { /* ignore */ }
  }
  try { await sql`DELETE FROM forward_test_config WHERE firm = ${TEST_FIRM}`; } catch { /* ignore */ }
}

beforeAll(async () => {
  sql = postgres(TEST_DB_URL, { max: 5, idle_timeout: 5, connect_timeout: 5 });
  const tables = await sql`SELECT COUNT(*)::int AS n FROM information_schema.tables WHERE table_schema='public'`;
  if (tables[0].n < 30) {
    throw new Error(`Fixture postgres missing tables (only ${tables[0].n}); load dora schema dump first`);
  }
  // The migration column must be present for this test to be meaningful.
  const col = await sql`
    SELECT 1 FROM information_schema.columns
    WHERE table_name='forward_test_bench' AND column_name='verification_pin'
  `;
  if (col.length === 0) {
    throw new Error('verification_pin column missing — apply migrate_2026-06-09_verification_pin.sql to the fixture first');
  }
  await cleanup();

  // forward_test_config: a single enabled test firm so resolveVerificationCohortFirm picks it
  // when --firm is passed.
  await sql`
    INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots, enabled)
    VALUES (${TEST_FIRM}, 6, 2, 1, true)
    ON CONFLICT (firm) DO UPDATE
      SET target_bench_size = 6, enabled = true
  `;

  // Active instrument for the seeded winners (assertNoContractRoll / isInstrumentActive).
  const instr = await sql<{ active: boolean }[]>`SELECT active FROM instruments WHERE id = 'NQ.v.0'`;
  if (instr.length === 0) {
    await sql`
      INSERT INTO instruments (
        id, symbol, tick_size, tick_value, point_value, fee,
        slippage_ticks, slippage_pessimistic_ticks, active
      ) VALUES ('NQ.v.0', 'NQ', 0.25, 5.0, 20.0, 4.0, 1, 2, true)
      ON CONFLICT DO NOTHING
    `;
  } else if (instr[0].active !== true) {
    await sql`UPDATE instruments SET active = true WHERE id = 'NQ.v.0'`;
  }

  // 3 free bench seats matching the account prefix (distinct-seat assertion needs >=3).
  for (let i = 0; i < 3; i++) {
    const sa = await sql<{ id: number }[]>`
      INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
      VALUES (${ACCOUNT_PREFIX + i}, ${'TST-VPIN-' + String(i).padStart(3, '0')}, 'demo', true, 50000, 'bench')
      RETURNING id
    `;
    seededSimAccountIds.push(sa[0].id);
  }

  // 3 winners (validated, positive expectancy, backtest_end >14d old to clear lookahead).
  for (let i = 0; i < 3; i++) {
    const r = await sql<{ id: string }[]>`
      INSERT INTO runs (id, parameters, parameter_hash, backtest_start, backtest_end)
      VALUES (gen_random_uuid(), '{}'::jsonb, ${'test_vpin_hash_' + i + '_' + Date.now()},
              NOW() - INTERVAL '180 days', NOW() - INTERVAL '60 days')
      RETURNING id
    `;
    seededRunIds.push(r[0].id);
    const w = await sql<{ id: string }[]>`
      INSERT INTO winners (
        id, run_id, strategy_type_id, instrument_id, parameters,
        net_profit, trials_at_discovery, status, apex_potential_score, trades_per_tradeable_day
      ) VALUES (
        gen_random_uuid(), ${r[0].id}, 'orb', 'NQ.v.0', '{}'::jsonb,
        5000, 100, 'validated', ${9000 - i}, 2.0
      )
      RETURNING id
    `;
    seededWinnerIds.push(w[0].id);
  }
});

afterAll(async () => {
  await cleanup();
  try { await sql.end({ timeout: 5 }); } catch { /* ignore */ }
});

describe('enroll-verification-cohort', () => {
  test('places 3 winners on 3 distinct seats, pin=true on both tables, idempotent, never live', async () => {
    const winnersArg = seededWinnerIds.join(',');

    // ── first run: enroll the cohort ──
    const r1 = runBun([
      'enroll-verification-cohort',
      '--firm', TEST_FIRM,
      '--winners', winnersArg,
      '--account-pattern', ACCOUNT_PREFIX,
    ]);
    if (r1.code !== 0) {
      // eslint-disable-next-line no-console
      console.error('cohort run1 stdout:', r1.stdout, '\nstderr:', r1.stderr);
    }
    expect(r1.code).toBe(0);

    // forward_test_bench: exactly 3 pinned rows, one per seeded winner.
    const bench = await sql<{ winner_id: string; sim_account_id: number; verification_pin: boolean; status: string }[]>`
      SELECT winner_id::text, sim_account_id, verification_pin, status
      FROM forward_test_bench
      WHERE winner_id = ANY(${seededWinnerIds}::uuid[])
      ORDER BY sim_account_id
    `;
    expect(bench.length).toBe(3);
    expect(bench.every((b) => b.verification_pin === true)).toBe(true);
    expect(bench.every((b) => b.status === 'testing')).toBe(true);
    // distinct seats — no two cohort winners collide on one seat.
    expect(new Set(bench.map((b) => b.sim_account_id)).size).toBe(3);
    expect(new Set(bench.map((b) => b.winner_id)).size).toBe(3);

    // live_strategies: exactly 3 pinned bench rows with the cohort defaults.
    const live = await sql<{
      winner_id: string; sim_account_id: number; verification_pin: boolean;
      role: string; is_enabled: boolean; execution_status: string; max_positions: number;
    }[]>`
      SELECT winner_id::text, sim_account_id, verification_pin, role, is_enabled,
             execution_status, max_positions
      FROM live_strategies
      WHERE winner_id = ANY(${seededWinnerIds}::uuid[])
      ORDER BY sim_account_id
    `;
    expect(live.length).toBe(3);
    expect(live.every((l) => l.verification_pin === true)).toBe(true);
    expect(live.every((l) => l.role === 'bench')).toBe(true);
    expect(live.every((l) => l.is_enabled === true)).toBe(true);
    expect(live.every((l) => l.execution_status === 'pending')).toBe(true);
    expect(live.every((l) => Number(l.max_positions) === 1)).toBe(true);
    // CRITICAL: the command must NEVER write a role='live' row for the cohort.
    expect(live.every((l) => l.role !== 'live')).toBe(true);

    // ── second run: identical args → idempotent, writes nothing new ──
    const r2 = runBun([
      'enroll-verification-cohort',
      '--firm', TEST_FIRM,
      '--winners', winnersArg,
      '--account-pattern', ACCOUNT_PREFIX,
    ]);
    expect(r2.code).toBe(0);
    expect(r2.stdout).toContain('already_pinned_enrolled');

    const benchAfter = await sql<{ n: number }[]>`
      SELECT COUNT(*)::int AS n FROM forward_test_bench WHERE winner_id = ANY(${seededWinnerIds}::uuid[])
    `;
    const liveAfter = await sql<{ n: number }[]>`
      SELECT COUNT(*)::int AS n FROM live_strategies WHERE winner_id = ANY(${seededWinnerIds}::uuid[])
    `;
    expect(benchAfter[0].n).toBe(3);
    expect(liveAfter[0].n).toBe(3);
  });

  test('refuses with exit 2 when --winners is empty', async () => {
    const r = runBun(['enroll-verification-cohort', '--firm', TEST_FIRM, '--account-pattern', ACCOUNT_PREFIX]);
    expect(r.code).toBe(2);
    expect(r.stderr).toContain('--winners');
  });

  // Regression for PR #555 silent-failure-hunter F1/F2: a run where a requested winner
  // cannot be seated must report a loud aggregate tally + exit non-zero, NOT exit 0.
  test('exits non-zero with INCOMPLETE + SUMMARY when a requested winner cannot be seated', async () => {
    const bogus = '00000000-0000-0000-0000-0000000000ff'; // not a real winner → snapshot null → skipped
    const r = runBun([
      'enroll-verification-cohort',
      '--firm', TEST_FIRM,
      '--winners', bogus,
      '--account-pattern', ACCOUNT_PREFIX,
    ]);
    expect(r.code).not.toBe(0);
    expect(r.stdout).toContain('verification-cohort SUMMARY requested=1 enrolled=0');
    expect(r.stderr).toContain('INCOMPLETE');
  });
});
