/**
 * integration_firm_coverage_guard.test.ts — issue #1431 acceptance harness.
 *
 * Proves the REAL artifact (`bun scripts/refresh_bench.ts`) is loud when a firm holds
 * non-terminal `prop_farm_accounts` rows while its `forward_test_config` capacity is
 * disabled/zero/absent — and stays silent (exit 0) when the fleet is clean.
 *
 * Runs against a Docker-backed postgres at localhost:55432 (ralph/ralph/ralph) seeded with
 * the ralph-live schema-only dump. Each test seeds its own fixture rows and truncates them
 * afterwards; no test depends on another's residue.
 *
 *   docker run --rm -d --name ralph-test-pg -p 55432:5432 -e POSTGRES_PASSWORD=ralph \
 *               -e POSTGRES_USER=ralph -e POSTGRES_DB=ralph postgres:16
 *   ssh ralph-live 'PGPASSWORD=ralph pg_dump -h 127.0.0.1 -U ralph -d ralph --schema-only --no-owner --no-acl \
 *       --exclude-table=public.evidence_velocity_ledger_reconciliation_decisions \
 *       --exclude-table=public.evidence_velocity_lane_reconciliation_decisions' \
 *     | PGPASSWORD=ralph psql -h localhost -p 55432 -U ralph -d ralph -v ON_ERROR_STOP=0
 *   bun test scripts/__tests__/integration_firm_coverage_guard.test.ts
 *
 * Anti-criteria: NEVER touches the ralph-live database. TEST_DB_URL is pinned to 55432 and
 * asserted below; every statement here writes only to the ephemeral fixture.
 */

import { describe, expect, test, beforeAll, afterAll, afterEach } from 'bun:test';
import { spawnSync } from 'node:child_process';
import postgres from 'postgres';
import { COVERAGE_GAP_EXIT_CODE } from '../refresh_bench.ts';

const TEST_DB_URL = 'postgres://ralph:ralph@127.0.0.1:55432/ralph';
const REFRESH_BENCH = 'scripts/refresh_bench.ts';

if (!TEST_DB_URL.includes(':55432/')) {
  throw new Error('integration_firm_coverage_guard: refusing to run against non-fixture postgres');
}

let sql: ReturnType<typeof postgres>;

beforeAll(async () => {
  sql = postgres(TEST_DB_URL, { max: 5, idle_timeout: 5, connect_timeout: 5 });
  const tables = await sql<{ n: number }[]>`
    SELECT COUNT(*)::int AS n FROM information_schema.tables WHERE table_schema='public'
  `;
  if (tables[0].n < 30) {
    throw new Error(`Fixture postgres missing tables (only ${tables[0].n}); load the ralph-live schema dump first`);
  }
});

afterEach(async () => {
  await sql`DELETE FROM forward_test_bench`;
  await sql`DELETE FROM sim_accounts`;
  await sql`DELETE FROM winners`;
  await sql`DELETE FROM prop_farm_accounts`;
  await sql`DELETE FROM forward_test_config`;
});

afterAll(async () => {
  try { await sql.end({ timeout: 5 }); } catch { /* ignore */ }
});

/** Seed the live 2026-08-05 forward_test_config shape: 4 enabled firms, lucid+mffu disabled at zero. */
async function seedLiveConfigShape(): Promise<void> {
  for (const firm of ['apex', 'bulenox', 'goat', 'tradeify']) {
    await sql`
      INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots, enabled)
      VALUES (${firm}, 25, 5, 3, true)
    `;
  }
  for (const firm of ['lucid', 'mffu']) {
    await sql`
      INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots, enabled)
      VALUES (${firm}, 0, 0, 0, false)
    `;
  }
}

async function seedAccount(firm: string, status: string, name: string, ageHours?: number): Promise<void> {
  await sql`
    INSERT INTO prop_farm_accounts (firm, account_name, account_size, status, drawdown_type)
    VALUES (${firm}, ${name}, 50000, ${status}, 'trailing')
  `;
  if (ageHours !== undefined) {
    await sql`
      UPDATE prop_farm_accounts
         SET created_at = (now() AT TIME ZONE 'UTC') - make_interval(hours => ${ageHours})
       WHERE firm = ${firm} AND account_name = ${name}
    `;
  }
}

async function seedBenchRow(
  firm: string,
  status: 'testing' | 'graduated' | 'retired',
  tag: string,
  opts: { verificationPin?: boolean } = {},
): Promise<void> {
  const [winner] = await sql<{ id: string }[]>`INSERT INTO winners DEFAULT VALUES RETURNING id`;
  const [account] = await sql<{ id: number }[]>`
    INSERT INTO sim_accounts (name, tradovate_account_id) VALUES (${tag}, ${tag}) RETURNING id
  `;
  await sql`
    INSERT INTO forward_test_bench (winner_id, firm, sim_account_id, status, retire_reason,
                                    backtest_expectancy_per_trade, backtest_training_end_date, retired_at,
                                    verification_pin)
    VALUES (${winner.id}, ${firm}, ${account.id}, ${status},
            ${status === 'retired' ? 'decay' : null}, 10.0, '2026-01-01',
            ${status === 'retired' ? new Date() : null},
            ${opts.verificationPin ?? false})
  `;
}

function runRefreshBench(args: string[], scriptPath: string = REFRESH_BENCH): { stdout: string; stderr: string; code: number } {
  // `makeClient()` resolves DISCRETE POSTGRES_* vars BEFORE DATABASE_URL. An ambient
  // POSTGRES_HOST in the developer's shell therefore silently outranks a DATABASE_URL
  // set here — pin both, so the child can only reach the ephemeral fixture.
  const r = spawnSync('bun', [scriptPath, ...args], {
    env: {
      ...process.env,
      DATABASE_URL: TEST_DB_URL,
      POSTGRES_HOST: '127.0.0.1',
      POSTGRES_PORT: '55432',
      POSTGRES_DB: 'ralph',
      POSTGRES_USER: 'ralph',
      POSTGRES_PASSWORD: 'ralph',
    },
    encoding: 'utf8',
    timeout: 90_000,
  });
  return { stdout: r.stdout ?? '', stderr: r.stderr ?? '', code: r.status ?? -1 };
}

describe('#1431 — held firms without bench capacity fail loudly', () => {
  test('clean fleet (disabled firms hold NO accounts) → status exits 0 and reports every firm', async () => {
    await seedLiveConfigShape();
    await seedAccount('apex', 'eval', 'APEX-1');
    await seedAccount('bulenox', 'pa_active', 'BUL-1');

    const r = runRefreshBench(['status']);
    expect(r.code).toBe(0);
    expect(r.stderr).not.toContain('UNCOVERED HELD FIRM');
    // Regression guard for the pre-#1431 `WHERE cfg.enabled = true` filter: a disabled
    // firm must be VISIBLE in status, not silently absent.
    expect(r.stdout).toContain('lucid');
    expect(r.stdout).toContain('mffu');
    expect(r.stdout).toContain('held');
  });

  test('purchased lucid eval account → status exits 7 with a loud uncovered-held line', async () => {
    await seedLiveConfigShape();
    await seedAccount('lucid', 'eval', 'LUCID-1');

    const r = runRefreshBench(['status']);
    expect(r.code).toBe(COVERAGE_GAP_EXIT_CODE);
    expect(r.stderr).toContain('UNCOVERED HELD FIRM — lucid');
    expect(r.stderr).toContain('forward_test_config.enabled = false');
  });

  test('enroll --firm lucid → exits 7 instead of silently enrolling nothing', async () => {
    await seedLiveConfigShape();
    await seedAccount('lucid', 'eval', 'LUCID-1');

    const r = runRefreshBench(['enroll', '--firm', 'lucid', '--dry-run', '--no-coverage']);
    expect(r.code).toBe(COVERAGE_GAP_EXIT_CODE);
    expect(r.stderr).toContain('UNCOVERED HELD FIRM — lucid');
    expect(r.stderr).toContain('enroll --firm lucid enrolled NOTHING');
  });

  test('firm with NO forward_test_config row at all (blusky) is caught, not invisible', async () => {
    await seedLiveConfigShape();
    await seedAccount('blusky', 'pa_active', 'BLU-1');

    const r = runRefreshBench(['status']);
    expect(r.code).toBe(COVERAGE_GAP_EXIT_CODE);
    expect(r.stderr).toContain('UNCOVERED HELD FIRM — blusky');
    expect(r.stderr).toContain('no forward_test_config row');
  });

  test('terminal statuses do not trip the guard (blown/closed at a disabled firm)', async () => {
    await seedLiveConfigShape();
    await seedAccount('lucid', 'blown', 'LUCID-BLOWN');
    await seedAccount('mffu', 'closed', 'MFFU-CLOSED');

    const r = runRefreshBench(['status']);
    expect(r.code).toBe(0);
    expect(r.stderr).not.toContain('UNCOVERED HELD FIRM');
  });

  test('every non-terminal status literal in the live CHECK constraint counts as held', async () => {
    const heldStatuses = ['eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'payout_received'];
    for (const status of heldStatuses) {
      await seedLiveConfigShape();
      await seedAccount('lucid', status, `LUCID-${status}`);
      const r = runRefreshBench(['status']);
      expect({ status, code: r.code }).toEqual({ status, code: COVERAGE_GAP_EXIT_CODE });
      await sql`DELETE FROM prop_farm_accounts`;
      await sql`DELETE FROM forward_test_config`;
    }
  });

  test('flipping the firm on clears the failure (the guard is self-resolving)', async () => {
    await seedLiveConfigShape();
    await seedAccount('lucid', 'eval', 'LUCID-1');
    expect(runRefreshBench(['status']).code).toBe(COVERAGE_GAP_EXIT_CODE);

    await sql`
      UPDATE forward_test_config
         SET enabled = true, target_bench_size = 25, target_pa_slots = 5, target_eval_slots = 3
       WHERE firm = 'lucid'
    `;
    const after = runRefreshBench(['status']);
    expect(after.code).toBe(0);
    // Capacity configured but zero bench rows yet: visible warning, NOT a failure.
    expect(after.stderr).toContain('lucid has held accounts but ZERO active bench rows');
  });
});

describe('#1441 — zero active bench coverage is loud after history/grace evaluation', () => {
  test('decayed bench → status exits 7', async () => {
    await seedLiveConfigShape();
    await seedAccount('apex', 'eval', 'APEX-1');
    await seedBenchRow('apex', 'retired', 'APEX-RETIRED');

    const r = runRefreshBench(['status']);
    expect(r.code).toBe(COVERAGE_GAP_EXIT_CODE);
    expect(r.stderr).toContain('BENCH DECAYED TO ZERO — apex');
  });

  test('decayed bench → nightly enroll path is loud too', async () => {
    await seedLiveConfigShape();
    await seedAccount('apex', 'eval', 'APEX-1');
    await seedBenchRow('apex', 'retired', 'APEX-RETIRED');

    const r = runRefreshBench(['enroll', '--firm', 'apex', '--dry-run', '--no-coverage']);
    expect(r.code).toBe(COVERAGE_GAP_EXIT_CODE);
    expect(r.stderr).toContain('BENCH DECAYED TO ZERO — apex');
    expect(r.stderr).toContain('enroll SKIPPED for apex');
  });

  test('never seeded within grace stays exit 0', async () => {
    await seedLiveConfigShape();
    await seedAccount('apex', 'eval', 'APEX-1');

    const r = runRefreshBench(['status']);
    expect(r.code).toBe(0);
    expect(r.stderr).toContain('apex has held accounts but ZERO active bench rows (never seeded; within the 48h grace window)');
  });

  test('never seeded past grace exits 7', async () => {
    await seedLiveConfigShape();
    await seedAccount('apex', 'eval', 'APEX-1', 72);

    const r = runRefreshBench(['status']);
    expect(r.code).toBe(COVERAGE_GAP_EXIT_CODE);
    expect(r.stderr).toContain('FIRM NEVER SEEDED — apex');
  });

  /**
   * The grace window is only real if the NIGHTLY path honours it. `status` is not that path —
   * the cron runs `full`, which reaches enrollFirm's first-run guard. A first cut of #1441 pushed
   * that guard's skip onto the coverage-gap channel, so a firm one hour into its 48h grace paged
   * on `enroll`/`full` while `status` reported exit 0. These two cases pin BOTH surfaces.
   */
  test('never seeded within grace stays exit 0 on the nightly enroll path, not just status', async () => {
    await seedLiveConfigShape();
    await seedAccount('apex', 'eval', 'APEX-1');

    const r = runRefreshBench(['enroll', '--firm', 'apex', '--dry-run', '--no-coverage']);
    expect(r.code).toBe(0);
    // The skip is announced in the journal (it is why the firm will not refill unattended)…
    expect(r.stderr).toContain('enroll SKIPPED for apex');
    // …but it does NOT reach the paging channel while the grace window is open.
    expect(r.stderr).not.toContain('coverage-gap:');
    expect(r.stderr).not.toContain('FIRM NEVER SEEDED');
  });

  test('never seeded past grace exits 7 on the nightly enroll path', async () => {
    await seedLiveConfigShape();
    await seedAccount('apex', 'eval', 'APEX-1', 72);

    const r = runRefreshBench(['enroll', '--firm', 'apex', '--dry-run', '--no-coverage']);
    expect(r.code).toBe(COVERAGE_GAP_EXIT_CODE);
    expect(r.stderr).toContain('FIRM NEVER SEEDED — apex');
  });

  /**
   * enrollFirm's slot query excludes coverage-scope and verification-pinned rows, while the
   * coverage classifier counts every active row. A firm whose active bench is entirely pinned
   * therefore trips the first-run guard while genuinely HAVING coverage (verdict `ok`) — it must
   * not page, or the nightly alert would contradict the `status` command its own text recommends.
   */
  test('a pinned-only active bench trips the first-run guard without paging', async () => {
    await seedLiveConfigShape();
    await seedAccount('apex', 'eval', 'APEX-1', 72);
    await seedBenchRow('apex', 'testing', 'APEX-PINNED', { verificationPin: true });

    const r = runRefreshBench(['enroll', '--firm', 'apex', '--dry-run', '--no-coverage']);
    expect(r.code).toBe(0);
    expect(r.stderr).toContain('enroll SKIPPED for apex');
    expect(r.stderr).not.toContain('coverage-gap:');
  });

  test('an active bench row clears the coverage gap', async () => {
    await seedLiveConfigShape();
    await seedAccount('apex', 'eval', 'APEX-1', 72);
    await seedBenchRow('apex', 'testing', 'APEX-TESTING');

    const r = runRefreshBench(['status']);
    expect(r.code).toBe(0);
    expect(r.stderr).not.toContain('COVERAGE GAP');
    expect(r.stderr).not.toContain('DECAYED');
    expect(r.stderr).not.toContain('NEVER SEEDED');
  });
});
