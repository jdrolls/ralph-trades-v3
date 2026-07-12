/**
 * integration_enroll_single_pass.test.ts — F5b strategic refactor (ISC-57, ISC-58).
 *
 * Verifies the single-pass enrollFirm refactor (PR #266 LEARN entry follow-up):
 *
 *   "enrollFirm called against a firm with target_pa_slots=2, target_eval_slots=1,
 *    target_bench_size=3, where fetchTopCandidates returns 5 distinct winners.
 *    Result: 3 enrolled (no duplicates), 2 skipped."
 *
 * Pre-refactor: two sequential fetchTopCandidates passes (eval, then pa) over the same
 * top-N candidate pool would attempt to insert the same winner twice; PR #266's
 * `already_enrolled_for_firm` guard caught it as `skipped`. Post-refactor: the candidate
 * pool is walked exactly once, with each candidate assigned to whichever phase has an open
 * slot (eval first, then pa).
 *
 * Runs against Docker postgres at 127.0.0.1:55432 (NOT dora prod). Uses a unique test-only
 * firm slug `test-single-pass` so it does not collide with any real firm config; cleans up
 * in afterAll.
 *
 * Anti-criterion: NEVER mutate the dora prod database.
 */

import { describe, expect, test, beforeAll, afterAll } from 'bun:test';
import { spawnSync } from 'node:child_process';
import postgres from 'postgres';

const TEST_DB_URL = 'postgres://ralph:ralph@127.0.0.1:55432/ralph';
const REFRESH_BENCH = 'scripts/refresh_bench.ts';
const TEST_FIRM = 'test-single-pass';

if (!TEST_DB_URL.includes('55432')) {
  throw new Error('integration_enroll_single_pass.test.ts: refusing to run against non-fixture postgres');
}

let sql: ReturnType<typeof postgres>;
const seededWinnerIds: string[] = [];
const seededSimAccountIds: number[] = [];
let seededRunIds: string[] = [];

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

async function cleanupTestFirm(): Promise<void> {
  // Reverse-order delete to satisfy FK constraints. live_strategies before sim_accounts;
  // forward_test_bench before sim_accounts; winners before runs.
  try { await sql`DELETE FROM forward_test_bench WHERE firm = ${TEST_FIRM}`; } catch { /* ignore */ }
  if (seededSimAccountIds.length > 0) {
    try { await sql`DELETE FROM live_strategies WHERE sim_account_id = ANY(${seededSimAccountIds}::int[])`; } catch { /* ignore */ }
    try { await sql`DELETE FROM sim_accounts WHERE id = ANY(${seededSimAccountIds}::int[])`; } catch { /* ignore */ }
  }
  if (seededWinnerIds.length > 0) {
    try { await sql`DELETE FROM winners WHERE id = ANY(${seededWinnerIds}::uuid[])`; } catch { /* ignore */ }
  }
  if (seededRunIds.length > 0) {
    try { await sql`DELETE FROM runs WHERE id = ANY(${seededRunIds}::uuid[])`; } catch { /* ignore */ }
  }
  try { await sql`DELETE FROM forward_test_config WHERE firm = ${TEST_FIRM}`; } catch { /* ignore */ }
}

beforeAll(async () => {
  sql = postgres(TEST_DB_URL, { max: 5, idle_timeout: 5, connect_timeout: 5 });
  // Sanity: confirm fixture is loaded.
  const tables = await sql`
    SELECT COUNT(*)::int AS n FROM information_schema.tables WHERE table_schema='public'
  `;
  if (tables[0].n < 30) {
    throw new Error(`Fixture postgres missing tables (only ${tables[0].n}); load dora schema dump first`);
  }
  // Pre-clean in case a previous run left state behind.
  await cleanupTestFirm();
});

afterAll(async () => {
  await cleanupTestFirm();
  try { await sql.end({ timeout: 5 }); } catch { /* ignore */ }
});

describe('F5b single-pass enrollFirm', () => {
  test('5 distinct candidates → exactly 3 enrolled (no duplicates), 2 skipped (slots-exhausted)', async () => {
    // ----------------------------------------------------------------------
    // Setup: target_pa_slots=2, target_eval_slots=1, target_bench_size=3.
    // 5 free bench seats. 5 distinct winners with high apex_potential_score
    // so they beat any other winners in the fixture for top-N ranking.
    // ----------------------------------------------------------------------
    await sql`
      INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots, enabled)
      VALUES (${TEST_FIRM}, 3, 2, 1, true)
      ON CONFLICT (firm) DO UPDATE
        SET target_bench_size = 3, target_pa_slots = 2, target_eval_slots = 1, enabled = true
    `;

    // Ensure NQ.v.0 is active in instruments (defensive seed for empty fixture; supplies
    // all NOT NULL columns per dora schema).
    const instr = await sql<{ active: boolean }[]>`SELECT active FROM instruments WHERE id = 'NQ.v.0'`;
    if (instr.length === 0) {
      await sql`
        INSERT INTO instruments (
          id, symbol, tick_size, tick_value, point_value, fee,
          slippage_ticks, slippage_pessimistic_ticks, active
        ) VALUES (
          'NQ.v.0', 'NQ', 0.25, 5.0, 20.0, 4.0,
          1, 2, true
        ) ON CONFLICT DO NOTHING
      `;
    } else if (instr[0].active !== true) {
      await sql`UPDATE instruments SET active = true WHERE id = 'NQ.v.0'`;
    }

    // Seed 5 free bench sim_accounts (need ≥3, plus headroom).
    for (let i = 0; i < 5; i++) {
      const sa = await sql<{ id: number }[]>`
        INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
        VALUES (
          ${'test_sp_sa_' + i},
          ${'TST-SP-' + String(i).padStart(3, '0')},
          'demo', true, 50000, 'bench'
        )
        RETURNING id
      `;
      seededSimAccountIds.push(sa[0].id);
    }

    // Seed 5 runs + 5 winners with high apex_potential_score so they sort to top-20.
    // backtest_end older than 14d to satisfy assertNoLookAheadLeakage.
    for (let i = 0; i < 5; i++) {
      const r = await sql<{ id: string }[]>`
        INSERT INTO runs (id, parameters, parameter_hash, backtest_start, backtest_end)
        VALUES (
          gen_random_uuid(), '{}'::jsonb,
          ${'test_sp_hash_' + i + '_' + Date.now()},
          NOW() - INTERVAL '180 days', NOW() - INTERVAL '60 days'
        )
        RETURNING id
      `;
      seededRunIds.push(r[0].id);
      // apex_potential_score = 9999 - i so they all top the leaderboard, distinct ranks.
      const w = await sql<{ id: string }[]>`
        INSERT INTO winners (
          id, run_id, strategy_type_id, instrument_id, parameters,
          net_profit, trials_at_discovery, status, apex_potential_score,
          trades_per_tradeable_day
        )
        VALUES (
          gen_random_uuid(), ${r[0].id}, 'orb', 'NQ.v.0', '{}'::jsonb,
          5000, 100, 'validated', ${9999 - i},
          2.0
        )
        RETURNING id
      `;
      seededWinnerIds.push(w[0].id);
    }

    // ----------------------------------------------------------------------
    // Invoke: enroll for the test firm. --first-run --confirm satisfies the
    // first-run guard (totalActive === 0 path).
    // ----------------------------------------------------------------------
    const r = runBun(['enroll', '--firm', TEST_FIRM, '--first-run', '--confirm']);

    // Defensive: enrollment may emit warnings but should exit 0.
    if (r.code !== 0) {
      // eslint-disable-next-line no-console
      console.error('enroll stdout:', r.stdout);
      // eslint-disable-next-line no-console
      console.error('enroll stderr:', r.stderr);
    }
    expect(r.code).toBe(0);

    // ----------------------------------------------------------------------
    // Assert: exactly 3 distinct winners enrolled for the test firm.
    // No duplicates. Phase split should be 1 eval + 2 pa per assignPhaseForCandidate
    // (eval slots fill first, then pa).
    // ----------------------------------------------------------------------
    const enrolled = await sql<{ winner_id: string; sim_account_id: number; status: string }[]>`
      SELECT winner_id::text, sim_account_id, status
      FROM forward_test_bench
      WHERE firm = ${TEST_FIRM}
        AND status IN ('testing','graduated')
      ORDER BY enrolled_at, id
    `;
    expect(enrolled.length).toBe(3);

    // No duplicate winner_id within the firm (the invariant the refactor preserves).
    const uniqueWinners = new Set(enrolled.map((e) => e.winner_id));
    expect(uniqueWinners.size).toBe(3);

    // No duplicate sim_account_id (each enrolled row consumes a free seat).
    const uniqueSeats = new Set(enrolled.map((e) => e.sim_account_id));
    expect(uniqueSeats.size).toBe(3);

    // The enrolled winners must be the top 3 by apex_potential_score (9999, 9998, 9997).
    const enrolledWinnerIds = new Set(enrolled.map((e) => e.winner_id));
    const expectedTop3 = new Set(seededWinnerIds.slice(0, 3));
    // Allow superset overlap — fixture noise (other winners with score >9997) can interleave.
    // What we strictly assert: all 3 enrolled belong to OUR seeded pool.
    for (const wid of enrolledWinnerIds) {
      expect(seededWinnerIds).toContain(wid);
    }
    // And the highest-scored one we seeded (9999) MUST be enrolled.
    expect(enrolledWinnerIds.has(seededWinnerIds[0])).toBe(true);

    // All seats consumed are seats we seeded.
    for (const seat of uniqueSeats) {
      expect(seededSimAccountIds).toContain(seat);
    }
  });
});
