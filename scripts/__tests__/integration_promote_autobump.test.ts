/**
 * integration_promote_autobump.test.ts — issue #499 ([FT-pipeline] #488 follow-up).
 *
 * Integration coverage for the promotion + auto-bump-eviction seam in refresh_bench.ts.
 * The pure planner (auto_bump.test.ts) and the guarded SQL fn (migrate_ft_verification
 * _pipeline.test.sh) are tested in isolation; this exercises the TypeScript orchestration
 * that wires them to a real Postgres:
 *
 *   1. promoteVerifiedBenchRows promotes ONLY via promote_live_strategy — an eligible bench
 *      row (winner edge_validated + seat execution_verified) flips role='bench' → 'live';
 *      an ineligible row (not execution_verified) never flips. The guarded SQL fn is the
 *      single writer (no raw UPDATE), proven by also calling it directly on an ineligible id.
 *   2. promoteVerifiedBenchRows respects the live-cohort diversity caps — two eligible rows on
 *      the SAME instrument with instrument_cap=1 promote exactly one; the second is skipped
 *      with reason='diversity_cap' (NOT promoted, NOT forced).
 *   3. applyAutoBumpEvictions honors gotcha #83 — a seat with an OPEN bench live_position is
 *      NOT retired (race-protection), while a clean seat is retired + its bench live_strategy
 *      disabled.
 *   4. applyAutoBumpEvictions honors MASS_DISABLE_THRESHOLD — evicting >10 seats trips the
 *      blast-radius guard at the batch-disable step (routed to summary.errors), and the
 *      live_strategies rows are left ENABLED (no mass disable) absent --wipe-bench.
 *
 * Runs against a Docker-backed postgres at localhost:55432 (ralph/ralph/ralph) seeded with
 * the dora schema-only dump (same fixture as refresh_bench.test.ts). To provision:
 *   docker run --rm -d --name ralph-test-pg -p 55432:5432 -e POSTGRES_PASSWORD=ralph \
 *               -e POSTGRES_USER=ralph -e POSTGRES_DB=ralph postgres:16
 *   ssh ralph-live 'PGPASSWORD=ralph pg_dump -h 127.0.0.1 -U ralph -d ralph --schema-only --no-owner --no-acl' \
 *     | PGPASSWORD=ralph psql -h localhost -p 55432 -U ralph -d ralph -v ON_ERROR_STOP=0
 *   bun test scripts/__tests__/integration_promote_autobump.test.ts
 *
 * Anti-criterion: NEVER mutate the dora prod database (connection is pinned to :55432).
 */

import { describe, expect, test, beforeAll, afterAll, afterEach } from 'bun:test';
import postgres from 'postgres';
import {
  promoteVerifiedBenchRows,
  applyAutoBumpEvictions,
  enrollAutoBumpCandidates,
  freshSummary,
  MASS_DISABLE_THRESHOLD,
} from '../refresh_bench.ts';
import type { SeatOccupant, WaitingCandidate } from '../auto_bump.ts';

const TEST_DB_URL = 'postgres://ralph:ralph@127.0.0.1:55432/ralph';
const TEST_FIRM = 'test-promote-autobump';
const TEST_INSTRUMENT = 'TST.v.0';
const TEST_INSTRUMENT2 = 'TST2.v.0';
const TEST_INSTRUMENT3 = 'TST3.v.0';

if (!TEST_DB_URL.includes('55432')) {
  throw new Error('integration_promote_autobump.test.ts: refusing to run against non-fixture postgres');
}

// freshSummary / promoteVerifiedBenchRows take the script's internal CliOptions; the test only
// needs a handful of fields, so derive the type and cast a minimal literal rather than
// re-exporting + reconstructing the whole option surface.
type Opts = Parameters<typeof freshSummary>[0];
function opts(over: Partial<{ firm: string; dryRun: boolean; wipeBench: boolean; json: boolean }> = {}): Opts {
  return {
    command: 'promote',
    firm: null,
    dryRun: false,
    wipeBench: false,
    json: false,
    ...over,
  } as unknown as Opts;
}

let sql: ReturnType<typeof postgres>;

// Track every seeded row so cleanup is exact (FK-safe reverse order).
const seeded = {
  benchRowIds: [] as number[],
  liveStrategyIds: [] as number[],
  simAccountIds: [] as number[],
  winnerIds: [] as string[],
  runIds: [] as string[],
};

async function cleanup(): Promise<void> {
  try { await sql`DELETE FROM forward_test_bench WHERE firm = ${TEST_FIRM}`; } catch { /* ignore */ }
  if (seeded.liveStrategyIds.length > 0) {
    try { await sql`DELETE FROM live_positions WHERE live_strategy_id = ANY(${seeded.liveStrategyIds}::int[])`; } catch { /* ignore */ }
  }
  if (seeded.simAccountIds.length > 0) {
    try { await sql`DELETE FROM live_strategies WHERE sim_account_id = ANY(${seeded.simAccountIds}::int[])`; } catch { /* ignore */ }
    try { await sql`DELETE FROM sim_accounts WHERE id = ANY(${seeded.simAccountIds}::int[])`; } catch { /* ignore */ }
  }
  if (seeded.winnerIds.length > 0) {
    try { await sql`DELETE FROM winners WHERE id = ANY(${seeded.winnerIds}::uuid[])`; } catch { /* ignore */ }
  }
  if (seeded.runIds.length > 0) {
    try { await sql`DELETE FROM runs WHERE id = ANY(${seeded.runIds}::uuid[])`; } catch { /* ignore */ }
  }
  seeded.benchRowIds = [];
  seeded.liveStrategyIds = [];
  seeded.simAccountIds = [];
  seeded.winnerIds = [];
  seeded.runIds = [];
}

/** Seed a free bench sim_account; returns its id. */
async function seedSimAccount(tag: string): Promise<number> {
  const rows = await sql<{ id: number }[]>`
    INSERT INTO sim_accounts (name, tradovate_account_id, environment, is_active, balance, role)
    VALUES (${'tst_pab_' + tag}, ${'TST-PAB-' + tag}, 'demo', true, 50000, 'bench')
    RETURNING id
  `;
  seeded.simAccountIds.push(rows[0].id);
  return rows[0].id;
}

/**
 * Seed a winner (+ its run) with the given edge_status, instrument and strategy_type.
 * backtest_end is well in the past so any look-ahead guard would pass (not exercised here,
 * but keeps the rows realistic).
 */
async function seedWinner(
  tag: string,
  edgeStatus: 'discovered' | 'edge_validated' | 'edge_rejected',
  instrumentId: string,
  strategyTypeId: string,
): Promise<string> {
  const run = await sql<{ id: string }[]>`
    INSERT INTO runs (id, parameters, parameter_hash, backtest_start, backtest_end)
    VALUES (gen_random_uuid(), '{}'::jsonb, ${'tst_pab_hash_' + tag}, NOW() - INTERVAL '180 days', NOW() - INTERVAL '60 days')
    RETURNING id
  `;
  seeded.runIds.push(run[0].id);
  // sl_ticks must clear the per-instrument floor (instrument_sl_floor view → min 6 for the
  // TST* test instruments) or the #653 promote/enroll sl-floor gate withholds the seat
  // (fail-closed 'sl_ticks_unknown'). Older copies of this helper used '{}' and predate #653.
  const w = await sql<{ id: string }[]>`
    INSERT INTO winners (
      id, run_id, strategy_type_id, instrument_id, parameters,
      net_profit, trials_at_discovery, status, apex_potential_score,
      trades_per_tradeable_day, edge_status
    )
    VALUES (
      gen_random_uuid(), ${run[0].id}, ${strategyTypeId}, ${instrumentId}, '{"sl_ticks": 20}'::jsonb,
      5000, 100, 'validated', 90, 2.0, ${edgeStatus}
    )
    RETURNING id
  `;
  seeded.winnerIds.push(w[0].id);
  return w[0].id;
}

/** Seed a bench live_strategies row on `seat` with the given execution_status. */
async function seedBenchLiveStrategy(
  winnerId: string,
  seat: number,
  executionStatus: string,
): Promise<number> {
  // The prod live_strategies_verified_at_chk constraint requires execution_verified_at to be
  // set whenever execution_status='execution_verified'. Mirror that here so the fixture is
  // schema-faithful (older copies of this helper predate the constraint and violate it).
  const verifiedAt = executionStatus === 'execution_verified' ? new Date() : null;
  const rows = await sql<{ id: number }[]>`
    INSERT INTO live_strategies (winner_id, sim_account_id, is_enabled, role, execution_status, execution_verified_at, created_at, updated_at)
    VALUES (${winnerId}, ${seat}, true, 'bench', ${executionStatus}, ${verifiedAt}, NOW(), NOW())
    RETURNING id
  `;
  seeded.liveStrategyIds.push(rows[0].id);
  return rows[0].id;
}

/** Seed a testing forward_test_bench row on `seat`; returns its id. */
async function seedBenchRow(winnerId: string, seat: number): Promise<number> {
  const rows = await sql<{ id: number }[]>`
    INSERT INTO forward_test_bench (
      winner_id, firm, sim_account_id, status,
      backtest_expectancy_per_trade,
      backtest_pa_score_at_enrollment,
      backtest_eval_score_at_enrollment,
      backtest_training_end_date,
      expected_weekly_trades,
      enrolled_at
    ) VALUES (
      ${winnerId}, ${TEST_FIRM}, ${seat}, 'testing',
      5.00, 0.85, 0.85,
      (NOW() - INTERVAL '60 days')::date,
      10, NOW() - INTERVAL '60 days'
    )
    RETURNING id
  `;
  seeded.benchRowIds.push(rows[0].id);
  return rows[0].id;
}

/** Seed an OPEN (closed_at IS NULL) live_position on a live_strategy. */
async function seedOpenPosition(liveStrategyId: number): Promise<void> {
  await sql`
    INSERT INTO live_positions (live_strategy_id, contract_symbol, quantity, avg_entry_price, current_price, opened_at)
    VALUES (${liveStrategyId}, 'TSTM5', 1, 21000, 21050, NOW())
  `;
}

function occupant(benchRowId: number, winnerId: string, simAccountId: number): SeatOccupant {
  return {
    benchRowId,
    winnerId,
    simAccountId,
    enrolledAt: new Date(Date.now() - 60 * 24 * 60 * 60 * 1000),
    matchedTrades: 0,
    targetN: 30,
    expectedWeeklyTrades: 10,
    forwardScore: 0.5,
  };
}

beforeAll(async () => {
  sql = postgres(TEST_DB_URL, { max: 5, idle_timeout: 5, connect_timeout: 5 });
  const tables = await sql`SELECT COUNT(*)::int AS n FROM information_schema.tables WHERE table_schema='public'`;
  if (tables[0].n < 30) {
    throw new Error(`Fixture postgres missing tables (only ${tables[0].n}); load dora schema dump first`);
  }
  // Ensure the FT-pipeline feature flag row exists (a schema-only dump omits its seed INSERT).
  // invariant_enforced=FALSE keeps the verification guard trigger a pass-through, so this test
  // exercises the promoteVerifiedBenchRows + promote_live_strategy gating, not the DB trigger.
  // ON CONFLICT DO NOTHING leaves a fixture that already carries the row untouched.
  await sql`
    INSERT INTO ft_pipeline_config (id, invariant_enforced, notes)
    VALUES (TRUE, FALSE, 'seeded by integration_promote_autobump.test.ts')
    ON CONFLICT (id) DO NOTHING
  `;
  // Dedicated test config (target_bench_size=3 → instrument_cap=ceil(0.2*3)=1, strategy_type_cap=ceil(0.25*3)=1).
  await sql`
    INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots, enabled)
    VALUES (${TEST_FIRM}, 3, 2, 1, true)
    ON CONFLICT (firm) DO UPDATE SET target_bench_size = 3, enabled = true
  `;
  // Dedicated test instruments so the live-cohort instrument count for our seeds is
  // deterministically 0 and distinct instruments are available for the diversity-backfill test.
  for (const instId of [TEST_INSTRUMENT, TEST_INSTRUMENT2, TEST_INSTRUMENT3]) {
    const instr = await sql<{ active: boolean }[]>`SELECT active FROM instruments WHERE id = ${instId}`;
    if (instr.length === 0) {
      await sql`
        INSERT INTO instruments (id, symbol, tick_size, tick_value, point_value, fee, slippage_ticks, slippage_pessimistic_ticks, active)
        VALUES (${instId}, ${instId.slice(0, 4)}, 0.25, 5.0, 20.0, 4.0, 1, 2, true)
        ON CONFLICT DO NOTHING
      `;
    } else if (instr[0].active !== true) {
      await sql`UPDATE instruments SET active = true WHERE id = ${instId}`;
    }
  }
  await cleanup();
});

afterEach(async () => {
  await cleanup();
});

afterAll(async () => {
  await cleanup();
  try { await sql`DELETE FROM forward_test_config WHERE firm = ${TEST_FIRM}`; } catch { /* ignore */ }
  try { await sql.end({ timeout: 5 }); } catch { /* ignore */ }
});

describe('promoteVerifiedBenchRows — promotion gate via promote_live_strategy', () => {
  test('eligible bench row promotes to live; ineligible row stays bench', async () => {
    const seatOk = await seedSimAccount('prom_ok');
    const seatNo = await seedSimAccount('prom_no');
    // Eligible: winner edge_validated + seat execution_verified.
    const wOk = await seedWinner('prom_ok', 'edge_validated', TEST_INSTRUMENT, 'orb');
    const lsOk = await seedBenchLiveStrategy(wOk, seatOk, 'execution_verified');
    // Ineligible: seat NOT execution_verified (still verifying), even though winner is edge_validated.
    // On a DISTINCT instrument so the eligible-set prefilter — not the diversity cap on the shared
    // instrument — is what keeps it out; if the execution_verified gate were removed it would
    // promote (and this test would fail), proving the gate is what blocks it (PR #515 Forge LOW).
    const wNo = await seedWinner('prom_no', 'edge_validated', TEST_INSTRUMENT2, 'donchian');
    const lsNo = await seedBenchLiveStrategy(wNo, seatNo, 'verifying');

    const summary = freshSummary(opts({ firm: TEST_FIRM }));
    await promoteVerifiedBenchRows(sql, opts({ firm: TEST_FIRM }), summary);

    const rows = await sql<{ id: number; role: string; is_enabled: boolean }[]>`
      SELECT id, role, is_enabled FROM live_strategies WHERE id = ANY(${[lsOk, lsNo]}::int[]) ORDER BY id
    `;
    const byId = new Map(rows.map((r) => [r.id, r]));
    expect(byId.get(lsOk)?.role).toBe('live');
    expect(byId.get(lsOk)?.is_enabled).toBe(true);
    expect(byId.get(lsNo)?.role).toBe('bench'); // never entered the eligible set

    const promoted = summary.promotions.filter((p) => p.promoted);
    expect(promoted.length).toBe(1);
    expect(promoted[0].live_strategy_id).toBe(lsOk);
    // The ineligible row never entered the eligible set at all — no promotions entry for it.
    expect(summary.promotions.find((p) => p.live_strategy_id === lsNo)).toBeUndefined();

    // The guarded SQL fn is the single writer — calling it directly on the ineligible row
    // must REFUSE (promoted=false), proving promotion can't bypass the gate.
    const direct = await sql<{ id: number; promoted: boolean; reason: string }[]>`
      SELECT * FROM promote_live_strategy(ARRAY[${lsNo}]::int[], ${wNo}::uuid, 1, 'test')
    `;
    expect(direct[0].promoted).toBe(false);
    const stillBench = await sql<{ role: string }[]>`SELECT role FROM live_strategies WHERE id = ${lsNo}`;
    expect(stillBench[0].role).toBe('bench');
  });

  test('two eligible rows on the same instrument → live-cohort cap promotes exactly one', async () => {
    const seat1 = await seedSimAccount('div_1');
    const seat2 = await seedSimAccount('div_2');
    // #724: caps now live in the guarded promote_live_strategy() and use the LIVE-cohort
    // denominator (N+1), not the bench target. With an empty live book, ls1 promotes (cohort
    // 0→1); ls2 — same strategy_type + instrument — then exceeds the 25%/20% cap of the
    // resulting cohort and is skipped by the guarded fn (NOT forced).
    const w1 = await seedWinner('div_1', 'edge_validated', TEST_INSTRUMENT, 'orb');
    const w2 = await seedWinner('div_2', 'edge_validated', TEST_INSTRUMENT, 'orb');
    const ls1 = await seedBenchLiveStrategy(w1, seat1, 'execution_verified');
    const ls2 = await seedBenchLiveStrategy(w2, seat2, 'execution_verified');

    const summary = freshSummary(opts({ firm: TEST_FIRM }));
    await promoteVerifiedBenchRows(sql, opts({ firm: TEST_FIRM }), summary);

    const rows = await sql<{ id: number; role: string }[]>`
      SELECT id, role FROM live_strategies WHERE id = ANY(${[ls1, ls2]}::int[])
    `;
    const liveCount = rows.filter((r) => r.role === 'live').length;
    const benchCount = rows.filter((r) => r.role === 'bench').length;
    expect(liveCount).toBe(1);
    expect(benchCount).toBe(1);

    // Exactly one promoted; exactly one skipped with a cap reason from the guarded fn.
    expect(summary.promotions.filter((p) => p.promoted).length).toBe(1);
    const capSkips = summary.promotions.filter((p) => !p.promoted && /skipped: (strategy_type|instrument)_cap:/.test(p.reason));
    expect(capSkips.length).toBe(1);
  });

  test('a payout-unsafe (inactive-instrument) candidate is hard-excluded, not promoted', async () => {
    // #724 ISC-4: the #698 hard-exclude (instruments.active=false) is enforced INSIDE the
    // guarded fn, so a bench candidate on an inactive instrument never reaches live.
    const inactiveInst = 'TSTX.v.0';
    await sql`
      INSERT INTO instruments (id, symbol, tick_size, tick_value, point_value, fee, slippage_ticks, slippage_pessimistic_ticks, active)
      VALUES (${inactiveInst}, 'TSTX', 0.25, 5.0, 20.0, 4.0, 1, 2, false)
      ON CONFLICT (id) DO UPDATE SET active = false
    `;
    const seat = await seedSimAccount('excl');
    const w = await seedWinner('excl', 'edge_validated', inactiveInst, 'orb');
    const ls = await seedBenchLiveStrategy(w, seat, 'execution_verified');

    const summary = freshSummary(opts({ firm: TEST_FIRM }));
    await promoteVerifiedBenchRows(sql, opts({ firm: TEST_FIRM }), summary);

    const row = await sql<{ role: string }[]>`SELECT role FROM live_strategies WHERE id = ${ls}`;
    expect(row[0].role).toBe('bench'); // never promoted
    const skip = summary.promotions.find((p) => p.live_strategy_id === ls);
    expect(skip?.promoted).toBe(false);
    expect(skip?.reason).toMatch(/hard_excluded:/);

    await sql`DELETE FROM instruments WHERE id = ${inactiveInst}`;
  });
});

describe('applyAutoBumpEvictions — gotcha #83 + MASS_DISABLE_THRESHOLD', () => {
  test('seat with an open bench position is NOT retired; clean seat is retired + disabled', async () => {
    const seatClean = await seedSimAccount('evic_clean');
    const seatOpen = await seedSimAccount('evic_open');
    const wClean = await seedWinner('evic_clean', 'edge_validated', TEST_INSTRUMENT, 'orb');
    const wOpen = await seedWinner('evic_open', 'edge_validated', TEST_INSTRUMENT, 'donchian');
    const lsClean = await seedBenchLiveStrategy(wClean, seatClean, 'verifying');
    const lsOpen = await seedBenchLiveStrategy(wOpen, seatOpen, 'verifying');
    const brClean = await seedBenchRow(wClean, seatClean);
    const brOpen = await seedBenchRow(wOpen, seatOpen);
    await seedOpenPosition(lsOpen); // open position on the seat we will TRY to evict

    const occupants = [
      occupant(brClean, wClean, seatClean),
      occupant(brOpen, wOpen, seatOpen),
    ];
    const summary = freshSummary(opts());
    await applyAutoBumpEvictions(sql, opts(), summary, occupants, [brClean, brOpen]);

    const bench = await sql<{ id: number; status: string }[]>`
      SELECT id, status FROM forward_test_bench WHERE id = ANY(${[brClean, brOpen]}::int[])
    `;
    const benchById = new Map(bench.map((b) => [b.id, b.status]));
    expect(benchById.get(brClean)).toBe('retired');   // clean seat retired
    expect(benchById.get(brOpen)).toBe('testing');     // #83: open position blocked retire

    const ls = await sql<{ id: number; is_enabled: boolean }[]>`
      SELECT id, is_enabled FROM live_strategies WHERE id = ANY(${[lsClean, lsOpen]}::int[])
    `;
    const lsById = new Map(ls.map((r) => [r.id, r.is_enabled]));
    expect(lsById.get(lsClean)).toBe(false);  // disabled after retire
    expect(lsById.get(lsOpen)).toBe(true);     // never retired → never disabled

    // The blocked retire is surfaced (non-fatal) on rowErrors, not silently dropped. Match the
    // full reason segment incl. the trailing ": " delimiter so a numeric-substring id (5 vs 51)
    // can't match spuriously (PR #515 silent-failure-hunter F2).
    expect(summary.rowErrors.some((e) => e.includes(`bench_row=${brOpen}: race-protection blocked retire`))).toBe(true);
    // The open position is untouched.
    const pos = await sql<{ n: number }[]>`
      SELECT COUNT(*)::int AS n FROM live_positions WHERE live_strategy_id = ${lsOpen} AND closed_at IS NULL
    `;
    expect(pos[0].n).toBe(1);
  });

  test('evicting >MASS_DISABLE_THRESHOLD seats trips the batch-disable guard; rows stay enabled', async () => {
    const n = MASS_DISABLE_THRESHOLD + 1; // 11
    const occupants: SeatOccupant[] = [];
    const benchRowIds: number[] = [];
    const lsIds: number[] = [];
    for (let i = 0; i < n; i++) {
      const seat = await seedSimAccount('mass_' + i);
      const w = await seedWinner('mass_' + i, 'edge_validated', TEST_INSTRUMENT, 'orb');
      const ls = await seedBenchLiveStrategy(w, seat, 'verifying');
      const br = await seedBenchRow(w, seat);
      occupants.push(occupant(br, w, seat));
      benchRowIds.push(br);
      lsIds.push(ls);
    }

    const summary = freshSummary(opts({ wipeBench: false }));
    await applyAutoBumpEvictions(sql, opts({ wipeBench: false }), summary, occupants, benchRowIds);

    // The mass-disable blast-radius guard is SYSTEMIC → summary.errors (not rowErrors).
    expect(summary.errors.some((e) => /threshold|MASS|disable/i.test(e))).toBe(true);

    // No mass disable happened — all 11 bench live_strategies remain enabled.
    const enabled = await sql<{ n: number }[]>`
      SELECT COUNT(*)::int AS n FROM live_strategies WHERE id = ANY(${lsIds}::int[]) AND is_enabled = true
    `;
    expect(enabled[0].n).toBe(n);
    // Seeds 11 full eviction scenarios (≈55 sequential round-trips) + an 11-row eviction
    // pass, so it runs past bun's 5s default per-test budget on a remote fixture.
  }, 30_000);
});

describe('enrollAutoBumpCandidates — issue #498 per-firm diversity caps', () => {
  function waitingFor(winnerId: string, instrumentId: string, strategyTypeId: string): WaitingCandidate {
    return { winnerId, instrumentId, strategyTypeId, expectedWeeklyTrades: 10, forwardScore: 0.5 };
  }

  test('cap-rejects a same-instrument winner, backfills with a diverse one, never overfills the seat budget', async () => {
    // 3 free bench seats so seat availability is NOT the limiter — the instrument cap is.
    // target_bench_size=3 ⇒ instrument_cap = ceil(0.2*3) = 1.
    for (let i = 0; i < 3; i++) await seedSimAccount('ab_seat_' + i);

    // Priority order w1 > w2 > w3 > w4. w1/w2 share TEST_INSTRUMENT; w3/w4 are distinct.
    const w1 = await seedWinner('ab_1', 'edge_validated', TEST_INSTRUMENT, 'orb');
    const w2 = await seedWinner('ab_2', 'edge_validated', TEST_INSTRUMENT, 'orb');
    const w3 = await seedWinner('ab_3', 'edge_validated', TEST_INSTRUMENT2, 'donchian');
    const w4 = await seedWinner('ab_4', 'edge_validated', TEST_INSTRUMENT3, 'orb');
    const waiting: WaitingCandidate[] = [
      waitingFor(w1, TEST_INSTRUMENT, 'orb'),
      waitingFor(w2, TEST_INSTRUMENT, 'orb'),
      waitingFor(w3, TEST_INSTRUMENT2, 'donchian'),
      waitingFor(w4, TEST_INSTRUMENT3, 'orb'),
    ];

    // Budget = 2 seats. Expected walk: w1 enroll (TST→cap) → w2 instrument_cap skip →
    // w3 enroll (distinct instrument backfill) → budget reached, w4 never processed.
    const summary = freshSummary(opts({ firm: TEST_FIRM }));
    await enrollAutoBumpCandidates(sql, opts({ firm: TEST_FIRM }), summary, waiting, 2);

    const enrolled = summary.enrollments.filter((e) => e.status === 'enrolled').map((e) => e.winner_id);
    // Exactly 2 enrolled (budget honored, no overfill), and they are the DIVERSE pair w1 + w3.
    expect(enrolled.length).toBe(2);
    expect(new Set(enrolled)).toEqual(new Set([w1, w3]));
    // w2 was cap-rejected — and this is the proof the #498 guard runs at all (the OLD code
    // enrolled every passed candidate with no cap check). A pre-slice-to-budget bug would
    // instead drop w3 (never seen) and under-fill to 1; here w3 backfills past w2's reject.
    expect(summary.rowErrors.some((e) => e.includes(w2) && e.includes('diversity_instrument_cap'))).toBe(true);
    // w4 was beyond the budget — never enrolled, never on the bench.
    expect(enrolled).not.toContain(w4);

    // Confirm the actual bench rows: only w1 + w3 for the test firm.
    const benchWinners = await sql<{ winner_id: string }[]>`
      SELECT winner_id::text FROM forward_test_bench
      WHERE firm = ${TEST_FIRM} AND status IN ('testing','graduated')
    `;
    expect(new Set(benchWinners.map((r) => r.winner_id))).toEqual(new Set([w1, w3]));
  }, 30_000);

  test('strategy-type cap rejects independently of the instrument cap', async () => {
    // Two winners on DISTINCT instruments (so the instrument cap can't be the rejecter)
    // but the SAME strategy_type 'orb'. target_bench_size=3 ⇒ strategy_type_cap=ceil(0.25*3)=1.
    // Proves the strategy-type branch bites on its own — deleting it would enroll both.
    for (let i = 0; i < 2; i++) await seedSimAccount('st_seat_' + i);
    const w1 = await seedWinner('st_1', 'edge_validated', TEST_INSTRUMENT, 'orb');
    const w2 = await seedWinner('st_2', 'edge_validated', TEST_INSTRUMENT2, 'orb');
    const waiting: WaitingCandidate[] = [
      waitingFor(w1, TEST_INSTRUMENT, 'orb'),
      waitingFor(w2, TEST_INSTRUMENT2, 'orb'),
    ];

    const summary = freshSummary(opts({ firm: TEST_FIRM }));
    await enrollAutoBumpCandidates(sql, opts({ firm: TEST_FIRM }), summary, waiting, 2);

    const enrolled = summary.enrollments.filter((e) => e.status === 'enrolled').map((e) => e.winner_id);
    expect(enrolled).toEqual([w1]); // only the first; second hits the strategy-type cap
    expect(summary.rowErrors.some((e) => e.includes(w2) && e.includes('diversity_strategy_type_cap'))).toBe(true);
  }, 30_000);
});
