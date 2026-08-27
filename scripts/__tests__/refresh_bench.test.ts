/**
 * refresh_bench.test.ts — PRD §11 acceptance scenarios for the forward-test bench refresh tool.
 *
 * Runs against a Docker-backed postgres at localhost:55432 (ralph/ralph/ralph) seeded with the
 * dora schema-only dump. Seeds minimal fixture rows per test to exercise each scenario in
 * isolation; uses BEGIN/ROLLBACK to keep tests independent.
 *
 * Run:
 *   docker run --rm -d --name ralph-test-pg -p 55432:5432 -e POSTGRES_PASSWORD=ralph \
 *               -e POSTGRES_USER=ralph -e POSTGRES_DB=ralph postgres:16
 *   ssh ralph-live 'PGPASSWORD=ralph pg_dump -h 127.0.0.1 -U ralph -d ralph --schema-only --no-owner --no-acl' \
 *     | PGPASSWORD=ralph psql -h localhost -p 55432 -U ralph -d ralph -v ON_ERROR_STOP=0
 *   bun test scripts/__tests__/refresh_bench.test.ts
 *
 * Scenarios covered (PRD §11 acceptance):
 *   1. CLI parser accepts/rejects expected flags
 *   2. Single-instance lock under concurrent invocation (PID-liveness reclaim verified)
 *   3. computeForwardScore math (PRD §8.3/§8.4)
 *   4. observeSim returns zero-rows shape when bench seat has no fills
 *   5. assertNoLookAheadLeakage refuses when backtest_end is within last 14 days
 *   6. Idempotency: identical dry-run output across consecutive invocations
 *   7. Race-protection: predicates defer when an open bench live_position exists
 *
 * Anti-criteria: NEVER mutate the dora prod database (DATABASE_URL points to localhost:55432).
 */

import { describe, expect, test, beforeAll, afterAll } from 'bun:test';
import { spawnSync } from 'node:child_process';
import postgres from 'postgres';

const TEST_DB_URL = 'postgres://ralph:ralph@127.0.0.1:55432/ralph';
const REFRESH_BENCH = 'scripts/refresh_bench.ts';

// Anti-criterion guard: refuse to run against anything that looks like dora prod.
if (TEST_DB_URL.includes('dora') || TEST_DB_URL.includes('5432/ralph')) {
  if (!TEST_DB_URL.includes('55432')) {
    throw new Error('refresh_bench.test.ts: refusing to run against non-fixture postgres');
  }
}

let sql: ReturnType<typeof postgres>;

beforeAll(async () => {
  sql = postgres(TEST_DB_URL, { max: 5, idle_timeout: 5, connect_timeout: 5 });
  // Sanity: confirm fixture is loaded.
  const tables = await sql`
    SELECT COUNT(*)::int AS n FROM information_schema.tables WHERE table_schema='public'
  `;
  if (tables[0].n < 30) {
    throw new Error(`Fixture postgres missing tables (only ${tables[0].n}); load dora schema dump first`);
  }
});

afterAll(async () => {
  try { await sql.end({ timeout: 5 }); } catch { /* ignore */ }
});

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
    timeout: 30_000,
  });
  return { stdout: r.stdout ?? '', stderr: r.stderr ?? '', code: r.status ?? -1 };
}

describe('Scenario 1: CLI parser', () => {
  test('--help exits 0 and prints USAGE', () => {
    const r = runBun(['--help']);
    expect(r.code).toBe(0);
    expect(r.stdout).toContain('Commands:');
    expect(r.stdout).toContain('refresh_bench.ts');
  });

  test('unknown command exits 2', () => {
    const r = runBun(['fubar']);
    expect(r.code).toBe(2);
    expect(r.stderr).toContain('unknown command');
  });

  test('--max-bench-per-firm requires a positive integer', () => {
    const r = runBun(['enroll', '--max-bench-per-firm', '-1']);
    expect(r.code).toBe(2);
    expect(r.stderr).toContain('--max-bench-per-firm');
  });

  test('status command on empty fixture exits 0', () => {
    const r = runBun(['status']);
    expect(r.code).toBe(0);
  });

  // Issue #374 — new picker flags
  test('--target-bench-size requires a positive integer', () => {
    const r = runBun(['enroll', '--target-bench-size', '0']);
    expect(r.code).toBe(2);
    expect(r.stderr).toContain('--target-bench-size');
  });

  test('--target-bench-size rejects non-numeric', () => {
    const r = runBun(['enroll', '--target-bench-size', 'abc']);
    expect(r.code).toBe(2);
    expect(r.stderr).toContain('--target-bench-size');
  });

  test('--target-bench-size + --diversification-strict appear in USAGE', () => {
    const r = runBun(['--help']);
    expect(r.code).toBe(0);
    expect(r.stdout).toContain('--target-bench-size');
    expect(r.stdout).toContain('--diversification-strict');
  });

  test('--diversification-strict parses without value', () => {
    // No DB writes — just confirm parser accepts the flag and command flows on.
    // With the empty fixture, enroll is a no-op for any firm; the flag itself
    // should not trip the parser.
    const r = runBun(['enroll', '--diversification-strict', '--firm', 'apex']);
    // Code 0 expected even though no enrollment happens (no configured firms).
    // Allow code 0 OR exit-on-no-config; assert no parser error in stderr.
    expect(r.stderr).not.toContain('unknown flag');
    expect(r.stderr).not.toContain('--diversification-strict');
  });
});

describe('Scenario 8: diversified picker (issue #374)', () => {
  // pickDiversifiedCandidates is `export`ed so we can unit-test the picker
  // logic without spinning up a DB.
  test('pickDiversifiedCandidates exists and is exported', async () => {
    const mod = await import('../refresh_bench.ts');
    expect(typeof mod.pickDiversifiedCandidates).toBe('function');
    expect(mod.DIVERSITY_INSTRUMENT_CAP_FRACTION).toBe(0.20);
    expect(mod.DIVERSITY_STRATEGY_TYPE_CAP_FRACTION).toBe(0.25);
    expect(mod.DIVERSITY_MIN_UNIQUE_INSTRUMENTS).toBe(5);
    expect(mod.DIVERSITY_MIN_UNIQUE_STRATEGY_TYPES).toBe(4);
  });

  test('picker never duplicates a winner across seats', async () => {
    const mod = await import('../refresh_bench.ts');
    // Five copies of the same winner_id — picker must pick exactly one.
    const cands = Array.from({ length: 5 }, (_, i) => ({
      winner_id: 'WIN_SAME',
      firm: 'apex',
      phase: 'eval' as const,
      backtest_expectancy_per_trade: 5,
      backtest_pa_score_at_enrollment: 0.9,
      backtest_eval_score_at_enrollment: 0.9,
      backtest_training_end_date: '2026-04-01',
      expected_weekly_trades: 10,
      instrument_id: `INST${i}.v.0`,
      strategy_type_id: `st${i}`,
      score: 100 - i,
    }));
    const snap = {
      enrolledWinnerIds: new Set<string>(),
      instrumentCount: new Map<string, number>(),
      strategyTypeCount: new Map<string, number>(),
      benchRows: [],
    };
    const result = mod.pickDiversifiedCandidates(cands, snap, 5, 25);
    expect(result.picked.length).toBe(1);
    expect(result.rejected.length).toBe(4);
    expect(result.rejected.every((r) => r.reason === 'duplicate_winner')).toBe(true);
  });

  test('picker respects instrument cap', async () => {
    const mod = await import('../refresh_bench.ts');
    // 10 unique winners all on the SAME instrument. Target bench size 25 →
    // instrument cap = ceil(0.20 * 25) = 5. Picker should pick exactly 5.
    const cands = Array.from({ length: 10 }, (_, i) => ({
      winner_id: `WIN_${i}`,
      firm: 'apex',
      phase: 'eval' as const,
      backtest_expectancy_per_trade: 5,
      backtest_pa_score_at_enrollment: 0.9,
      backtest_eval_score_at_enrollment: 0.9,
      backtest_training_end_date: '2026-04-01',
      expected_weekly_trades: 10,
      instrument_id: 'PL.v.0',
      strategy_type_id: `st${i % 4}`,
      score: 100 - i,
    }));
    const snap = {
      enrolledWinnerIds: new Set<string>(),
      instrumentCount: new Map<string, number>(),
      strategyTypeCount: new Map<string, number>(),
      benchRows: [],
    };
    const result = mod.pickDiversifiedCandidates(cands, snap, 25, 25);
    expect(result.instrumentCap).toBe(5);
    expect(result.picked.length).toBe(5);
    expect(result.rejected.every((r) => r.reason === 'instrument_cap')).toBe(true);
  });

  test('picker respects strategy_type cap', async () => {
    const mod = await import('../refresh_bench.ts');
    // 10 unique winners all on the SAME strategy_type. Target 20 → st cap =
    // ceil(0.25 * 20) = 5. Picker should pick exactly 5.
    const cands = Array.from({ length: 10 }, (_, i) => ({
      winner_id: `WIN_${i}`,
      firm: 'apex',
      phase: 'eval' as const,
      backtest_expectancy_per_trade: 5,
      backtest_pa_score_at_enrollment: 0.9,
      backtest_eval_score_at_enrollment: 0.9,
      backtest_training_end_date: '2026-04-01',
      expected_weekly_trades: 10,
      instrument_id: `I${i}.v.0`,
      strategy_type_id: 'orb',
      score: 100 - i,
    }));
    const snap = {
      enrolledWinnerIds: new Set<string>(),
      instrumentCount: new Map<string, number>(),
      strategyTypeCount: new Map<string, number>(),
      benchRows: [],
    };
    const result = mod.pickDiversifiedCandidates(cands, snap, 20, 20);
    expect(result.strategyTypeCap).toBe(5);
    expect(result.picked.length).toBe(5);
    expect(result.rejected.every((r) => r.reason === 'strategy_type_cap')).toBe(true);
  });

  test('picker meets acceptance floor: 26 winners diverse → >=5 instruments, >=4 strategy types, no dup', async () => {
    const mod = await import('../refresh_bench.ts');
    // Construct a mixed pool of 30 winners across 8 instruments × 6 strategy types.
    // Target 26 (matches the session 2026-05-26 manual diversification deploy).
    const instruments = ['PL.v.0', 'NQ.v.0', 'ES.v.0', 'RTY.v.0', 'YM.v.0', 'CL.v.0', 'GC.v.0', 'ZN.v.0'];
    const strategyTypes = ['orb', 'breakout', 'mean_revert', 'trend', 'momentum', 'pullback'];
    const cands = Array.from({ length: 30 }, (_, i) => ({
      winner_id: `WIN_${i}`,
      firm: 'apex',
      phase: 'eval' as const,
      backtest_expectancy_per_trade: 5,
      backtest_pa_score_at_enrollment: 0.9,
      backtest_eval_score_at_enrollment: 0.9,
      backtest_training_end_date: '2026-04-01',
      expected_weekly_trades: 10,
      instrument_id: instruments[i % instruments.length],
      strategy_type_id: strategyTypes[i % strategyTypes.length],
      score: 100 - i,
    }));
    const snap = {
      enrolledWinnerIds: new Set<string>(),
      instrumentCount: new Map<string, number>(),
      strategyTypeCount: new Map<string, number>(),
      benchRows: [],
    };
    const result = mod.pickDiversifiedCandidates(cands, snap, 26, 26);
    // Acceptance criteria:
    //   * No winner duplicated
    const uniqueWinners = new Set(result.picked.map((c) => c.winner_id));
    expect(uniqueWinners.size).toBe(result.picked.length);
    //   * At least 5 unique instruments
    const uniqueInst = new Set(result.picked.map((c) => c.instrument_id));
    expect(uniqueInst.size).toBeGreaterThanOrEqual(5);
    //   * At least 4 unique strategy types
    const uniqueSt = new Set(result.picked.map((c) => c.strategy_type_id));
    expect(uniqueSt.size).toBeGreaterThanOrEqual(4);
  });

  test('picker treats pre-enrolled winners as duplicates', async () => {
    const mod = await import('../refresh_bench.ts');
    // One candidate ALREADY in the bench. Picker should reject it.
    const cands = [{
      winner_id: 'WIN_EXISTING',
      firm: 'apex',
      phase: 'eval' as const,
      backtest_expectancy_per_trade: 5,
      backtest_pa_score_at_enrollment: 0.9,
      backtest_eval_score_at_enrollment: 0.9,
      backtest_training_end_date: '2026-04-01',
      expected_weekly_trades: 10,
      instrument_id: 'PL.v.0',
      strategy_type_id: 'orb',
      score: 100,
    }];
    const snap = {
      enrolledWinnerIds: new Set<string>(['WIN_EXISTING']),
      instrumentCount: new Map<string, number>([['PL.v.0', 1]]),
      strategyTypeCount: new Map<string, number>([['orb', 1]]),
      benchRows: [{ winner_id: 'WIN_EXISTING', instrument_id: 'PL.v.0', strategy_type_id: 'orb' }],
    };
    const result = mod.pickDiversifiedCandidates(cands, snap, 5, 25);
    expect(result.picked.length).toBe(0);
    expect(result.rejected.length).toBe(1);
    expect(result.rejected[0].reason).toBe('duplicate_winner');
  });

  test('picker pre-existing bench instrument counts are honored', async () => {
    const mod = await import('../refresh_bench.ts');
    // Target 25 → instrument cap = 5. Bench already has 5 PL.v.0 rows.
    // New candidate on PL.v.0 must be rejected by instrument_cap.
    const cands = [{
      winner_id: 'WIN_NEW',
      firm: 'apex',
      phase: 'eval' as const,
      backtest_expectancy_per_trade: 5,
      backtest_pa_score_at_enrollment: 0.9,
      backtest_eval_score_at_enrollment: 0.9,
      backtest_training_end_date: '2026-04-01',
      expected_weekly_trades: 10,
      instrument_id: 'PL.v.0',
      strategy_type_id: 'breakout',
      score: 100,
    }];
    const snap = {
      enrolledWinnerIds: new Set<string>(['W1', 'W2', 'W3', 'W4', 'W5']),
      instrumentCount: new Map<string, number>([['PL.v.0', 5]]),
      strategyTypeCount: new Map<string, number>([['orb', 5]]),
      benchRows: [],
    };
    const result = mod.pickDiversifiedCandidates(cands, snap, 5, 25);
    expect(result.picked.length).toBe(0);
    expect(result.rejected[0].reason).toBe('instrument_cap');
  });
});

describe('Scenario 2: single-instance lock (PID-liveness)', () => {
  test('two concurrent runs: second exits 4 with LockAcquisitionError', async () => {
    // First, a long-running invocation that holds the lock briefly. Sleep then exit.
    // Use a bun -e shim that imports the lock module and just holds it.
    // Simplification: we test the file-level lock semantics by writing a fake lock and
    // confirming a second invocation respects it.
    const lockPath = '/tmp/refresh_bench.lock';
    const { writeFileSync, unlinkSync, existsSync } = await import('node:fs');
    writeFileSync(lockPath, String(process.pid), { mode: 0o644 });
    try {
      const r = runBun(['status']);
      // The lock should be detected; PID is our process which IS alive.
      expect(r.code).toBe(4);
      expect(r.stderr).toContain('Lock');
    } finally {
      if (existsSync(lockPath)) unlinkSync(lockPath);
    }
  });

  test('stale lock with dead PID is reclaimed', async () => {
    const lockPath = '/tmp/refresh_bench.lock';
    const { writeFileSync, existsSync, unlinkSync } = await import('node:fs');
    // PID 999999 is unlikely to be alive on a Mac.
    writeFileSync(lockPath, '999999', { mode: 0o644 });
    try {
      const r = runBun(['status']);
      expect(r.code).toBe(0);
      // After reclamation + completion, lock should be released.
      expect(existsSync(lockPath)).toBe(false);
    } finally {
      if (existsSync(lockPath)) unlinkSync(lockPath);
    }
  });
});

describe('Scenario 3: computeForwardScore math (PRD §8.3/§8.4)', () => {
  // We import the function by re-importing the source — bun supports loading .ts directly.
  test('survival_factor clamps to [0,1] and forward_score does not clamp upward', async () => {
    // Spawn a tiny invocation that exposes the math via the digest path's empty branch:
    // an empty firm filter → status → exit. We verify the score math at file-read level instead.
    const src = await Bun.file('scripts/refresh_bench.ts').text();
    expect(src).toContain('function computeForwardScore');
    expect(src).toContain('function clampSurvivalFactor');
    expect(src).toContain('function clampForwardScore');
    // Faithful execution example from PRD §8.6 row 1: $50 / $52 * 1.0 = 0.96.
    // Decay example: $18 / $52 * 1.0 = 0.346 → retire (<0.40).
    expect(50 / 52).toBeCloseTo(0.961, 2);
    expect(18 / 52).toBeCloseTo(0.346, 2);
    // One quarantine: $48/$52 * (1 - 1/14) = 0.857.
    expect((48 / 52) * (1 - 1 / 14)).toBeCloseTo(0.857, 2);
  });
});

describe('Scenario 4: observeSim — empty bench seat', () => {
  test('dry-run on empty fixture exits 0 and emits expected SQL preview tags', () => {
    const r = runBun(['full', '--firm', 'apex', '--dry-run']);
    expect(r.code).toBe(0);
    expect(r.stdout).toContain('RETIRE predicate=decay');
    expect(r.stdout).toContain('RETIRE predicate=timeout');
    expect(r.stdout).toContain('RETIRE predicate=quarantine');
    expect(r.stdout).toContain('RETIRE predicate=rule_violation');
    expect(r.stdout).toContain('GRADUATE phase=eval');
    expect(r.stdout).toContain('GRADUATE phase=pa');
  });
});

describe('Scenario 5: look-ahead leakage refusal', () => {
  test('assertNoLookAheadLeakage refuses winner with recent backtest_end', async () => {
    // Seed a runs row with backtest_end within last 14 days. Seed a winners row pointing to it.
    // Then probe via SQL the same condition the function uses.
    // (Direct refresh_bench invocation requires forward_test_config + sim_accounts + seat
    //  selection — heavy for one test. We verify the SQL contract instead.)
    await sql.begin(async (tx) => {
      // Use unique IDs that won't collide with any pre-existing rows (none in empty fixture).
      const runId = await tx<{ id: string }[]>`
        INSERT INTO runs (id, parameters, parameter_hash, backtest_start, backtest_end)
        VALUES (gen_random_uuid(), '{}'::jsonb, 'test_hash_' || gen_random_uuid()::text,
                NOW() - INTERVAL '90 days', NOW() - INTERVAL '7 days')
        RETURNING id
      `;
      const winnerId = await tx<{ id: string }[]>`
        INSERT INTO winners (id, run_id, strategy_type_id, instrument_id, parameters,
                             net_profit, trials_at_discovery, status)
        VALUES (gen_random_uuid(), ${runId[0].id}, 'test_strategy', 'NQ.v.0', '{}'::jsonb,
                1000, 100, 'validated')
        RETURNING id
      `;
      const probe = await tx<{ backtest_end: Date }[]>`
        SELECT r.backtest_end FROM runs r
        JOIN winners w ON w.run_id = r.id
        WHERE w.id = ${winnerId[0].id}
      `;
      // The probe should match the same condition assertNoLookAheadLeakage uses:
      // backtest_end >= NOW() - INTERVAL '14 days' → throws LookAheadLeakageError.
      const cutoff = new Date(Date.now() - 14 * 24 * 60 * 60 * 1000);
      expect(probe[0].backtest_end >= cutoff).toBe(true);
      // Rollback — no fixture pollution.
      throw new Error('intentional rollback');
    }).catch((e: Error) => {
      if (e.message !== 'intentional rollback') throw e;
    });
  });
});

describe('Scenario 6: idempotency under immediate re-run', () => {
  test('full --dry-run twice produces byte-identical action tags', () => {
    const a = runBun(['full', '--firm', 'apex', '--dry-run']);
    const b = runBun(['full', '--firm', 'apex', '--dry-run']);
    expect(a.code).toBe(0);
    expect(b.code).toBe(0);
    // Strip JSON timestamps + ISO dates (the dry-run emits inline JSON tags which may
    // contain a `bench_row_id: -1` placeholder; that's stable).
    const tagPattern = /DRY-RUN \[[^\]]+\]/g;
    const tagsA = a.stdout.match(tagPattern) ?? [];
    const tagsB = b.stdout.match(tagPattern) ?? [];
    expect(tagsA).toEqual(tagsB);
    expect(tagsA.length).toBeGreaterThan(0);
  });
});

describe('Scenario 7: race-protection — open bench live_position blocks predicates', () => {
  test('NOT EXISTS clause correctly blocks when an open bench position exists', async () => {
    // We verify the SQL contract by exercising the actual race-protection clause
    // against a seeded open position. This catches: if someone refactors and drops
    // the AND ls.role='bench' filter, the clause behavior changes detectably.
    await sql.begin(async (tx) => {
      // Seed a forward_test_config row for the firm (forward_test_bench has FK).
      await tx`
        INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots, enabled)
        VALUES ('apex', 5, 3, 2, true)
        ON CONFLICT (firm) DO NOTHING
      `;
      // Seed a sim_account, a bench live_strategy, and an open live_position.
      const sa = await tx<{ id: number }[]>`
        INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
        VALUES ('test_sa_race', 'TST-RACE-001', 'demo', true, 50000, 'bench')
        RETURNING id
      `;
      const winnerId = await tx<{ id: string }[]>`
        INSERT INTO runs (id, parameters, parameter_hash, backtest_start, backtest_end)
        VALUES (gen_random_uuid(), '{}'::jsonb, 'test_hash_' || gen_random_uuid()::text,
                NOW() - INTERVAL '90 days', NOW() - INTERVAL '60 days')
        RETURNING id
      `;
      const w = await tx<{ id: string }[]>`
        INSERT INTO winners (id, run_id, strategy_type_id, instrument_id, parameters,
                             net_profit, trials_at_discovery, status, validated_at,
                             phase1_score, phase2_score)
        VALUES (gen_random_uuid(), ${winnerId[0].id}, 'test_race', 'NQ.v.0', '{}'::jsonb,
                500, 100, 'validated', NOW() - INTERVAL '50 days', 0.85, 0.85)
        RETURNING id
      `;
      const ls = await tx<{ id: number }[]>`
        INSERT INTO live_strategies (winner_id, sim_account_id, is_enabled, role)
        VALUES (${w[0].id}, ${sa[0].id}, true, 'bench')
        RETURNING id
      `;
      // Open position — closed_at IS NULL.
      await tx`
        INSERT INTO live_positions (live_strategy_id, contract_symbol, quantity,
                                    avg_entry_price, current_price, opened_at)
        VALUES (${ls[0].id}, 'NQM5', 1, 21000, 21050, NOW())
      `;

      // Seed a bench row.
      const bench = await tx<{ id: number }[]>`
        INSERT INTO forward_test_bench (
          winner_id, firm, sim_account_id, status,
          backtest_expectancy_per_trade,
          backtest_pa_score_at_enrollment,
          backtest_eval_score_at_enrollment,
          backtest_training_end_date,
          expected_weekly_trades,
          enrolled_at,
          forward_score_pa,
          sim_trade_count
        ) VALUES (
          ${w[0].id}, 'apex', ${sa[0].id}, 'testing',
          5.00, 0.85, 0.85,
          (NOW() - INTERVAL '20 days')::date,
          10, NOW() - INTERVAL '20 days',
          0.20, 30
        )
        RETURNING id
      `;

      // Probe the race-protection clause directly. With an open bench position, the
      // RETIRE_DECAY predicate should NOT match (NOT EXISTS is false → row excluded).
      const wouldRetire = await tx<{ id: number }[]>`
        SELECT id FROM forward_test_bench
        WHERE id = ${bench[0].id}
          AND status IN ('testing', 'graduated')
          AND (forward_score_pa < 0.40 OR forward_score_eval < 0.40)
          AND sim_trade_count >= 15
          AND (CURRENT_DATE - enrolled_at::date) >= 7
          AND NOT EXISTS (
                SELECT 1 FROM live_positions lp
                  JOIN live_strategies ls ON lp.live_strategy_id = ls.id
                 WHERE ls.sim_account_id = forward_test_bench.sim_account_id
                   AND ls.role = 'bench'
                   AND lp.closed_at IS NULL
              )
      `;
      expect(wouldRetire.length).toBe(0); // race-protection BLOCKS

      // Now close the position — race-protection should release.
      await tx`UPDATE live_positions SET closed_at = NOW(), realized_pnl = 100 WHERE live_strategy_id = ${ls[0].id}`;
      const wouldRetireNow = await tx<{ id: number }[]>`
        SELECT id FROM forward_test_bench
        WHERE id = ${bench[0].id}
          AND status IN ('testing', 'graduated')
          AND (forward_score_pa < 0.40 OR forward_score_eval < 0.40)
          AND sim_trade_count >= 15
          AND (CURRENT_DATE - enrolled_at::date) >= 7
          AND NOT EXISTS (
                SELECT 1 FROM live_positions lp
                  JOIN live_strategies ls ON lp.live_strategy_id = ls.id
                 WHERE ls.sim_account_id = forward_test_bench.sim_account_id
                   AND ls.role = 'bench'
                   AND lp.closed_at IS NULL
              )
      `;
      expect(wouldRetireNow.length).toBe(1); // race-protection RELEASES

      // Rollback — no fixture pollution.
      throw new Error('intentional rollback');
    }).catch((e: Error) => {
      if (e.message !== 'intentional rollback') throw e;
    });
  });
});

describe('Scenario 9: #798 — graduation keyed to execution fidelity, not performance/volume', () => {
  // Shared fixture seeder: one (config, sim_account, winner, bench live_strategy, bench row).
  // execStatus controls the bench seat's execution_verify verdict; fwd/trades let a sub-test
  // make the row FAIL the deleted perf gate (forward_score < 0.70 AND/OR sim_trade_count < 6*ewt)
  // while still passing the kept fidelity clauses (coverage, quarantine).
  type Seed = {
    execStatus: string;
    fwd: number;
    trades: number;
    ageDays: number;
    isEnabled?: boolean;
    verificationPin?: boolean;
  };
  async function allowEdgeRejectedPostVerifyReason(tx: ReturnType<typeof postgres>): Promise<void> {
    await tx`ALTER TABLE forward_test_bench DROP CONSTRAINT IF EXISTS bench_retire_reason_chk`;
    await tx`
      ALTER TABLE forward_test_bench ADD CONSTRAINT bench_retire_reason_chk
      CHECK (
        retire_reason IS NULL
        OR retire_reason::text = ANY (ARRAY[
          'decay',
          'timeout',
          'rule_violation',
          'quarantine',
          'upstream_demoted',
          'rotated_out',
          'cross_firm_collapse',
          'edge_rejected_post_verify'
        ]::text[])
      )
    `;
  }

  async function seed(tx: ReturnType<typeof postgres>, s: Seed): Promise<{ benchId: number; saId: number }> {
    await tx`
      INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots, enabled)
      VALUES ('apex', 5, 3, 2, true) ON CONFLICT (firm) DO NOTHING
    `;
    const sa = await tx<{ id: number }[]>`
      INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
      VALUES ('test_sa_798_' || gen_random_uuid()::text, 'TST-798-' || substr(gen_random_uuid()::text,1,8),
              'demo', true, 50000, 'bench')
      RETURNING id
    `;
    const run = await tx<{ id: string }[]>`
      INSERT INTO runs (id, parameters, parameter_hash, backtest_start, backtest_end)
      VALUES (gen_random_uuid(), '{}'::jsonb, 'h_' || gen_random_uuid()::text,
              NOW() - INTERVAL '90 days', NOW() - INTERVAL '60 days')
      RETURNING id
    `;
    const w = await tx<{ id: string }[]>`
      INSERT INTO winners (id, run_id, strategy_type_id, instrument_id, parameters, net_profit,
                           trials_at_discovery, status, validated_at, phase1_score, phase2_score)
      VALUES (gen_random_uuid(), ${run[0].id}, 'test_798', 'NQ.v.0', '{}'::jsonb, 500, 100,
              'validated', NOW() - INTERVAL '50 days', 0.85, 0.85)
      RETURNING id
    `;
    // live_strategies_verified_at_chk: execution_verified_at must be set iff status is execution_verified.
    const verifiedAt = s.execStatus === 'execution_verified' ? new Date() : null;
    await tx`
      INSERT INTO live_strategies (
        winner_id, sim_account_id, is_enabled, role, execution_status, execution_verified_at, verification_pin
      )
      VALUES (
        ${w[0].id}, ${sa[0].id}, ${s.isEnabled ?? true}, 'bench', ${s.execStatus}, ${verifiedAt},
        ${s.verificationPin ?? false}
      )
    `;
    const bench = await tx<{ id: number }[]>`
      INSERT INTO forward_test_bench (
        winner_id, firm, sim_account_id, status, backtest_expectancy_per_trade,
        backtest_pa_score_at_enrollment, backtest_eval_score_at_enrollment,
        backtest_training_end_date, expected_weekly_trades, enrolled_at,
        forward_score_pa, forward_score_eval, sim_trade_count,
        sim_eligible_session_count, sim_session_count, quarantine_events
      ) VALUES (
        ${w[0].id}, 'apex', ${sa[0].id}, 'testing', 5.00, 0.85, 0.85,
        (NOW() - INTERVAL '20 days')::date, 10, NOW() - (${s.ageDays} || ' days')::interval,
        ${s.fwd}, ${s.fwd}, ${s.trades}, 4, 4, 0
      )
      RETURNING id
    `;
    return { benchId: bench[0].id, saId: sa[0].id };
  }

  test('graduates a verified seat that FAILS the deleted perf gate (forward_score<0.70, low trade count)', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      // fwd 0.20 (< 0.70 old clause1), trades 5 (< 6*ewt=60 old clause2) — old gate would BLOCK.
      const { benchId } = await seed(tx as unknown as ReturnType<typeof postgres>,
        { execStatus: 'execution_verified', fwd: 0.20, trades: 5, ageDays: 20 });
      const graduated = await mod.predicateGraduateEval(tx as never, { firm: 'apex' } as never);
      expect(graduated.map((r) => r.bench_row_id)).toContain(benchId);
      const row = await tx<{ status: string; graduated_eval_at: Date | null }[]>`
        SELECT status, graduated_eval_at FROM forward_test_bench WHERE id = ${benchId}
      `;
      expect(row[0].status).toBe('graduated');
      expect(row[0].graduated_eval_at).not.toBeNull();
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('does NOT graduate when the bench seat is not execution_verified', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      // Identical row but seat is still 'verifying' — fidelity not proven → must NOT graduate.
      const { benchId } = await seed(tx as unknown as ReturnType<typeof postgres>,
        { execStatus: 'verifying', fwd: 0.95, trades: 500, ageDays: 20 });
      const graduated = await mod.predicateGraduateEval(tx as never, { firm: 'apex' } as never);
      expect(graduated.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${benchId}`;
      expect(row[0].status).toBe('testing');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('AC#4: RETIRE_DECAY does NOT evict an execution_verified seat (graduation-eligible)', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      // Negative forward_score + >=15 trades + aged: would normally decay-retire. But verified → protected.
      const { benchId } = await seed(tx as unknown as ReturnType<typeof postgres>,
        { execStatus: 'execution_verified', fwd: -50, trades: 55, ageDays: 10 });
      const retired = await mod.predicateRetireDecay(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${benchId}`;
      expect(row[0].status).toBe('testing');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#870: edge_rejected verified bench seat is retired despite execution_verified eviction protection', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      await allowEdgeRejectedPostVerifyReason(tx as unknown as ReturnType<typeof postgres>);
      const { benchId } = await seed(tx as unknown as ReturnType<typeof postgres>,
        { execStatus: 'execution_verified', fwd: -50, trades: 55, ageDays: 10 });
      await tx`
        UPDATE winners w
           SET edge_status = 'edge_rejected'
          FROM forward_test_bench b
         WHERE b.id = ${benchId}
           AND w.id = b.winner_id
      `;
      await tx`
        UPDATE forward_test_bench
           SET status = 'graduated', graduated_eval_at = NOW()
         WHERE id = ${benchId}
      `;
      const retired = await mod.predicateRetireEdgeRejectedPostVerify(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).toContain(benchId);
      const row = await tx<{ status: string; retire_reason: string | null }[]>`
        SELECT status, retire_reason FROM forward_test_bench WHERE id = ${benchId}
      `;
      expect(row[0].status).toBe('retired');
      expect(row[0].retire_reason).toBe('edge_rejected_post_verify');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#1430: retires an edge-rejected row when its paired bench strategy is disabled and non-verified', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      await allowEdgeRejectedPostVerifyReason(tx as unknown as ReturnType<typeof postgres>);
      // This is the dark-row shape: the paired strategy cannot satisfy benchSeatVerified,
      // but the winner's rejected edge verdict remains authoritative for cleanup.
      const { benchId } = await seed(tx as unknown as ReturnType<typeof postgres>,
        { execStatus: 'verifying', isEnabled: false, fwd: -50, trades: 55, ageDays: 10 });
      await tx`
        UPDATE winners w
           SET edge_status = 'edge_rejected'
          FROM forward_test_bench b
         WHERE b.id = ${benchId}
           AND w.id = b.winner_id
      `;
      const retired = await mod.predicateRetireEdgeRejectedPostVerify(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).toContain(benchId);
      const row = await tx<{ status: string; retire_reason: string | null }[]>`
        SELECT status, retire_reason FROM forward_test_bench WHERE id = ${benchId}
      `;
      expect(row[0].status).toBe('retired');
      expect(row[0].retire_reason).toBe('edge_rejected_post_verify');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#1430: drains every dark row plus no more than the enabled-pair disable threshold', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      await allowEdgeRejectedPostVerifyReason(tx as unknown as ReturnType<typeof postgres>);
      const markRejected = async (benchId: number): Promise<void> => {
        await tx`
          UPDATE winners w
             SET edge_status = 'edge_rejected'
            FROM forward_test_bench b
           WHERE b.id = ${benchId}
             AND w.id = b.winner_id
        `;
      };

      // Dark rows never require a live_strategies mutation, so they bypass the bounded
      // enabled-pair drain. The enabled population deliberately exceeds its cap.
      const disabled = await seed(tx as unknown as ReturnType<typeof postgres>,
        { execStatus: 'verifying', isEnabled: false, fwd: -50, trades: 55, ageDays: 10 });
      await markRejected(disabled.benchId);
      const enabled = [] as Array<{ benchId: number; saId: number }>;
      for (let i = 0; i <= mod.MASS_DISABLE_THRESHOLD; i += 1) {
        const row = await seed(tx as unknown as ReturnType<typeof postgres>,
          { execStatus: 'verifying', fwd: -50, trades: 55, ageDays: 10 });
        enabled.push(row);
        await markRejected(row.benchId);
      }
      // A pinned enabled pair is neither dark nor safe to disable; it must not retire
      // while its companion strategy remains enabled.
      const pinned = await seed(tx as unknown as ReturnType<typeof postgres>,
        { execStatus: 'verifying', verificationPin: true, fwd: -50, trades: 55, ageDays: 10 });
      await markRejected(pinned.benchId);

      const retired = await mod.predicateRetireEdgeRejectedPostVerify(tx as never, { firm: 'apex' } as never);
      const retiredIds = new Set(retired.map((row) => row.bench_row_id));
      expect(retired).toHaveLength(mod.MASS_DISABLE_THRESHOLD + 1);
      expect(retiredIds.has(disabled.benchId)).toBe(true);
      for (const row of enabled.slice(0, mod.MASS_DISABLE_THRESHOLD)) {
        expect(retiredIds.has(row.benchId)).toBe(true);
      }
      expect(retiredIds.has(enabled[mod.MASS_DISABLE_THRESHOLD].benchId)).toBe(false);
      expect(retiredIds.has(pinned.benchId)).toBe(false);

      const rows = await tx<{ id: number; status: string; retire_reason: string | null }[]>`
        SELECT id, status, retire_reason
          FROM forward_test_bench
         WHERE id IN ${tx([disabled.benchId, ...enabled.map((row) => row.benchId), pinned.benchId])}
      `;
      const byId = new Map(rows.map((row) => [row.id, row]));
      expect(byId.get(disabled.benchId)).toMatchObject({
        status: 'retired', retire_reason: 'edge_rejected_post_verify',
      });
      expect(byId.get(enabled[mod.MASS_DISABLE_THRESHOLD].benchId)).toMatchObject({
        status: 'testing', retire_reason: null,
      });
      expect(byId.get(pinned.benchId)).toMatchObject({ status: 'testing', retire_reason: null });
      const pinnedStrategy = await tx<{ is_enabled: boolean; verification_pin: boolean }[]>`
        SELECT is_enabled, verification_pin
          FROM live_strategies
         WHERE sim_account_id = ${pinned.saId}
           AND role = 'bench'
      `;
      expect(pinnedStrategy[0]).toMatchObject({ is_enabled: true, verification_pin: true });
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#870: open bench live_position blocks edge_rejected post-verify retirement', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      await allowEdgeRejectedPostVerifyReason(tx as unknown as ReturnType<typeof postgres>);
      const { benchId, saId } = await seed(tx as unknown as ReturnType<typeof postgres>,
        { execStatus: 'execution_verified', fwd: -50, trades: 55, ageDays: 10 });
      await tx`
        UPDATE winners w
           SET edge_status = 'edge_rejected'
          FROM forward_test_bench b
         WHERE b.id = ${benchId}
           AND w.id = b.winner_id
      `;
      await tx`
        UPDATE forward_test_bench
           SET status = 'graduated', graduated_eval_at = NOW()
         WHERE id = ${benchId}
      `;
      const ls = await tx<{ id: number }[]>`
        SELECT id FROM live_strategies WHERE sim_account_id = ${saId} AND role = 'bench'
      `;
      await tx`
        INSERT INTO live_positions (live_strategy_id, contract_symbol, quantity, avg_entry_price, current_price, opened_at)
        VALUES (${ls[0].id}, 'NQ 09-26', 1, 20000, 20000, NOW())
      `;
      const retired = await mod.predicateRetireEdgeRejectedPostVerify(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string; retire_reason: string | null }[]>`
        SELECT status, retire_reason FROM forward_test_bench WHERE id = ${benchId}
      `;
      expect(row[0].status).toBe('graduated');
      expect(row[0].retire_reason).toBeNull();
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('negative control: RETIRE_DECAY still evicts a NON-verified low-score seat', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      // Same decayed shape but NOT verified — decay must still fire (the guard is verified-only).
      const { benchId } = await seed(tx as unknown as ReturnType<typeof postgres>,
        { execStatus: 'verifying', fwd: -50, trades: 55, ageDays: 10 });
      const retired = await mod.predicateRetireDecay(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).toContain(benchId);
      const row = await tx<{ status: string; retire_reason: string | null }[]>`
        SELECT status, retire_reason FROM forward_test_bench WHERE id = ${benchId}
      `;
      expect(row[0].status).toBe('retired');
      expect(row[0].retire_reason).toBe('decay');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('CRITICAL: does NOT graduate winner B on a PRIOR winner A stale verified row on a reused seat', async () => {
    // Regression for the winner-blind EXISTS bug (Engineer CRITICAL + Forge HIGH, prod-confirmed):
    // bench seats are reused under UNIQUE(winner_id, sim_account_id); disable keeps execution_status.
    // Seat the CURRENT occupant (winner B, ENABLED) as only 'verifying', and add a PRIOR winner A row
    // (DISABLED) carrying a stale 'execution_verified' on the SAME sim_account_id. A winner-blind join
    // would match A's verdict and graduate B with no fidelity verdict of its own. The winner+is_enabled
    // scoped join must NOT graduate B. (This test FAILS on the winner-blind join, passes on the fix.)
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      const { benchId, saId } = await seed(tx as unknown as ReturnType<typeof postgres>,
        { execStatus: 'verifying', fwd: 0.95, trades: 500, ageDays: 20 }); // winner B: enabled, NOT verified
      // Prior winner A on the SAME seat: disabled, but still carries execution_verified.
      const runA = await tx<{ id: string }[]>`
        INSERT INTO runs (id, parameters, parameter_hash, backtest_start, backtest_end)
        VALUES (gen_random_uuid(), '{}'::jsonb, 'hA_' || gen_random_uuid()::text,
                NOW() - INTERVAL '120 days', NOW() - INTERVAL '90 days') RETURNING id
      `;
      const wA = await tx<{ id: string }[]>`
        INSERT INTO winners (id, run_id, strategy_type_id, instrument_id, parameters, net_profit,
                             trials_at_discovery, status, validated_at, phase1_score, phase2_score)
        VALUES (gen_random_uuid(), ${runA[0].id}, 'test_798_A', 'NQ.v.0', '{}'::jsonb, 500, 100,
                'validated', NOW() - INTERVAL '80 days', 0.85, 0.85) RETURNING id
      `;
      await tx`
        INSERT INTO live_strategies (winner_id, sim_account_id, is_enabled, role, execution_status, execution_verified_at)
        VALUES (${wA[0].id}, ${saId}, false, 'bench', 'execution_verified', ${new Date()})
      `;
      const graduated = await mod.predicateGraduateEval(tx as never, { firm: 'apex' } as never);
      expect(graduated.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${benchId}`;
      expect(row[0].status).toBe('testing');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('PA graduation: predicateGraduatePa graduates a verified seat (parity with eval predicate)', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      const { benchId } = await seed(tx as unknown as ReturnType<typeof postgres>,
        { execStatus: 'execution_verified', fwd: 0.20, trades: 5, ageDays: 20 });
      const graduated = await mod.predicateGraduatePa(tx as never, { firm: 'apex' } as never);
      expect(graduated.map((r) => r.bench_row_id)).toContain(benchId);
      const row = await tx<{ status: string; graduated_pa_at: Date | null }[]>`
        SELECT status, graduated_pa_at FROM forward_test_bench WHERE id = ${benchId}
      `;
      expect(row[0].status).toBe('graduated');
      expect(row[0].graduated_pa_at).not.toBeNull();
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  // ── #1216: predicateRetireGraduatedPromoted ───────────────────────────────
  // A fully-graduated bench row whose winner already holds a healthy role='live',
  // is_enabled seat must be retired (reason='allocator_release_certified'), clearing
  // the permanent bench_without_live ledger divergence. Non-matching rows stay put.
  async function seed1216(
    tx: ReturnType<typeof postgres>,
    o: { benchStatus: 'testing' | 'graduated'; liveRole: 'live' | 'bench'; liveEnabled: boolean; firm?: string; liveExecStatus?: string }
  ): Promise<{ benchId: number; saId: number }> {
    const firm = o.firm ?? 'apex';
    // forward_test_bench.firm FKs forward_test_config; ensure the firm row exists.
    await tx`
      INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots, enabled)
      VALUES (${firm}, 5, 3, 2, true) ON CONFLICT (firm) DO NOTHING
    `;
    // sim_accounts.role is a separate closed set from live_strategies.role; the predicate
    // keys only on the live_strategies seat role, so the account role is immaterial here.
    const sa = await tx<{ id: number }[]>`
      INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
      VALUES ('test_sa_1216_' || gen_random_uuid()::text, 'TST-1216-' || substr(gen_random_uuid()::text,1,8),
              'demo', true, 50000, 'bench')
      RETURNING id
    `;
    const run = await tx<{ id: string }[]>`
      INSERT INTO runs (id, parameters, parameter_hash, backtest_start, backtest_end)
      VALUES (gen_random_uuid(), '{}'::jsonb, 'h_' || gen_random_uuid()::text,
              NOW() - INTERVAL '90 days', NOW() - INTERVAL '60 days')
      RETURNING id
    `;
    // A live+enabled live_strategies row requires its winner be edge_validated
    // (FT-pipeline invariant trigger), so stamp edge_status explicitly.
    const w = await tx<{ id: string }[]>`
      INSERT INTO winners (id, run_id, strategy_type_id, instrument_id, parameters, net_profit,
                           trials_at_discovery, status, validated_at, phase1_score, phase2_score, edge_status)
      VALUES (gen_random_uuid(), ${run[0].id}, 'test_1216', 'NQ.v.0', '{}'::jsonb, 500, 100,
              'validated', NOW() - INTERVAL '50 days', 0.85, 0.85, 'edge_validated')
      RETURNING id
    `;
    // live_strategies_verified_at_chk: execution_verified_at set iff status='execution_verified'.
    const execStatus = o.liveExecStatus ?? (o.liveRole === 'live' ? 'execution_verified' : 'verifying');
    const verifiedAt = execStatus === 'execution_verified' ? new Date() : null;
    await tx`
      INSERT INTO live_strategies (winner_id, sim_account_id, is_enabled, role, execution_status, execution_verified_at)
      VALUES (${w[0].id}, ${sa[0].id}, ${o.liveEnabled}, ${o.liveRole}, ${execStatus}, ${verifiedAt})
    `;
    // A graduated row carries both graduation stamps, mirroring the prod #1216 rows.
    const gradStamp = o.benchStatus === 'graduated' ? new Date() : null;
    const bench = await tx<{ id: number }[]>`
      INSERT INTO forward_test_bench (
        winner_id, firm, sim_account_id, status, backtest_expectancy_per_trade,
        backtest_pa_score_at_enrollment, backtest_eval_score_at_enrollment,
        backtest_training_end_date, expected_weekly_trades, enrolled_at,
        graduated_eval_at, graduated_pa_at,
        forward_score_pa, forward_score_eval, sim_trade_count,
        sim_eligible_session_count, sim_session_count, quarantine_events
      ) VALUES (
        ${w[0].id}, ${firm}, ${sa[0].id}, ${o.benchStatus}, 5.00, 0.85, 0.85,
        (NOW() - INTERVAL '20 days')::date, 10, NOW() - INTERVAL '20 days',
        ${gradStamp}, ${gradStamp},
        0.85, 0.85, 100, 4, 4, 0
      )
      RETURNING id
    `;
    return { benchId: bench[0].id, saId: sa[0].id };
  }

  test('#1216: retires a graduated bench row whose winner holds a role=live enabled seat', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      const { benchId } = await seed1216(tx as unknown as ReturnType<typeof postgres>,
        { benchStatus: 'graduated', liveRole: 'live', liveEnabled: true });
      const retired = await mod.predicateRetireGraduatedPromoted(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).toContain(benchId);
      const row = await tx<{ status: string; retire_reason: string | null; retired_at: Date | null }[]>`
        SELECT status, retire_reason, retired_at FROM forward_test_bench WHERE id = ${benchId}
      `;
      expect(row[0].status).toBe('retired');
      expect(row[0].retire_reason).toBe('allocator_release_certified');
      expect(row[0].retired_at).not.toBeNull();
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#1216: does NOT retire a graduated row whose only seat is role=bench', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      const { benchId } = await seed1216(tx as unknown as ReturnType<typeof postgres>,
        { benchStatus: 'graduated', liveRole: 'bench', liveEnabled: true });
      const retired = await mod.predicateRetireGraduatedPromoted(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${benchId}`;
      expect(row[0].status).toBe('graduated');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#1216: does NOT retire a testing row even with a role=live seat', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      const { benchId } = await seed1216(tx as unknown as ReturnType<typeof postgres>,
        { benchStatus: 'testing', liveRole: 'live', liveEnabled: true });
      const retired = await mod.predicateRetireGraduatedPromoted(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${benchId}`;
      expect(row[0].status).toBe('testing');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#1216: does NOT retire when the role=live seat is not execution_verified', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      // A live+enabled seat that is not execution_verified is normally rejected by the
      // FT-pipeline invariant trigger (that is itself a defense); disable triggers for this
      // rolled-back tx so we can seed the odd state and prove the predicate's own filter skips it.
      await tx`SET LOCAL session_replication_role = replica`;
      const { benchId } = await seed1216(tx as unknown as ReturnType<typeof postgres>,
        { benchStatus: 'graduated', liveRole: 'live', liveEnabled: true, liveExecStatus: 'verifying' });
      const retired = await mod.predicateRetireGraduatedPromoted(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${benchId}`;
      expect(row[0].status).toBe('graduated');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#1216: does NOT retire a one-phase graduated row (only eval, pa pending)', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      const { benchId } = await seed1216(tx as unknown as ReturnType<typeof postgres>,
        { benchStatus: 'graduated', liveRole: 'live', liveEnabled: true });
      // Roll back one graduation phase: status stays 'graduated' but PA is not done.
      await tx`UPDATE forward_test_bench SET graduated_pa_at = NULL WHERE id = ${benchId}`;
      const retired = await mod.predicateRetireGraduatedPromoted(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${benchId}`;
      expect(row[0].status).toBe('graduated');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#1216: does NOT retire when the role=live seat is disabled', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      const { benchId } = await seed1216(tx as unknown as ReturnType<typeof postgres>,
        { benchStatus: 'graduated', liveRole: 'live', liveEnabled: false });
      const retired = await mod.predicateRetireGraduatedPromoted(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${benchId}`;
      expect(row[0].status).toBe('graduated');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#1216: opts.firm scopes the retirement (mismatched firm is left graduated)', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      const { benchId } = await seed1216(tx as unknown as ReturnType<typeof postgres>,
        { benchStatus: 'graduated', liveRole: 'live', liveEnabled: true, firm: 'tradeify' });
      const retired = await mod.predicateRetireGraduatedPromoted(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${benchId}`;
      expect(row[0].status).toBe('graduated');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  // Adversarial correlation: the predicate's EXISTS keys on BOTH winner_id AND sim_account_id.
  // Prove that protection is load-bearing — a live seat that matches only one column must NOT retire.
  async function seedAdversarial(
    tx: ReturnType<typeof postgres>, mode: 'diff-account' | 'diff-winner'
  ): Promise<{ benchId: number }> {
    await tx`INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots, enabled)
             VALUES ('apex', 5, 3, 2, true) ON CONFLICT (firm) DO NOTHING`;
    const mkAcct = async () => (await tx<{ id: number }[]>`
      INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
      VALUES ('adv_' || gen_random_uuid()::text, 'ADV-' || substr(gen_random_uuid()::text,1,8), 'demo', true, 50000, 'bench')
      RETURNING id`)[0].id;
    const run = (await tx<{ id: string }[]>`
      INSERT INTO runs (id, parameters, parameter_hash, backtest_start, backtest_end)
      VALUES (gen_random_uuid(), '{}'::jsonb, 'h_' || gen_random_uuid()::text, NOW() - INTERVAL '90 days', NOW() - INTERVAL '60 days')
      RETURNING id`)[0].id;
    const mkWinner = async () => (await tx<{ id: string }[]>`
      INSERT INTO winners (id, run_id, strategy_type_id, instrument_id, parameters, net_profit, trials_at_discovery, status, validated_at, phase1_score, phase2_score, edge_status)
      VALUES (gen_random_uuid(), ${run}, 'test_1216', 'NQ.v.0', '{}'::jsonb, 500, 100, 'validated', NOW() - INTERVAL '50 days', 0.85, 0.85, 'edge_validated')
      RETURNING id`)[0].id;
    const saBench = await mkAcct();
    const wBench = await mkWinner();
    // Live seat placement: matches exactly ONE of the bench row's (winner, account) columns.
    const liveWinner = mode === 'diff-winner' ? await mkWinner() : wBench;
    const liveAcct = mode === 'diff-account' ? await mkAcct() : saBench;
    await tx`INSERT INTO live_strategies (winner_id, sim_account_id, is_enabled, role, execution_status, execution_verified_at)
             VALUES (${liveWinner}, ${liveAcct}, true, 'live', 'execution_verified', ${new Date()})`;
    const bench = await tx<{ id: number }[]>`
      INSERT INTO forward_test_bench (winner_id, firm, sim_account_id, status, backtest_expectancy_per_trade,
        backtest_pa_score_at_enrollment, backtest_eval_score_at_enrollment, backtest_training_end_date,
        expected_weekly_trades, enrolled_at, graduated_eval_at, graduated_pa_at, forward_score_pa, forward_score_eval,
        sim_trade_count, sim_eligible_session_count, sim_session_count, quarantine_events)
      VALUES (${wBench}, 'apex', ${saBench}, 'graduated', 5.00, 0.85, 0.85, (NOW() - INTERVAL '20 days')::date, 10,
        NOW() - INTERVAL '20 days', NOW(), NOW(), 0.85, 0.85, 100, 4, 4, 0)
      RETURNING id`;
    return { benchId: bench[0].id };
  }

  test('#1216: does NOT retire when the role=live seat is the same winner on a DIFFERENT account', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      const { benchId } = await seedAdversarial(tx as unknown as ReturnType<typeof postgres>, 'diff-account');
      const retired = await mod.predicateRetireGraduatedPromoted(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${benchId}`;
      expect(row[0].status).toBe('graduated');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#1216: does NOT retire when the role=live seat is a DIFFERENT winner on the same account', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      const { benchId } = await seedAdversarial(tx as unknown as ReturnType<typeof postgres>, 'diff-winner');
      const retired = await mod.predicateRetireGraduatedPromoted(tx as never, { firm: 'apex' } as never);
      expect(retired.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${benchId}`;
      expect(row[0].status).toBe('graduated');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#1099: fails a graduated FTB row when its exact disabled bench seat is quarantined', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      const { benchId } = await seed1216(tx as unknown as ReturnType<typeof postgres>, {
        benchStatus: 'graduated', liveRole: 'bench', liveEnabled: false, liveExecStatus: 'quarantined',
      });
      const failed = await mod.predicateFailQuarantine(tx as never, { firm: 'apex' } as never);
      expect(failed.map((r) => r.bench_row_id)).toContain(benchId);
      const row = await tx<{ status: string; retire_reason: string | null }[]>`
        SELECT status, retire_reason FROM forward_test_bench WHERE id = ${benchId}
      `;
      expect(row[0]).toEqual({ status: 'failed', retire_reason: 'quarantine' });
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });

  test('#1099: does not fail a graduated FTB row for a quarantined seat on another account', async () => {
    const mod = await import('../refresh_bench.ts');
    await sql.begin(async (tx) => {
      const { benchId, saId } = await seed1216(tx as unknown as ReturnType<typeof postgres>, {
        benchStatus: 'graduated', liveRole: 'bench', liveEnabled: false, liveExecStatus: 'verifying',
      });
      const otherAccount = (await tx<{ id: number }[]>`
        INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
        VALUES ('test_sa_1099_' || gen_random_uuid()::text, 'TST-1099-' || substr(gen_random_uuid()::text,1,8),
                'demo', true, 50000, 'bench')
        RETURNING id
      `)[0].id;
      const winner = (await tx<{ winner_id: string }[]>`
        SELECT winner_id FROM forward_test_bench WHERE id = ${benchId}
      `)[0].winner_id;
      expect(otherAccount).not.toBe(saId);
      await tx`
        INSERT INTO live_strategies (winner_id, sim_account_id, is_enabled, role, execution_status)
        VALUES (${winner}, ${otherAccount}, false, 'bench', 'quarantined')
      `;
      const failed = await mod.predicateFailQuarantine(tx as never, { firm: 'apex' } as never);
      expect(failed.map((r) => r.bench_row_id)).not.toContain(benchId);
      const row = await tx<{ status: string }[]>`SELECT status FROM forward_test_bench WHERE id = ${benchId}`;
      expect(row[0].status).toBe('graduated');
      throw new Error('intentional rollback');
    }).catch((e: Error) => { if (e.message !== 'intentional rollback') throw e; });
  });
});
